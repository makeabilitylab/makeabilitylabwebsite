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
import re
from unittest import mock

from django.core.management import CommandError, call_command
from django.db import DatabaseError, connection

from website.models import Banner, GrantTrackingLink, Keyword, News, Talk
from website.tests.base import DatabaseTestCase, fire_deferred_constraints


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


def _run_capture():
    """Run the command; return (stdout, stderr, CommandError or None)."""
    out, err = io.StringIO(), io.StringIO()
    try:
        call_command("add_missing_model_columns", stdout=out, stderr=err)
        exc = None
    except CommandError as e:
        exc = e
    return out.getvalue(), err.getvalue(), exc


def _website_tables():
    """Every table the website app's models (and their auto M2M tables) use."""
    from django.apps import apps

    names = set()
    for model in apps.get_app_config("website").get_models(include_auto_created=True):
        names.add(model._meta.db_table)
    return names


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
        fire_deferred_constraints()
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

        self.assertIn("Could not add column website_banner.video_original", str(ctx.exception))
        self.assertIn("DatabaseError", str(ctx.exception))
        self.assertNotIn("boom", str(ctx.exception))  # error text can quote values
        # The test's own transaction is still usable afterwards.
        self.assertEqual(Banner.objects.count(), 0)

    def test_other_repairs_still_apply_after_a_real_failure(self):
        """A NOT NULL, no-default column on a populated table fails for real
        (IntegrityError); the other missing column is still added, and no row
        value appears anywhere in the output."""
        Banner.objects.create(title="SECRET-TITLE-123", landing_page=True)
        Keyword.objects.create(keyword="SECRET-KW")
        fire_deferred_constraints()
        _drop_field(Keyword, "keyword")
        _drop_field(Banner, "video_original")

        out, err, exc = _run_capture()

        self.assertIsNotNone(exc)
        self.assertIn("Could not add column website_keyword.keyword", str(exc))
        self.assertNotIn("keyword", _columns("website_keyword"))
        self.assertIn("video_original", _columns("website_banner"))
        for blob in (out, err, str(exc)):
            self.assertNotIn("SECRET", blob)
        self.assertEqual(Banner.objects.count(), 1)  # transaction still usable

    def test_failed_index_rolls_the_column_back(self):
        """Per-repair atomicity: if the deferred CREATE INDEX after add_field
        fails, the column must not stay behind without its index (the next run
        would see the column and never add the index)."""
        _drop_field(Banner, "project")
        editor_class = type(connection.schema_editor())
        original_execute = editor_class.execute

        def failing_index(editor, sql, params=()):
            if "CREATE INDEX" in str(sql):
                raise DatabaseError("index failure")
            return original_execute(editor, sql, params)

        with mock.patch.object(editor_class, "execute", failing_index):
            _, _, exc = _run_capture()

        self.assertIsNotNone(exc)
        self.assertNotIn("project_id", _columns("website_banner"))

    def test_fk_and_unique_columns_get_their_index_and_constraint(self):
        _drop_field(Banner, "project")
        _drop_field(News, "slug")

        out, err, exc = _run_capture()

        self.assertIsNone(exc, (out, err))
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT indexname FROM pg_indexes "
                "WHERE tablename IN ('website_banner', 'website_news')"
            )
            indexes = {row[0] for row in cursor.fetchall()}
            cursor.execute(
                "SELECT conname, contype FROM pg_constraint "
                "WHERE conrelid IN ('website_banner'::regclass, 'website_news'::regclass)"
            )
            constraints = cursor.fetchall()
        self.assertTrue(any("project_id" in name for name in indexes))
        self.assertTrue(any("project_id" in name and kind == "f" for name, kind in constraints))
        self.assertTrue(any("slug" in name and kind == "u" for name, kind in constraints))

    def test_missing_sortedm2m_through_table_is_recreated(self):
        through = Talk.authors.through
        table = through._meta.db_table
        with connection.schema_editor() as editor:
            editor.delete_model(through)
        self.assertNotIn(table, _tables())

        out, err, exc = _run_capture()

        self.assertIsNone(exc, (out, err))
        self.assertIn(f"Created table {table}", out)
        self.assertIn("sort_value", _columns(table))

    def test_all_tables_missing_converges_in_one_run(self):
        """Fresh-DB case: the website models reference each other in cycles
        (Publication/Talk/Poster/Video, Project.featured_video). All tables are
        created in one schema editor, so one run is enough."""
        website_tables = _website_tables()
        with connection.cursor() as cursor:
            for table in website_tables:
                cursor.execute(f'DROP TABLE IF EXISTS "{table}" CASCADE')
        self.assertFalse(website_tables & _tables())

        out, err, exc = _run_capture()

        self.assertIsNone(exc, (out, err))
        self.assertTrue(website_tables <= _tables())
        self.assertNotIn("WARNING", err)
        out2, err2, exc2 = _run_capture()
        self.assertIsNone(exc2)
        self.assertIn("nothing to add", out2)
        self.assertEqual(err2, "")

    def test_renamed_column_becomes_a_new_empty_column(self):
        """Documented limit: a rename is not detected; the old column stays."""
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE website_banner RENAME COLUMN alt_text TO alt_text_old")

        _, _, exc = _run_capture()

        self.assertIsNone(exc)
        self.assertIn("alt_text", _columns("website_banner"))
        self.assertIn("alt_text_old", _columns("website_banner"))

    def test_matching_schema_reports_no_drift(self):
        out, err, exc = _run_capture()
        self.assertIsNone(exc)
        self.assertEqual(err, "")

    def test_type_and_nullability_drift_is_warned_not_repaired(self):
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE website_banner ALTER COLUMN title TYPE text")
            cursor.execute("ALTER TABLE website_banner ALTER COLUMN landing_page DROP NOT NULL")

        out, err, exc = _run_capture()

        self.assertIsNone(exc)
        self.assertIn("Type drift on website_banner.title", err)
        self.assertIn("Nullability drift on website_banner.landing_page", err)
        # Per-column warnings go to stderr/log only; stdout carries just the
        # final summary line.
        self.assertNotIn("Type drift", out)
        self.assertNotIn("Nullability drift", out)
        self.assertEqual(_columns("website_banner") & {"title"}, {"title"})
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_name = 'website_banner' AND column_name = 'title'"
            )
            self.assertEqual(cursor.fetchone()[0], "text")  # not altered back


class FinalLineTests(DatabaseTestCase):
    """The last line must not read as "no drift" when drift was warned (#1492)."""

    def test_final_line_counts_drift_warnings(self):
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE website_banner ALTER COLUMN title TYPE text")
            cursor.execute("ALTER TABLE website_banner ALTER COLUMN landing_page DROP NOT NULL")

        out, err, exc = _run_capture()

        self.assertIsNone(exc)
        self.assertNotIn("schema matches", out)
        self.assertIn(
            "add_missing_model_columns: nothing to add; 2 drift warnings (not repaired)", out
        )

    def test_one_drift_warning_is_singular(self):
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE website_banner ALTER COLUMN title TYPE text")

        out, _, _ = _run_capture()

        self.assertIn("nothing to add; 1 drift warning (not repaired)", out)

    def test_matching_schema_still_says_schema_matches(self):
        out, err, exc = _run_capture()

        self.assertIsNone(exc)
        self.assertIn("add_missing_model_columns: schema matches the models, nothing to add", out)

    def test_dry_run_final_line(self):
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE website_banner ALTER COLUMN title TYPE text")

        out = io.StringIO()
        call_command("add_missing_model_columns", "--dry-run", stdout=out, stderr=io.StringIO())

        self.assertIn("nothing to add; 1 drift warning (not repaired)", out.getvalue())
        self.assertNotIn("schema matches", out.getvalue())

    def test_command_and_report_agree_on_column_drift(self):
        """The startup command and the admin report share one drift check."""
        from website.utils.schema_report import build_schema_report

        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE website_banner ALTER COLUMN title TYPE text")
            cursor.execute("ALTER TABLE website_talk ALTER COLUMN talk_type TYPE varchar")
            cursor.execute("ALTER TABLE website_news ALTER COLUMN author_id SET NOT NULL")
            cursor.execute("ALTER TABLE website_person ALTER COLUMN url_name DROP NOT NULL")

        _, err, _ = _run_capture()
        warned = set()
        for line in err.splitlines():
            match = re.match(r"WARNING: (Type|Nullability) drift on (\w+)\.(\w+):", line)
            if match:
                kind = "type" if match.group(1) == "Type" else "nullability"
                warned.add((match.group(2), match.group(3), kind))

        reported = {
            (entry["table"], entry["columns"][0], entry["kind"])
            for entry in build_schema_report()["diff"]
            if entry["kind"] in ("type", "nullability")
        }
        self.assertEqual(len(warned), 4)
        self.assertEqual(warned, reported)
