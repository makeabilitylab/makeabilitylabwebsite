"""
Tests for ``migrations_applied`` in ``/version.json`` (#1317).

The servers migrate only in the deploy workflow, so this flag is how a deploy
is checked remotely: ``true`` when every shipped migration is applied,
``false`` when one isn't, ``null`` when the database can't be asked.
"""

import json
from unittest import mock

from django.db import InterfaceError, OperationalError
from django.test import TestCase

from website.utils import migration_status
from website.utils.migration_status import CACHE_SECONDS, migrations_applied

EXECUTOR = 'website.utils.migration_status.MigrationExecutor'


class MigrationsAppliedTests(TestCase):
    def setUp(self):
        migration_status.clear_cache()
        self.addCleanup(migration_status.clear_cache)

    def test_true_on_the_test_database(self):
        # The test database is built by running the committed migrations.
        self.assertIs(migrations_applied(), True)

    def test_false_when_a_migration_is_unapplied(self):
        with mock.patch(EXECUTOR) as executor:
            executor.return_value.migration_plan.return_value = [(mock.Mock(), False)]
            self.assertIs(migrations_applied(), False)

    def test_null_when_the_database_cannot_be_asked(self):
        with mock.patch(EXECUTOR, side_effect=OperationalError('connection refused')), \
                self.assertLogs('website.utils.migration_status', 'WARNING') as logs:
            self.assertIsNone(migrations_applied())
        self.assertNotIn('connection refused', '\n'.join(logs.output))

    def test_null_when_the_connection_was_dropped(self):
        # InterfaceError is not a DatabaseError subclass.
        with mock.patch(EXECUTOR, side_effect=InterfaceError('connection already closed')), \
                self.assertLogs('website.utils.migration_status', 'WARNING'):
            self.assertIsNone(migrations_applied())

    def test_false_when_the_migration_files_are_broken(self):
        with mock.patch(EXECUTOR, side_effect=KeyError('website')), \
                self.assertLogs('website.utils.migration_status', 'ERROR'):
            self.assertIs(migrations_applied(), False)

    def test_cached_per_process(self):
        with mock.patch(EXECUTOR) as executor:
            executor.return_value.migration_plan.return_value = []
            self.assertIs(migrations_applied(now=1000.0), True)
            executor.return_value.migration_plan.return_value = [(mock.Mock(), False)]
            self.assertIs(migrations_applied(now=1000.0 + CACHE_SECONDS - 1), True)
            self.assertIs(migrations_applied(now=1000.0 + CACHE_SECONDS), False)
        self.assertEqual(executor.call_count, 2)

    def test_reported_by_version_json(self):
        data = json.loads(self.client.get('/version.json').content)
        self.assertIs(data['migrations_applied'], True)
