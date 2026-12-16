"""
Tests for ``manage.py migrate_safely``, the deploy workflows' migrate step (#1317).

The failure tests run real statements against the test database: a lock held
by a second connection (a real 55P03 from the command's own lock_timeout) and
a NOT NULL violation whose DETAIL quotes a row holding a canary string, which
must not reach the output, the exception or the log. ``_run_migrate`` is
replaced by the failing statement, because the test database has no migration
left to apply.
"""

import io
import logging
import time
from unittest import mock

import psycopg2
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.test import SimpleTestCase, TransactionTestCase

from website.management.commands import migrate_safely
from website.management.commands.migrate_safely import (
    LOCK_TIMEOUT,
    RETRY_EXIT_STATUS,
    Command,
    describe_failure,
)

CANARY = 'PII-CANARY-7f3a9c'


def _run(stdout=None):
    stdout = stdout or io.StringIO()
    call_command('migrate_safely', stdout=stdout, stderr=io.StringIO())
    return stdout.getvalue()


class MigrateSafelyTests(TransactionTestCase):
    def test_success_prints_flushed_step_labels(self):
        output = _run()
        self.assertIn(f'1/3 connecting with lock_timeout={LOCK_TIMEOUT}', output)
        self.assertIn('2/3 0 migration(s) to apply', output)
        self.assertIn('3/3 running migrate', output)
        self.assertTrue(output.rstrip().endswith('migrate_safely: done'), output)

    def test_lock_timeout_is_set_on_the_connection_it_uses(self):
        seen = {}

        def record(command, out):
            with connection.cursor() as cursor:
                cursor.execute('SHOW lock_timeout')
                seen['lock_timeout'] = cursor.fetchone()[0]

        with mock.patch.object(Command, '_run_migrate', record):
            _run()
        self.assertEqual(seen['lock_timeout'], LOCK_TIMEOUT)

    def test_refuses_to_migrate_when_the_timeout_did_not_take(self):
        run_migrate = mock.Mock()
        with mock.patch.object(migrate_safely, '_set_lock_timeout', lambda **kw: None), \
                mock.patch.object(Command, '_run_migrate', run_migrate):
            with self.assertRaisesMessage(CommandError, 'nothing was migrated'):
                _run()
        run_migrate.assert_not_called()

    def test_a_command_error_from_inside_migrate_is_redacted(self):
        def fail(command, out):
            raise CommandError(f'data migration choked on {CANARY}')

        with mock.patch.object(Command, '_run_migrate', fail), \
                self.assertLogs('website.management.commands.migrate_safely', logging.ERROR):
            with self.assertRaises(CommandError) as caught:
                _run()
        self.assertNotIn(CANARY, str(caught.exception))
        self.assertIn('FAILED while migrating: CommandError', str(caught.exception))
        self.assertTrue(caught.exception.__suppress_context__)

    def test_a_held_lock_fails_fast_with_a_retry_status(self):
        """A real 55P03: another session holds the table, the command's own
        lock_timeout fires, and the report says to retry."""
        blocker = psycopg2.connect(**connection.get_connection_params())
        try:
            with blocker.cursor() as cursor:
                cursor.execute('LOCK TABLE website_person IN ACCESS EXCLUSIVE MODE')

            def alter(command, out):
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute('ALTER TABLE website_person ADD COLUMN migrate_safely_probe integer')

            started = time.monotonic()
            with mock.patch.object(Command, '_run_migrate', alter), \
                    self.assertLogs('website.management.commands.migrate_safely', logging.ERROR):
                with self.assertRaises(CommandError) as caught:
                    _run()
            elapsed = time.monotonic() - started
        finally:
            blocker.rollback()
            blocker.close()

        error = caught.exception
        self.assertEqual(error.returncode, RETRY_EXIT_STATUS)
        self.assertIn('SQLSTATE 55P03 (LOCK_NOT_AVAILABLE)', str(error))
        self.assertIn('Retry the deploy', str(error))
        self.assertIn('while migrating', str(error))
        self.assertLess(elapsed, 30)  # gave up on the timeout, not a hang
        self.assertIsNone(error.__cause__)
        self.assertTrue(error.__suppress_context__)
        # Nothing was applied: the ALTER rolled back.
        with connection.cursor() as cursor:
            columns = [c.name for c in connection.introspection.get_table_description(
                cursor, 'website_person')]
        self.assertNotIn('migrate_safely_probe', columns)

    def test_row_data_in_an_error_never_reaches_the_report(self):
        """A 23502's DETAIL is the whole failing row. Only the class, code and
        catalog names may come out: not in stdout, stderr, the exception or
        the log."""
        def violate(command, out):
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute('CREATE TEMP TABLE pii_probe (id integer, secret text, flag text NOT NULL)')
                cursor.execute('INSERT INTO pii_probe VALUES (1, %s, %s)', [CANARY, 'x'])
                cursor.execute('UPDATE pii_probe SET flag = NULL')

        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(Command, '_run_migrate', violate), \
                self.assertLogs('website', logging.DEBUG) as logs:
            with self.assertRaises(CommandError) as caught:
                call_command('migrate_safely', stdout=stdout, stderr=stderr)

        error = caught.exception
        # The canary really was in the database's message...
        driver_error = error.__context__.__cause__
        self.assertIn(CANARY, driver_error.diag.message_detail)
        # ...and is nowhere in what the command reports.
        for text in (str(error), stdout.getvalue(), stderr.getvalue(), '\n'.join(logs.output)):
            self.assertNotIn(CANARY, text)
        self.assertEqual(error.returncode, 1)
        self.assertIn('IntegrityError', str(error))
        self.assertIn('SQLSTATE 23502 (NOT_NULL_VIOLATION)', str(error))
        self.assertIn('table=pii_probe', str(error))
        self.assertIn('column=flag', str(error))
        self.assertNotIn('Retry', str(error))


class DescribeFailureTests(SimpleTestCase):
    def test_a_plain_exception_is_named_only(self):
        self.assertEqual(describe_failure(ValueError('secret row data')), 'ValueError')

    def test_migration_graph_errors_keep_their_message(self):
        from django.db.migrations.exceptions import NodeNotFoundError
        text = describe_failure(NodeNotFoundError('website.0002 needs website.0001', ('website', '0001')))
        self.assertEqual(text, 'NodeNotFoundError, website.0002 needs website.0001')

    def test_schema_missing_drops_the_driver_message(self):
        from django.db.migrations.exceptions import MigrationSchemaMissing
        text = describe_failure(MigrationSchemaMissing('Unable to create the django_migrations table (secret)'))
        self.assertEqual(text, 'MigrationSchemaMissing')

    def test_odd_identifiers_are_withheld(self):
        class Diag:
            table_name = 'website_person'
            column_name = 'a name with spaces; and data'
            schema_name = constraint_name = datatype_name = None

        class DriverError(Exception):
            pgcode = '23505'
            diag = Diag()

        try:
            try:
                raise DriverError('Key (email)=(someone@example.org) already exists')
            except DriverError as inner:
                raise RuntimeError('wrapped') from inner
        except RuntimeError as exc:
            text = describe_failure(exc)
        self.assertEqual(
            text, 'RuntimeError, SQLSTATE 23505 (UNIQUE_VIOLATION), table=website_person, '
                  'column=(withheld)')
