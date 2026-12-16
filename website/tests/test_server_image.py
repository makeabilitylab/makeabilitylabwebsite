"""
Pins that the servers run the code baked into the image (#1533).

On the servers the ``website`` container used to mount the deploy checkout over
``/code``, so it ran each deploy's new code before the image was built or the
database migrated. Now the image's own copy is what runs: these checks keep the
mount from coming back, keep the commit SHA baked into the image, keep that
code read-only to the app, and keep local dev's hot-reload mount.

Text checks, like ``test_deploy_migrate_steps.py``: there is no YAML parser in
the image, and these files are short and stable.
"""

import fnmatch
import re
from pathlib import Path

from django.test import SimpleTestCase

REPO_ROOT = Path(__file__).resolve().parents[2]


def _read(name):
    return (REPO_ROOT / name).read_text(encoding='utf-8')


def _code_lines(text):
    """Lines with shell/YAML comments removed, blank lines dropped."""
    lines = [line.split('#')[0].rstrip() for line in text.splitlines()]
    return [line for line in lines if line.strip()]


def _service_block(compose_text, service):
    """The lines of one top-level service in a compose file (comments removed)."""
    lines = _code_lines(compose_text)
    start = lines.index(f'  {service}:')
    end = next((i for i in range(start + 1, len(lines))
                if re.match(r'^  \S', lines[i]) or re.match(r'^\S', lines[i])), len(lines))
    return lines[start:end]


def _volume_targets(block):
    """Container paths of a service's short-syntax volume entries."""
    targets = []
    in_volumes = False
    for line in block:
        if line.strip() == 'volumes:':
            in_volumes = True
            continue
        if in_volumes:
            match = re.match(r'^\s+- (.+)$', line)
            if not match:
                in_volumes = False
                continue
            # source:target[:mode]; a ${VAR:-default} source contains a colon too.
            spec = match.group(1).strip().strip('"\'')
            spec = re.sub(r'\$\{[^}]*\}', 'VAR', spec)
            parts = spec.split(':')
            targets.append(parts[1].rstrip('/') if len(parts) > 1 else parts[0])
    return targets


class ServerComposeTests(SimpleTestCase):
    def setUp(self):
        self.website = _service_block(_read('docker-compose.yml'), 'website')

    def test_no_checkout_mounted_over_code(self):
        targets = _volume_targets(self.website)
        self.assertNotIn('/code', targets)
        self.assertEqual(sorted(targets),
                         ['/code/config.ini', '/code/media', '/var/backup-status'])

    def test_sha_is_a_build_argument_not_a_runtime_variable(self):
        """An empty runtime ML_GIT_SHA would hide the one baked into the image."""
        block = '\n'.join(self.website)
        self.assertIn('      args:\n        - ML_GIT_SHA=${ML_GIT_SHA:-}', block)
        self.assertEqual(block.count('ML_GIT_SHA'), 2)  # the arg line only

    def test_local_dev_keeps_its_hot_reload_mount(self):
        website = _service_block(_read('docker-compose-local-dev.yml'), 'website')
        self.assertIn('/code', _volume_targets(website))


class DockerfileTests(SimpleTestCase):
    def setUp(self):
        self.lines = _code_lines(_read('Dockerfile'))

    def _index(self, pattern):
        hits = [i for i, line in enumerate(self.lines) if re.search(pattern, line)]
        self.assertEqual(len(hits), 1, (pattern, hits))
        return hits[0]

    def test_sha_is_baked_after_the_code_and_static_files(self):
        order = [r'^COPY \. /code/$', r'collectstatic', r'^ARG ML_GIT_SHA=""$',
                 r'^ENV ML_GIT_SHA="\$\{ML_GIT_SHA\}"$', r'^CMD ']
        positions = [self._index(p) for p in order]
        self.assertEqual(positions, sorted(positions))

    def test_runs_as_the_app_user(self):
        """The preflight permission check, and /code being read-only, both
        depend on the container running as uid 48, not root."""
        users = [i for i, line in enumerate(self.lines) if line.startswith('USER ')]
        self.assertTrue(users)
        self.assertEqual(self.lines[users[-1]], 'USER apache')
        self.assertLess(users[-1], self._index(r'^CMD '))

    def test_code_is_not_handed_to_the_app_user(self):
        """/code stays root-owned: the app can read its code but not change it."""
        self.assertFalse([line for line in self.lines
                          if re.search(r'\bch(own|mod)\b.*\s/code/?\b', line)])


class DockerignoreTests(SimpleTestCase):
    def setUp(self):
        self.patterns = set(_code_lines(_read('.dockerignore')))

    def test_keeps_out_git_secrets_and_runtime_mounts(self):
        for pattern in ('.git', 'config.ini', 'media/', 'build-info.json', '.env'):
            self.assertIn(pattern, self.patterns)

    def test_keeps_in_what_the_servers_run(self):
        """Anything the entrypoint, the deploy steps or the app reads must be in
        the image, now that no checkout is mounted over it."""
        needed = ('scripts', 'website', 'website/migrations', 'website/static',
                  'docker-entrypoint.sh', 'manage.py', 'makeabilitylab')
        for pattern in self.patterns:
            glob = pattern.lstrip('/').rstrip('/')
            for path in needed:
                parts = path.split('/')
                prefixes = ['/'.join(parts[:i]) for i in range(1, len(parts) + 1)]
                with self.subTest(pattern=pattern, path=path):
                    # A prefix match excludes the path, a file inside it, or (for a
                    # glob such as *.py) a file named like it. fnmatch is close
                    # enough to Docker's matching for a guard like this.
                    hit = any(fnmatch.fnmatchcase(p, glob) for p in prefixes) \
                        or fnmatch.fnmatchcase(path + '/x.py', glob) \
                        or fnmatch.fnmatchcase(path + '/x.sh', glob)
                    self.assertFalse(hit, f'.dockerignore pattern {pattern!r} excludes {path}')


class AuditPreflightTests(SimpleTestCase):
    def test_preflight_runs_the_image_without_a_checkout_mount(self):
        text = _read('.github/workflows/audit.yml')
        self.assertIn('docker build --pull --build-arg ML_GIT_SHA="$GITHUB_SHA"', text)
        self.assertNotRegex(text, r':/code["\s]')  # no checkout mounted over /code
        self.assertNotIn('--mount', text)
