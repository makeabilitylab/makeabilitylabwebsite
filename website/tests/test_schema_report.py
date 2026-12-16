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

import ast
import json
import logging
import os
import re
import tempfile
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.db import connection, models
from django.db.migrations.exceptions import NodeNotFoundError
from django.db.migrations.loader import MigrationLoader
from django.http import HttpResponse
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse

from website.admin.data_health import views as data_health_views
from website.models import Banner, Keyword, Talk
from website.tests.base import DatabaseTestCase, fire_deferred_constraints
from website.utils.schema_introspection import collect_database_schema, normalize_type
from website.utils.schema_report import (
    diff_schemas,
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

    def test_difference_count_matches_rows_shown(self):
        """The pk_generation summary is one diff entry but one row per style."""
        _sql(
            "ALTER TABLE website_keyword ALTER COLUMN id DROP IDENTITY",
            "ALTER TABLE website_sponsor ALTER COLUMN id DROP IDENTITY",
            "CREATE SEQUENCE legacy_seq",
            "ALTER TABLE website_sponsor ALTER COLUMN id SET DEFAULT nextval('legacy_seq'::regclass)",
        )
        self.client.force_login(self.superuser)
        resp = self.client.get(reverse(PAGE))
        self.assertEqual(len(_diff(kind="pk_generation")), 1)
        self.assertEqual(resp.context["diff_count"], 2)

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
             "git_sha", "django_version", "postgres_version", "postgres_server_version"},
        )

    def test_no_credential_like_keys(self):
        report = build_schema_report()
        for key in _walk_keys(report):
            self.assertNotRegex(key.lower(), r"host|user|password|dbname|owner|acl", msg=key)
        # The key check and the meta allowlist are the real guard. As a
        # value check, only the database name is distinctive enough: the
        # host is "db" in local dev, and the test user and password ("admin",
        # "password") are also an app label and a column name.
        self.assertNotIn(connection.settings_dict["NAME"], json.dumps(report))

    def test_download_is_never_logged(self):
        """debug.log is under web-served media, so the report must not reach it."""
        # Patch Logger._log rather than use assertNoLogs: the project's
        # loggers do not all propagate to the root logger.
        self.client.force_login(self.superuser)
        with mock.patch.object(logging.Logger, "_log", autospec=True) as log:
            resp = self.client.get(reverse(DOWNLOAD))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(log.call_args_list, [])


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
        # The model says varchar(500) (#1534); any other width is type drift.
        _sql(
            "ALTER TABLE website_person ALTER COLUMN url_name TYPE varchar(1000)",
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

    def test_each_index_constraint_is_on_its_own_table(self):
        """A foreign key relies on the referenced table's index but does not
        own it; only the PK/unique/exclusion constraint it implements does."""
        report = build_schema_report()
        for table in report["database"]["tables"]:
            own = {c["name"] for c in table["constraints"]}
            for index in table["indexes"]:
                if index["constraint"]:
                    self.assertIn(index["constraint"], own, msg=(table["name"], index["name"]))

    def test_unique_index_referenced_by_fk_is_still_extra(self):
        _sql(
            "CREATE UNIQUE INDEX legacy_title_uq ON website_banner (title)",
            "CREATE TABLE website_r1ref (t varchar(255) REFERENCES website_banner (title))",
        )
        extra = _diff(table="website_banner", kind="extra_index")
        self.assertEqual([e["columns"] for e in extra], [["title"]])

    def test_constraints_on_same_columns_keep_their_own_definitions(self):
        _sql(
            "ALTER TABLE website_banner ADD CONSTRAINT legacy_c1 CHECK (id >= 0)",
            "ALTER TABLE website_banner ADD CONSTRAINT legacy_c2 CHECK (id <= 100000)",
            "ALTER TABLE website_banner ADD CONSTRAINT legacy_u1 UNIQUE (title)",
            "ALTER TABLE website_banner ADD CONSTRAINT legacy_u2 UNIQUE (title) DEFERRABLE",
        )
        entries = _diff(table="website_banner", kind="extra_constraint")
        checks = sorted(e["database"] for e in entries if e["type"] == "check")
        uniques = sorted(e["database"] for e in entries if e["type"] == "unique")
        self.assertEqual(checks, ["CHECK ((id <= 100000))", "CHECK ((id >= 0))"])
        self.assertEqual(uniques, ["UNIQUE (title)", "UNIQUE (title) DEFERRABLE"])

    def test_expected_check_constraint_is_derived(self):
        """No website field produces a check today; pin the path anyway."""
        field = Keyword._meta.get_field("keyword")
        params = dict(field.db_parameters(connection), check='"keyword" <> \'\'')
        # Patch this field instance only, not CharField class-wide.
        with mock.patch.object(field, "db_parameters", return_value=params):
            entries = _diff(table="website_keyword", kind="missing_constraint")
        self.assertEqual([(e["type"], e["columns"]) for e in entries], [("check", ["keyword"])])

    def test_invalid_index_does_not_match_and_is_marked(self):
        """An invalid index (a failed CREATE INDEX CONCURRENTLY) cannot be
        made inside a test transaction, so flip the flag in the collected
        schema and diff that."""
        database = collect_database_schema()
        banner = next(t for t in database["tables"] if t["name"] == "website_banner")
        index = next(i for i in banner["indexes"]
                     if i["columns"] == ["project_id"] and not i["constraint"])
        index["valid"] = False
        entries = [e for e in diff_schemas(database) if e["table"] == "website_banner"]
        self.assertEqual(
            [(e["kind"], e["columns"]) for e in entries],
            [("extra_index", ["project_id"]), ("missing_index", ["project_id"])],
        )
        self.assertTrue(entries[0]["database"].endswith("-- INVALID"))

    def test_extra_unique_beside_djangos_shows_the_handmade_definition(self):
        """The hand-made constraint's name sorts after Django's, so taking the
        first definition would show Django's plain one."""
        _sql("ALTER TABLE website_news ADD CONSTRAINT zz_legacy_u UNIQUE (slug) DEFERRABLE")
        entries = _diff(table="website_news", kind="extra_constraint")
        self.assertEqual([e["database"] for e in entries], ["UNIQUE (slug) DEFERRABLE"])

    def test_multi_column_fk_keeps_referenced_column_order(self):
        _sql(
            "CREATE TABLE website_legacy_target (a integer, b integer, UNIQUE (b, a))",
            "CREATE TABLE website_legacy_ref (x integer, y integer, "
            "FOREIGN KEY (x, y) REFERENCES website_legacy_target (b, a))",
        )
        table = next(t for t in build_schema_report()["database"]["tables"]
                     if t["name"] == "website_legacy_ref")
        (fk,) = [c for c in table["constraints"] if c["type"] == "fk"]
        self.assertEqual(fk["columns"], ["x", "y"])
        self.assertEqual(fk["references"], {"table": "website_legacy_target", "columns": ["b", "a"]})

    def test_fk_target_name_is_unquoted(self):
        _sql(
            'CREATE TABLE "website_Legacy_Mixed" (id integer PRIMARY KEY)',
            'ALTER TABLE website_banner ADD COLUMN legacy_ref integer '
            'REFERENCES "website_Legacy_Mixed" (id)',
        )
        entries = [e for e in _diff(table="website_banner", kind="extra_constraint")
                   if e["type"] == "fk"]
        self.assertEqual([e["database"] for e in entries], ["REFERENCES website_Legacy_Mixed.id"])

    def test_hash_or_descending_index_does_not_satisfy_btree(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'website_banner' "
                "AND indexdef LIKE '%(project_id)%'"
            )
            (index_name,) = cursor.fetchone()
        for replacement in (
            "CREATE INDEX legacy_ix ON website_banner USING hash (project_id)",
            "CREATE INDEX legacy_ix ON website_banner (project_id DESC)",
            "CREATE INDEX legacy_ix ON website_banner (project_id ASC NULLS FIRST)",
        ):
            with self.subTest(replacement):
                _sql("SAVEPOINT s")
                try:
                    _sql(f'DROP INDEX "{index_name}"', replacement)
                    report = build_schema_report()
                finally:
                    # Undo even on failure, so one subtest cannot break the next.
                    _sql("ROLLBACK TO SAVEPOINT s")
                self.assertEqual(
                    [e["columns"] for e in _diff(report, table="website_banner", kind="missing_index")],
                    [["project_id"]],
                )
                self.assertEqual(
                    [e["columns"] for e in _diff(report, table="website_banner", kind="extra_index")],
                    [["project_id"]],
                )

    def test_fk_to_another_schema_names_its_target(self):
        _sql(
            "CREATE SCHEMA legacy_other",
            "CREATE TABLE legacy_other.t (id integer PRIMARY KEY)",
            "ALTER TABLE website_banner ADD COLUMN legacy_ref integer REFERENCES legacy_other.t (id)",
        )
        entries = [e for e in _diff(table="website_banner", kind="extra_constraint")
                   if e["type"] == "fk"]
        self.assertEqual([e["database"] for e in entries], ["REFERENCES legacy_other.t.id"])

    def test_column_position_is_a_rank_not_attnum(self):
        _sql(
            "ALTER TABLE website_keyword ADD COLUMN legacy_gone integer",
            "ALTER TABLE website_keyword DROP COLUMN legacy_gone",
            "ALTER TABLE website_keyword ADD COLUMN legacy_new integer",
        )
        table = next(t for t in build_schema_report()["database"]["tables"]
                     if t["name"] == "website_keyword")
        positions = [c["position"] for c in table["columns"]]
        self.assertEqual(positions, list(range(1, len(positions) + 1)))

    def test_normalize_type_equates_time_spellings(self):
        self.assertEqual(normalize_type("time"), normalize_type("time without time zone"))
        self.assertEqual(normalize_type("time(3)"), normalize_type("time(3) without time zone"))
        self.assertNotEqual(normalize_type("time"), normalize_type("time with time zone"))
        self.assertEqual(normalize_type("time[]"), normalize_type("time without time zone[]"))

    def test_shared_module_imports_only_re_and_django_db(self):
        """The startup command imports it and the entrypoint ignores that
        command's exit status, so an import error would silently stop the
        startup schema repair."""
        import website.utils.schema_introspection as module

        with open(module.__file__, encoding="utf-8") as source:
            tree = ast.parse(source.read())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module)
        self.assertEqual(imported, {"re", "django.db"})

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
        recorded = build_schema_report()["migrations"]["recorded"]
        apps_seen = {row["app"] for row in recorded}
        self.assertIn("auth", apps_seen)
        self.assertIn({"app": "website", "name": "0001_initial"},
                      [{"app": r["app"], "name": r["name"]} for r in recorded])
        self.assertTrue(all(set(r) == {"app", "name", "applied"} for r in recorded))

    def test_committed_website_migrations_are_on_disk_and_applied(self):
        """website/migrations/ is committed (#1317): the test database is
        built from it, so its files are on disk and all recorded."""
        on_disk = build_schema_report()["migrations"]["on_disk"]["website"]
        self.assertEqual(on_disk["module"], "website.migrations")
        self.assertIn("0001_initial", on_disk["on_disk"])
        self.assertEqual(on_disk["on_disk_unapplied"], [])
        self.assertEqual(on_disk["applied_not_on_disk"], [])

    def test_loader_failure_reports_exception_class_only(self):
        with mock.patch.object(
            MigrationLoader, "load_disk", side_effect=ValueError("SECRET detail /some/path"),
        ):
            state = collect_migration_state()
        self.assertEqual(state["loader_error"], "ValueError")
        self.assertNotIn("SECRET", json.dumps(state))
        # The directory facts do not need the loader and are still reported.
        self.assertIn("directory_exists", state["on_disk"]["website"])
        self.assertIn("directory_writable", state["on_disk"]["website"])
        # Unread files are not "missing": nothing is listed as recorded but
        # not on disk when the files could not be read.
        for app, info in state["on_disk"].items():
            self.assertEqual(info["applied_not_on_disk"], [], msg=app)

    def test_broken_graph_still_lists_files_on_disk(self):
        """A missing dependency breaks the graph, not the file listing."""
        with mock.patch.object(
            MigrationLoader, "build_graph", side_effect=NodeNotFoundError("x", ("a", "b")),
        ):
            state = collect_migration_state()
        self.assertIsNone(state["loader_error"])
        self.assertIn("0001_initial", state["on_disk"]["auth"]["on_disk"])
        self.assertIn("directory_exists", state["on_disk"]["website"])

    def test_page_shows_directory_facts_after_loader_error(self):
        user = User.objects.create_superuser("root", "r@example.com", "pw")
        self.client.force_login(user)
        with mock.patch.object(MigrationLoader, "load_disk", side_effect=ValueError("x")):
            resp = self.client.get(reverse(PAGE))
        self.assertContains(resp, "Could not read the migration files on disk (ValueError)")
        self.assertContains(resp, "Directory writable by the site")


class SchemaReportPrivilegeTests(DatabaseTestCase):
    """Can the site's role run the migrations' DDL? (#1317)"""

    def test_superuser_owning_every_table(self):
        ownership = build_schema_report()["privileges"]
        # Booleans only: never a role name.
        self.assertIsInstance(ownership["role_rolsuper"], bool)
        self.assertEqual(set(ownership), {"role_rolsuper", "tables"})
        self.assertIs(ownership["role_rolsuper"], True)  # CI's admin role
        names = [t["name"] for t in ownership["tables"]]
        self.assertIn("website_person", names)
        self.assertEqual(names, sorted(names))
        self.assertTrue(all(t["role_owns_table"] for t in ownership["tables"]))
        self.assertTrue(all(set(t) == {"name", "role_owns_table"}
                            for t in ownership["tables"]))

    def test_table_owned_by_another_role_is_flagged_on_the_page(self):
        # Both statements roll back with the test's transaction.
        _sql("CREATE ROLE schema_report_other_owner NOLOGIN")
        _sql("CREATE TABLE schema_report_not_mine (id integer)")
        _sql("ALTER TABLE schema_report_not_mine OWNER TO schema_report_other_owner")
        tables = {t["name"]: t["role_owns_table"]
                  for t in build_schema_report()["privileges"]["tables"]}
        self.assertIs(tables["schema_report_not_mine"], False)
        self.assertIs(tables["website_person"], True)

        user = User.objects.create_superuser("root", "r@example.com", "pw")
        self.client.force_login(user)
        resp = self.client.get(reverse(PAGE))
        self.assertContains(resp, "Tables the site's role does not own")
        self.assertContains(resp, "schema_report_not_mine")
        # No role names, ours or the other owner's.
        self.assertNotContains(resp, "schema_report_other_owner")
