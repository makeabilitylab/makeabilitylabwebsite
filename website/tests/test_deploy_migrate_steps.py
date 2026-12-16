"""
Pins how migrations reach the servers (#1317).

The servers migrate only as a step of the deploy workflows
(``manage.py migrate_safely``), after the image is built and before the serving
container is replaced. Containers never run ``makemigrations``, and migrate on
start only when local dev opts in with ``ML_MIGRATE_ON_START``. These are text
checks of the workflow, compose and entrypoint files: there is no YAML parser
in the image, and the files are short and stable.
"""

import re
from pathlib import Path

from django.test import SimpleTestCase

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / '.github' / 'workflows'
DEPLOYS = {'deploycse-test.yml': 'deploy-test', 'deploycse.yml': 'deploy-prod'}


def _code_lines(path):
    """The file's lines with shell/YAML comments removed."""
    return [line.split('#')[0].rstrip() for line in path.read_text(encoding='utf-8').splitlines()]


def _index(lines, needle):
    hits = [i for i, line in enumerate(lines) if needle in line]
    assert len(hits) == 1, f'{needle!r} found {len(hits)} times'
    return hits[0]


class DeployWorkflowStepTests(SimpleTestCase):
    def test_steps_run_in_order(self):
        order = [
            'docker compose build --pull --build-arg ML_GIT_SHA="$ML_GIT_SHA" website',
            'RUNNER_TRACKING_ID="" docker compose up -d db',
            'python scripts/preflight_settings.py',
            'python -c "import sys; sys.exit(42)"',
            'sys.argv[1] and os.environ.get("ML_GIT_SHA") == sys.argv[1]',
            'manage.py wait_for_db --timeout 30',
            'manage.py migrate_safely',
            'docker compose up -d --force-recreate',
        ]
        for name in DEPLOYS:
            with self.subTest(workflow=name):
                lines = _code_lines(WORKFLOWS / name)
                positions = [_index(lines, step) for step in order]
                self.assertEqual(positions, sorted(positions))

    def test_migrate_steps_use_one_off_containers_without_deps(self):
        for name in DEPLOYS:
            with self.subTest(workflow=name):
                text = (WORKFLOWS / name).read_text(encoding='utf-8')
                for command in ('python -c "import sys; sys.exit(42)"',
                                'python manage.py wait_for_db --timeout 30',
                                'python manage.py migrate_safely'):
                    self.assertIn(f'docker compose run --rm --no-deps -T website {command}', text)

    def test_database_is_started_only_when_not_running(self):
        """An unconditional `up -d db` would restart Postgres on every deploy
        (podman-compose replaces a service whose config changed, and ML_GIT_SHA
        changes it every time)."""
        for name in DEPLOYS:
            with self.subTest(workflow=name):
                lines = _code_lines(WORKFLOWS / name)
                check = _index(lines, 'if [ -n "$(docker ps -q --filter label=com.docker.compose.service=db)" ]; then')
                up = _index(lines, 'RUNNER_TRACKING_ID="" docker compose up -d db')
                otherwise = next(i for i in range(check + 1, len(lines)) if lines[i].strip() == 'else')
                self.assertGreater(up, otherwise)

    def test_self_test_requires_exactly_42(self):
        for name in DEPLOYS:
            with self.subTest(workflow=name):
                text = (WORKFLOWS / name).read_text(encoding='utf-8')
                self.assertIn('|| status=$?', text)
                self.assertIn('if [ "$status" -ne 42 ]; then', text)

    def test_escape_hatch_gates_all_four_migrate_steps(self):
        for name in DEPLOYS:
            with self.subTest(workflow=name):
                text = (WORKFLOWS / name).read_text(encoding='utf-8')
                self.assertEqual(text.count("if: vars.SKIP_DEPLOY_MIGRATE != 'true'"), 4)

    def test_image_check_compares_the_baked_sha_with_this_commit(self):
        """#1533: the one-off containers must run the image just built, with
        this commit baked in. The SHA is an argument, never pasted into code."""
        for name in DEPLOYS:
            with self.subTest(workflow=name):
                text = (WORKFLOWS / name).read_text(encoding='utf-8')
                self.assertIn('ML_GIT_SHA: ${{ github.sha }}', text)
                self.assertIn(
                    "docker compose run --rm --no-deps -T website python -c 'import os, sys; "
                    "sys.exit(0 if sys.argv[1] and os.environ.get(\"ML_GIT_SHA\") == sys.argv[1] else 1)' \"$ML_GIT_SHA\"",
                    text)

    def test_rehearsal_is_test_only_and_stops_before_the_swap(self):
        """#1533: an opt-in abort after migrate, on -test only. Prod must never
        have it: a stray repository variable would then break a prod deploy."""
        self.assertNotIn('DEPLOY_REHEARSE_ABORT', (WORKFLOWS / 'deploycse.yml').read_text(encoding='utf-8'))
        lines = _code_lines(WORKFLOWS / 'deploycse-test.yml')
        step = _index(lines, "if: vars.DEPLOY_REHEARSE_ABORT == 'true'")
        swap = _index(lines, 'docker compose up -d --force-recreate')
        self.assertLess(_index(lines, 'manage.py migrate_safely'), step)
        self.assertLess(step, swap)
        self.assertIn('exit 1', [line.strip() for line in lines[step:swap]])

    def test_one_deploy_at_a_time_never_cancelled(self):
        for name, group in DEPLOYS.items():
            with self.subTest(workflow=name):
                text = (WORKFLOWS / name).read_text(encoding='utf-8')
                self.assertIn(f'concurrency:\n  group: {group}\n  cancel-in-progress: false\n', text)

    def test_probe_never_checks_out_and_never_queues_with_deploys(self):
        text = (WORKFLOWS / 'deploy-probe.yml').read_text(encoding='utf-8')
        code = '\n'.join(_code_lines(WORKFLOWS / 'deploy-probe.yml'))
        self.assertNotIn('actions/checkout', code)
        self.assertIn('workflow_dispatch:', code)
        self.assertNotRegex(code, r'\n  (push|pull_request|schedule):')
        # Its own group: sharing the deploys' would let it cancel a queued deploy.
        self.assertIn('group: deploy-probe-${{ inputs.server }}', text)
        self.assertNotIn('migrate', code)  # a probe never migrates


class EntrypointMigrationTests(SimpleTestCase):
    def setUp(self):
        self.lines = _code_lines(REPO_ROOT / 'docker-entrypoint.sh')

    def test_never_makes_migrations(self):
        self.assertFalse([line for line in self.lines if 'makemigrations' in line])

    def test_migrates_only_behind_the_local_dev_opt_in(self):
        migrate = [i for i, line in enumerate(self.lines)
                   if re.search(r'^\s*python manage\.py migrate\b', line)]
        self.assertEqual(len(migrate), 1, migrate)
        guard = _index(self.lines, 'if [ "$ML_MIGRATE_ON_START" = "true" ]; then')
        end = next(i for i in range(guard + 1, len(self.lines))
                   if self.lines[i].strip() in ('else', 'fi'))
        self.assertTrue(guard < migrate[0] < end, (guard, migrate[0], end))

    def test_only_local_dev_compose_sets_the_opt_in(self):
        local = (REPO_ROOT / 'docker-compose-local-dev.yml').read_text(encoding='utf-8')
        server = (REPO_ROOT / 'docker-compose.yml').read_text(encoding='utf-8')
        self.assertIn('ML_MIGRATE_ON_START=${ML_MIGRATE_ON_START:-true}', local)
        self.assertNotIn('ML_MIGRATE_ON_START', server)
        for name in (*DEPLOYS, 'deploy-probe.yml'):
            self.assertNotIn('ML_MIGRATE_ON_START', (WORKFLOWS / name).read_text(encoding='utf-8'))
