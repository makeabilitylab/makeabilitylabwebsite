"""
Tests for the ``add_missing_model_columns`` management command.

The command runs on every container start (docker-entrypoint.sh) right after
the migrate steps. It is a safety net for a database whose schema has fallen
behind the models because a deploy's ``makemigrations``/``migrate`` added
nothing: it compares every ``website`` model with the live schema and adds
what is missing, additively only.

Each test runs inside ``DatabaseTestCase``'s transaction. PostgreSQL DDL is
transactional, so dropping a column or table here is rolled back with the
rest of the test.
"""

import io
from unittest import mock

from django.core.management import CommandError, call_command
from django.db import DatabaseError, connection

from website.models import Banner, GrantTrackingLink
from website.tests.base import DatabaseTestCase


def _columns(table):
    """Return the set of column names the live database has for ``table``."""
    with connection.cursor() as cursor:
        return {
            col.name
            for col in connection.introspection.get_table_description(cursor, table)
        }


def _tables():
    """Return the set of table names in the live database."""
    with connection.cursor() as cursor:
        return set(connection.introspection.table_names(cursor))


def _drop_field(model, field_name):
    """Drop one model field's column, as a schema that is behind would lack it."""
    with connection.schema_editor() as editor:
        editor.remove_field(model, model._meta.get_field(field_name))


def _run():
    """Run the command and return its stdout."""
    out = io.StringIO()
    call_command("add_missing_model_columns", stdout=out, stderr=io.StringIO())
    return out.getvalue()


class AddMissingModelColumnsTests(DatabaseTestCase):
    def test_restores_missing_nullable_columns_and_banner_query_works(self):
        """The test-server failure: Banner's video columns absent from the DB."""
        missing = ["video_original", "video_conversion_started", "video_conversion_error"]
        for name in missing:
            _drop_field(Banner, name)
        self.assertFalse(set(missing) & _columns(Banner._meta.db_table))

        out = _run()

        self.assertTrue(set(missing) <= _columns(Banner._meta.db_table))
        for name in missing:
            self.assertIn(f"website_banner.{name}", out)
        # The query that returned the 500 now runs.
        list(Banner.objects.displayable())

    def test_second_run_is_a_noop(self):
        _drop_field(Banner, "video_original")
        _run()
        before = _columns(Banner._meta.db_table)

        out = _run()

        self.assertEqual(before, _columns(Banner._meta.db_table))
        self.assertNotIn("Added column", out)
        self.assertIn("nothing to add", out)

    def test_not_null_column_with_default_fills_existing_rows(self):
        """A NOT NULL field with a default, added to a table that has rows.

        ``add_field`` adds the column with the default so existing rows get it,
        then (Django's behaviour for a Python-side default) drops the database
        default again, leaving the column NOT NULL.
        """
        banner = Banner.objects.create(title="Existing row", landing_page=True)
        # The INSERT above queued deferred FK checks in this test's transaction,
        # and PostgreSQL refuses ALTER TABLE while they are pending. Fire them
        # now. (At startup the command runs in its own transaction, so this
        # only matters inside a test.)
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        _drop_field(Banner, "landing_page")
        _drop_field(Banner, "video_conversion_error")

        _run()

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT landing_page, video_conversion_error FROM website_banner WHERE id = %s",
                [banner.pk],
            )
            landing_page, conversion_error = cursor.fetchone()
            cursor.execute(
                "SELECT column_name, is_nullable FROM information_schema.columns "
                "WHERE table_name = 'website_banner' "
                "AND column_name IN ('landing_page', 'video_conversion_error')"
            )
            nullable = dict(cursor.fetchall())
        # The original value is gone with the dropped column; the row gets the
        # field's default, not NULL.
        self.assertIs(landing_page, False)
        self.assertEqual(conversion_error, "")
        self.assertEqual(nullable, {"landing_page": "NO", "video_conversion_error": "NO"})

    def test_creates_a_missing_table(self):
        table = GrantTrackingLink._meta.db_table
        with connection.schema_editor() as editor:
            editor.delete_model(GrantTrackingLink)
        self.assertNotIn(table, _tables())

        out = _run()

        self.assertIn(table, _tables())
        self.assertIn(f"Created table {table}", out)
        self.assertEqual(GrantTrackingLink.objects.count(), 0)

    def test_dry_run_changes_nothing(self):
        _drop_field(Banner, "video_original")

        out = io.StringIO()
        call_command("add_missing_model_columns", "--dry-run", stdout=out)

        self.assertNotIn("video_original", _columns(Banner._meta.db_table))
        self.assertIn("website_banner.video_original", out.getvalue())

    def test_never_drops_extra_columns(self):
        """Additive only: a column the models don't know about is left alone."""
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE website_banner ADD COLUMN legacy_extra integer")

        _run()

        self.assertIn("legacy_extra", _columns(Banner._meta.db_table))

    def test_a_failed_repair_is_reported_and_exits_non_zero(self):
        """One repair that fails must not hide the others or pass silently."""
        _drop_field(Banner, "video_original")
        editor_class = type(connection.schema_editor())

        with mock.patch.object(editor_class, "add_field", side_effect=DatabaseError("boom")):
            with self.assertRaises(CommandError) as ctx:
                _run()

        self.assertIn("website_banner.video_original", str(ctx.exception))
        self.assertIn("DatabaseError", str(ctx.exception))
        self.assertNotIn("boom", str(ctx.exception))  # error text can quote values
        # The test's own transaction is still usable afterwards.
        self.assertEqual(Banner.objects.count(), 0)
