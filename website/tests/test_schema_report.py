"""
Tests for the admin Schema report (#1492).

The report is a superuser-only, read-only page under Data Health that shows
how each server's database schema differs from the ``website`` models, plus a
JSON download of the full ``public`` schema. These tests cover:

* access: superuser only, like the rest of Data Health;
* privacy and read-only: only catalog relations and ``django_migrations`` are
  queried, only ``SELECT`` runs, no row value reaches the download, nothing is
  written to disk;
* the diff: a database built from the models is clean, and each kind of drift
  seen (or plausible) on the servers is reported;
* migration state: recorded rows, and a loader failure reported as a class
  name only.

Drift is created with raw DDL inside ``DatabaseTestCase``'s transaction.
PostgreSQL DDL is transactional, so it rolls back with the test.
"""

import json
import os
import re
import tempfile
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.db import connection, models
from django.http import HttpResponse
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse

from website.admin.data_health import views as data_health_views
from website.models import Banner, Keyword, Talk
from website.tests.base import DatabaseTestCase, fire_deferred_constraints
from website.utils.schema_report import (
    META_KEYS,
    build_schema_report,
    collect_migration_state,
)

PAGE = "admin:data_health_schema_report"
DOWNLOAD = "admin:data_health_schema_download"


def _sql(*statements):
    """Run raw DDL/DML in the test transaction."""
    with connection.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)


def _diff(report=None, table=None, kind=None):
    """Return the report's diff entries, optionally filtered."""
    report = report or build_schema_report()
    return [
        entry for entry in report["diff"]
        if (table is None or entry["table"] == table)
        and (kind is None or entry["kind"] == kind)
    ]


def _walk_keys(value):
    """Yield every dict key anywhere inside ``value``."""
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from _walk_keys(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_keys(child)


class SchemaReportAccessTests(DatabaseTestCase):
    """Superuser gating and URL wiring."""

    def setUp(self):
        self.superuser = User.objects.create_superuser("root", "r@example.com", "pw")
        self.staff = User.objects.create_user("staffer", "s@example.com", "pw", is_staff=True)

    def test_superuser_gets_page_and_download(self):
        self.client.force_login(self.superuser)
        for name in (PAGE, DOWNLOAD):
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 200, msg=name)

    def test_staff_nonsuperuser_forbidden(self):
        call_command("setup_admin_groups", verbosity=0)
        editor = User.objects.create_user("editor", "e@example.com", "pw", is_staff=True)
        editor.groups.add(Group.objects.get(name="Editors"))
        for user in (self.staff, editor):
            self.client.force_login(user)
            for name in (PAGE, DOWNLOAD):
                resp = self.client.get(reverse(name))
                self.assertEqual(resp.status_code, 403, msg=(user.username, name))

    def test_anonymous_redirected_to_login(self):
        for name in (PAGE, DOWNLOAD):
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 302, msg=name)
            self.assertIn("/admin/login/", resp["Location"])

    def test_schema_urls_are_not_captured_by_check_slug(self):
        """``data-health/<slug>/`` would match ``schema`` if listed first."""
        self.assertIs(resolve(reverse(PAGE)).func.__wrapped__, data_health_views.schema_report)
        self.assertIs(
            resolve(reverse(DOWNLOAD)).func.__wrapped__, data_health_views.schema_report_download
        )
        self.assertEqual(reverse(PAGE), "/admin/data-health/schema/")

    def test_dashboard_links_to_schema_report(self):
        self.client.force_login(self.superuser)
        resp = self.client.get(reverse("admin:data_health_dashboard"))
        self.assertContains(resp, f'href="{reverse(PAGE)}"')

    def test_page_shows_drift_and_download_link(self):
        _sql("ALTER TABLE website_talk ALTER COLUMN talk_type TYPE varchar")
        self.client.force_login(self.superuser)
        resp = self.client.get(reverse(PAGE))
        self.assertContains(resp, "website_talk")
        self.assertContains(resp, "talk_type")
        self.assertContains(resp, f'href="{reverse(DOWNLOAD)}"')
        self.assertContains(resp, "<caption", html=False)


class SchemaReportPrivacyTests(DatabaseTestCase):
    """Structure only: no user table read, no row values, nothing on disk."""

    # Every relation the report may read: catalog relations plus the one
    # non-catalog table the issue asks for.
    CATALOG = re.compile(r"^(pg_catalog\.)?pg_[a-z_]+$|^information_schema\.[a-z_]+$")

    def setUp(self):
        self.superuser = User.objects.create_superuser("root", "r@example.com", "pw")

    def test_no_user_table_is_queried(self):
        with CaptureQueriesContext(connection) as ctx:
            build_schema_report()
        self.assertTrue(ctx.captured_queries)
        relations = set()
        for query in ctx.captured_queries:
            relations |= set(
                re.findall(r'\b(?:FROM|JOIN)\s+([a-zA-Z_."]+)', query["sql"], re.IGNORECASE)
            )
        for relation in relations:
            relation = relation.replace('"', "")
            self.assertTrue(
                self.CATALOG.match(relation) or relation == "django_migrations",
                msg=f"report reads {relation}",
            )

    def test_report_runs_only_select_statements(self):
        with CaptureQueriesContext(connection) as ctx:
            build_schema_report()
        for query in ctx.captured_queries:
            self.assertRegex(query["sql"].lstrip(), r"^(SELECT|WITH)\b", msg=query["sql"][:80])

    def test_download_contains_no_row_values(self):
        person = self.make_person(first_name="SENTINELFIRST", last_name="SENTINELLAST")
        self.make_news_item(title="SENTINELNEWS", author=person, content="SENTINELBODY")
        User.objects.create_user("SENTINELUSER", "sentinel@example.com", "pw")
        self.client.force_login(self.superuser)
        body = self.client.get(reverse(DOWNLOAD)).content.decode()
        for value in ("SENTINEL", "sentinel@example.com", "r@example.com"):
            self.assertNotIn(value, body)

    def test_download_is_not_written_to_disk(self):
        self.client.force_login(self.superuser)
        with tempfile.TemporaryDirectory() as media, tempfile.TemporaryDirectory() as tmp, \
                tempfile.TemporaryDirectory() as cwd:
            old_cwd = os.getcwd()
            os.chdir(cwd)
            try:
                with override_settings(MEDIA_ROOT=media), \
                        mock.patch.object(tempfile, "tempdir", tmp):
                    resp = self.client.get(reverse(DOWNLOAD))
            finally:
                os.chdir(old_cwd)
            self.assertEqual(resp.status_code, 200)
            self.assertIs(type(resp), HttpResponse)
            for directory in (media, tmp, cwd):
                self.assertEqual(os.listdir(directory), [], msg=directory)

    def test_download_headers(self):
        self.client.force_login(self.superuser)
        for env, expected in (("TEST", "test"), (None, "unknown")):
            with override_settings(DJANGO_ENV=env):
                resp = self.client.get(reverse(DOWNLOAD))
            self.assertEqual(resp["Content-Type"], "application/json")
            self.assertRegex(
                resp["Content-Disposition"],
                rf'^attachment; filename="schema-report-{expected}-\d{{4}}-\d{{2}}-\d{{2}}\.json"$',
            )
            payload = json.loads(resp.content)
            self.assertIn("diff", payload)

    def test_meta_keys_are_the_allowlist(self):
        report = build_schema_report()
        self.assertEqual(set(report["meta"]), set(META_KEYS))
        self.assertEqual(
            set(META_KEYS),
            {"format_version", "generated_at", "django_env", "website_version",
             "git_sha", "django_version", "postgres_version"},
        )

    def test_no_credential_like_keys(self):
        report = build_schema_report()
        for key in _walk_keys(report):
            self.assertNotRegex(key.lower(), r"host|user|password|dbname|owner|acl", msg=key)
        # Connection details never appear as values either. (Only the
        # distinctive ones are checked: the test user and password, "admin"
        # and "password", are also an app label and a column name.)
        dumped = json.dumps(report)
        settings_db = connection.settings_dict
        for value in (settings_db["NAME"], settings_db["HOST"]):
            self.assertNotIn(value, dumped)


class SchemaReportDiffTests(DatabaseTestCase):
    """Model-versus-database differences, both directions."""

    def test_fresh_database_has_no_website_diff(self):
        report = build_schema_report()
        self.assertEqual(report["diff"], [])

    def test_type_drift_like_talk_type(self):
        _sql("ALTER TABLE website_talk ALTER COLUMN talk_type TYPE varchar")
        entries = _diff(table="website_talk", kind="type")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["columns"], ["talk_type"])
        self.assertEqual(entries[0]["database"], "character varying")
        self.assertEqual(entries[0]["model"], "varchar(50)")

    def test_type_and_nullability_drift_like_url_name(self):
        _sql(
            "ALTER TABLE website_person ALTER COLUMN url_name TYPE varchar(500)",
            "ALTER TABLE website_person ALTER COLUMN url_name DROP NOT NULL",
        )
        kinds = {e["kind"] for e in _diff(table="website_person") if e["columns"] == ["url_name"]}
        self.assertEqual(kinds, {"type", "nullability"})

    def test_nullability_drift_like_news_author(self):
        _sql("ALTER TABLE website_news ALTER COLUMN author_id SET NOT NULL")
        entries = _diff(table="website_news", kind="nullability")
        self.assertEqual([e["columns"] for e in entries], [["author_id"]])
        self.assertEqual(entries[0]["database"], "NOT NULL")
        self.assertEqual(entries[0]["model"], "NULL")

    def test_extra_column_and_extra_table_reported(self):
        _sql(
            "ALTER TABLE website_publication_keywords ADD COLUMN sort_value integer",
            "CREATE TABLE website_legacy_thing (id integer)",
        )
        report = build_schema_report()
        extra = _diff(report, table="website_publication_keywords", kind="extra_column")
        self.assertEqual([e["columns"] for e in extra], [["sort_value"]])
        self.assertEqual(len(_diff(report, table="website_legacy_thing", kind="extra_table")), 1)
        # An extra table is one entry, not one per column/index.
        self.assertEqual(len(_diff(report, table="website_legacy_thing")), 1)

    def test_missing_column_and_missing_table_reported(self):
        with connection.schema_editor() as editor:
            editor.remove_field(Banner, Banner._meta.get_field("video_original"))
        _sql("DROP TABLE website_keyword CASCADE")
        report = build_schema_report()
        missing = _diff(report, table="website_banner", kind="missing_column")
        self.assertEqual([e["columns"] for e in missing], [["video_original"]])
        self.assertEqual(len(_diff(report, table="website_keyword", kind="missing_table")), 1)
        self.assertEqual(len(_diff(report, table="website_keyword")), 1)

    def test_default_drift_reported(self):
        _sql("ALTER TABLE website_banner ALTER COLUMN title SET DEFAULT 'x'")
        entries = _diff(table="website_banner", kind="default")
        self.assertEqual([e["columns"] for e in entries], [["title"]])
        self.assertIn("'x'", entries[0]["database"])
        self.assertIsNone(entries[0]["model"])

    def test_serial_pk_default_is_not_default_drift(self):
        _sql(
            "ALTER TABLE website_keyword ALTER COLUMN id DROP IDENTITY",
            "CREATE SEQUENCE website_keyword_id_seq_legacy",
            "ALTER TABLE website_keyword ALTER COLUMN id "
            "SET DEFAULT nextval('website_keyword_id_seq_legacy'::regclass)",
        )
        report = build_schema_report()
        self.assertEqual(_diff(report, kind="default"), [])
        summary = _diff(report, kind="pk_generation")
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]["database"], {"serial": ["website_keyword"]})
        self.assertEqual(summary[0]["model"], "identity")

    def test_missing_and_extra_index_reported(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'website_banner' "
                "AND indexdef LIKE '%(project_id)%'"
            )
            (index_name,) = cursor.fetchone()
        fire_deferred_constraints()
        _sql(
            f'DROP INDEX "{index_name}"',
            "CREATE INDEX legacy_banner_title ON website_banner (title)",
        )
        report = build_schema_report()
        missing = _diff(report, table="website_banner", kind="missing_index")
        self.assertEqual([e["columns"] for e in missing], [["project_id"]])
        extra = _diff(report, table="website_banner", kind="extra_index")
        self.assertEqual([e["columns"] for e in extra], [["title"]])

    def test_renamed_index_is_not_drift(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'website_banner' "
                "AND indexdef LIKE '%(project_id)%'"
            )
            (index_name,) = cursor.fetchone()
        _sql(f'ALTER INDEX "{index_name}" RENAME TO some_old_name')
        self.assertEqual(build_schema_report()["diff"], [])

    def test_missing_unique_and_fk_constraints_reported(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT conname, contype FROM pg_constraint WHERE conrelid IN "
                "('website_news'::regclass, 'website_banner'::regclass) AND contype IN ('u', 'f')"
            )
            constraints = cursor.fetchall()
        slug_unique = next(n for n, t in constraints if t == "u" and "slug" in n)
        banner_fk = next(n for n, t in constraints if t == "f" and "project_id" in n)
        fire_deferred_constraints()
        _sql(
            f'ALTER TABLE website_news DROP CONSTRAINT "{slug_unique}"',
            f'ALTER TABLE website_banner DROP CONSTRAINT "{banner_fk}"',
        )
        report = build_schema_report()
        news = _diff(report, table="website_news", kind="missing_constraint")
        self.assertEqual([(e["type"], e["columns"]) for e in news], [("unique", ["slug"])])
        banner = _diff(report, table="website_banner", kind="missing_constraint")
        self.assertEqual([(e["type"], e["columns"]) for e in banner], [("fk", ["project_id"])])

    def test_fk_target_drift_reported(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT conname FROM pg_constraint WHERE conrelid = 'website_banner'::regclass "
                "AND contype = 'f' AND pg_get_constraintdef(oid) LIKE '%(project_id)%'"
            )
            (banner_fk,) = cursor.fetchone()
        fire_deferred_constraints()
        _sql(
            f'ALTER TABLE website_banner DROP CONSTRAINT "{banner_fk}"',
            "ALTER TABLE website_banner ADD CONSTRAINT legacy_fk FOREIGN KEY (project_id) "
            "REFERENCES website_keyword (id) DEFERRABLE INITIALLY DEFERRED NOT VALID",
        )
        entries = _diff(table="website_banner", kind="fk_target")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["database"], "website_keyword.id")
        self.assertEqual(entries[0]["model"], "website_project.id")

    def test_unhandled_model_construct_is_reported_unsupported(self):
        check = models.CheckConstraint(condition=models.Q(id__gte=0), name="legacy_check")
        with mock.patch.object(Keyword._meta, "constraints", [check]):
            report = build_schema_report()
        entries = _diff(report, table="website_keyword", kind="unsupported")
        self.assertEqual(len(entries), 1)
        self.assertIn("CheckConstraint", entries[0]["model"])

    def test_non_website_tables_are_in_full_schema(self):
        report = build_schema_report()
        names = {t["name"] for t in report["database"]["tables"]}
        self.assertTrue({"auth_user", "django_admin_log", "website_talk"} <= names)
        diff_tables = {e["table"] for e in report["diff"]}
        self.assertFalse({"auth_user", "django_admin_log"} & diff_tables)
        talk = next(t for t in report["database"]["tables"] if t["name"] == "website_talk")
        self.assertTrue(talk["columns"] and talk["indexes"] and talk["constraints"])

    def test_model_side_lists_through_tables(self):
        report = build_schema_report()
        names = {t["name"] for t in report["models"]["tables"]}
        self.assertIn(Talk.authors.through._meta.db_table, names)
        self.assertIn("website_talk", names)

    def test_lists_are_sorted(self):
        _sql("ALTER TABLE website_talk ALTER COLUMN talk_type TYPE varchar")
        _sql("ALTER TABLE website_banner ALTER COLUMN title SET DEFAULT 'x'")
        report = build_schema_report()

        def assert_sorted(items, key, label):
            keys = [key(item) for item in items]
            self.assertEqual(keys, sorted(keys), msg=label)

        db = report["database"]
        assert_sorted(db["tables"], lambda t: t["name"], "database.tables")
        for table in db["tables"]:
            assert_sorted(table["columns"], lambda c: c["position"], f"{table['name']} columns")
            assert_sorted(table["constraints"], lambda c: c["name"], f"{table['name']} constraints")
            assert_sorted(table["indexes"], lambda i: i["name"], f"{table['name']} indexes")
        for key, names in db["other"].items():
            self.assertEqual(names, sorted(names), msg=key)
        assert_sorted(report["models"]["tables"], lambda t: t["name"], "models.tables")
        for table in report["models"]["tables"]:
            assert_sorted(table["columns"], lambda c: c["name"], f"model {table['name']}")
        assert_sorted(
            report["diff"],
            lambda e: (e["table"] or "", e["kind"], e["columns"]),
            "diff",
        )
        assert_sorted(
            report["migrations"]["recorded"], lambda r: (r["app"], r["name"]), "recorded"
        )


class SchemaReportMigrationTests(DatabaseTestCase):
    """Recorded ``django_migrations`` rows and the on-disk view."""

    def test_recorded_migrations_listed_for_all_apps(self):
        _sql(
            "INSERT INTO django_migrations (app, name, applied) "
            "VALUES ('website', '0001_initial', now())"
        )
        recorded = build_schema_report()["migrations"]["recorded"]
        apps_seen = {row["app"] for row in recorded}
        self.assertIn("auth", apps_seen)
        self.assertIn({"app": "website", "name": "0001_initial"},
                      [{"app": r["app"], "name": r["name"]} for r in recorded])
        self.assertTrue(all(set(r) == {"app", "name", "applied"} for r in recorded))

    def test_unmigrated_website_app_is_reported_not_crashed(self):
        user = User.objects.create_superuser("root", "r@example.com", "pw")
        self.client.force_login(user)
        resp = self.client.get(reverse(PAGE))
        self.assertEqual(resp.status_code, 200)
        on_disk = build_schema_report()["migrations"]["on_disk"]
        self.assertIsNone(on_disk["website"]["module"])  # settings_test disables it

    def test_loader_failure_reports_exception_class_only(self):
        with mock.patch(
            "website.utils.schema_report.MigrationLoader",
            side_effect=ValueError("SECRET detail /some/path"),
        ):
            state = collect_migration_state()
        self.assertEqual(state["on_disk"], {"error": "ValueError"})
        self.assertNotIn("SECRET", json.dumps(state))
