"""
Guards for the committed ``website/migrations/`` (#1317).

Until 2026-12 the directory was gitignored and each server generated its own
history, so both servers' ``django_migrations`` tables hold website rows such
as ``0002_...`` that name migrations which never existed in the repo. Django
skips a migration whose ``(app, name)`` is already recorded, so a committed
migration that reused one of those names would silently never run on that
server.

The frozen fixtures in ``website/tests/fixtures/schema/`` record each server's
names as they were before the baseline. They are never refreshed in place
(a refresh would drop the old names this guard exists for); a newer snapshot
gets a new file, added to :data:`FROZEN_FIXTURES` only if it predates
the baseline.

``0001_initial`` is the one shared name, on purpose: both servers recorded it
in 2018, so the committed baseline is already "applied" there and ``migrate``
creates nothing.
"""

import ast
import json
from pathlib import Path

from django.test import SimpleTestCase

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = REPO_ROOT / 'website' / 'migrations'
FIXTURES = REPO_ROOT / 'website' / 'tests' / 'fixtures' / 'schema'
FROZEN_FIXTURES = ('test-2026-12-05.json', 'prod-2026-12-15.json')
BASELINE = '0001_initial'


def _migration_files():
    """Every module Django would load as a migration (any .py but __init__)."""
    return sorted(p for p in MIGRATIONS.glob('*.py') if p.name != '__init__.py')


def committed_names():
    return [p.stem for p in _migration_files()]


def recorded_website_names(fixture):
    data = json.loads((FIXTURES / fixture).read_text(encoding='utf-8'))
    return {row['name'] for row in data['migrations']['recorded'] if row['app'] == 'website'}


class CommittedMigrationNameTests(SimpleTestCase):
    def test_baseline_is_committed(self):
        self.assertIn(BASELINE, committed_names())
        self.assertTrue((MIGRATIONS / '__init__.py').is_file())

    def test_both_servers_already_record_the_baseline(self):
        """The premise of a no-op baseline: 0001_initial is recorded on both
        servers, so it is never applied (and never needs --fake-initial)."""
        for fixture in FROZEN_FIXTURES:
            with self.subTest(fixture=fixture):
                self.assertIn(BASELINE, recorded_website_names(fixture))

    def test_no_committed_name_collides_with_a_server_only_name(self):
        for fixture in FROZEN_FIXTURES:
            with self.subTest(fixture=fixture):
                old = recorded_website_names(fixture)
                self.assertGreater(len(old), 1)  # the frozen pre-baseline list
                collisions = sorted((set(committed_names()) - {BASELINE}) & old)
                self.assertEqual(
                    collisions, [],
                    f'{fixture} records these website migrations already, so migrate '
                    f'would skip them there; rename them: {collisions}')

    def test_migrations_import_no_retired_packages(self):
        """The baseline must not depend on the ckeditor_uploader shim, which
        #1317 PR3 removes."""
        for path in _migration_files():
            tree = ast.parse(path.read_text(encoding='utf-8'))
            modules = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules |= {alias.name for alias in node.names}
                elif isinstance(node, ast.ImportFrom) and node.module:
                    modules.add(node.module)
            with self.subTest(migration=path.name):
                self.assertFalse([m for m in modules if m.startswith('ckeditor')], modules)
