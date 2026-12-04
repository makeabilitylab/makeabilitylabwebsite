# website/management/commands/add_missing_model_columns.py

"""
Add any table or column the ``website`` models define but the database lacks.

Why this exists: ``website/migrations/`` is gitignored and regenerated on each
server at container start (``makemigrations`` then ``migrate`` in
docker-entrypoint.sh). When that step adds nothing, for example because the
container cannot write the migrations directory, new model fields never reach
the database and every query on that model fails with
``column ... does not exist``. This command repairs the schema directly with
Django's schema editor, so it does not depend on migration files at all.

What it does, for every concrete, managed model in the ``website`` app:

1. **Missing tables.** Every missing model table, and every missing
   auto-created many-to-many table (sortedm2m ones included), is created in
   ONE schema editor and ONE transaction, as a migration would. PostgreSQL
   foreign keys are emitted as deferred SQL that runs when the editor exits,
   so new tables that reference each other, or form a cycle, are created
   together in a single run. If any of them fails, none is created.
2. **Missing columns.** For each local concrete field whose column is absent
   on an existing table, ``add_field`` adds it with its field-level index,
   unique constraint and foreign key. Each column is its own transaction, so a
   column whose index or constraint fails is rolled back rather than left
   half-repaired, and the other columns still apply.
3. **Drift report.** For each column that exists, it logs a WARNING when the
   database type or nullability differs from the model. Report only.

What it never does: drop, alter, rename or retype anything. In particular:

* A renamed field looks like a new field: its column is added empty and the
  old column, with the data, is left in place.
* Model-level ``Meta.indexes``, ``Meta.constraints`` and ``unique_together``
  are not created for an added column (field-level ``unique``/``db_index``/FK
  are).
* Type and nullability drift is reported (step 3), never repaired.
* Columns missing from an existing many-to-many table are not added (e.g.
  sortedm2m's ``sort_value``; ``fix_sortedm2m_columns`` covers that).

Output names tables, columns and types only, never row values; a failure
reports only the exception class, because database error text can quote
values. Each transaction sets ``lock_timeout`` so a stale lock cannot hang
container startup. Any failure makes the command exit non-zero at the end.

If migrations are later committed (#1317), any ``AddField`` or ``CreateModel``
for something this command already added must be idempotent (or applied with
``--fake-initial``/faked), or ``migrate website`` fails with DuplicateColumn or
DuplicateTable.

Usage::

    python manage.py add_missing_model_columns            # repair
    python manage.py add_missing_model_columns --dry-run  # report only
"""

import logging
import re

from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

_logger = logging.getLogger(__name__)

APP_LABEL = 'website'

# Bounds how long one repair waits for a table lock before giving up.
LOCK_TIMEOUT = '10s'


def _normalize_type(db_type):
    """Map Django's ``db_type()`` spelling and PostgreSQL's ``format_type()``
    spelling of a column type to one comparable string.

    >>> _normalize_type('varchar(255)') == _normalize_type('character varying(255)')
    True
    """
    t = db_type.lower().strip()
    t = re.sub(r'\s*,\s*', ',', t)
    t = re.sub(r'^varchar\b', 'character varying', t)
    t = re.sub(r'^char\b', 'character', t)
    return t


class Command(BaseCommand):
    help = (
        "Additively repairs the database schema: creates missing tables and adds "
        "missing columns for every model in the website app. Never drops or alters."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Report what is missing without changing the database.',
        )

    def handle(self, *args, **options):
        self._dry_run = options['dry_run']
        self._failures = []
        self._changes = 0

        models = [
            m for m in apps.get_app_config(APP_LABEL).get_models()
            if not m._meta.proxy and m._meta.managed
        ]
        tables = self._table_names()

        self._create_missing_tables(models, tables)
        tables = self._table_names()
        self._add_missing_columns(models, tables)
        self._report_drift(models, tables)

        if self._changes == 0 and not self._failures:
            self._report("add_missing_model_columns: schema matches the models, nothing to add")
        if self._failures:
            raise CommandError(
                "add_missing_model_columns could not apply: " + "; ".join(self._failures)
            )

    # -- step 1 ---------------------------------------------------------------

    def _create_missing_tables(self, models, tables):
        """Create every missing model and auto-created M2M table in one go."""
        to_create = []  # (model, table) pairs
        for model in models:
            if model._meta.db_table not in tables:
                # create_model also creates this model's auto-created M2M tables.
                to_create.append((model, model._meta.db_table))
                continue
            for field in model._meta.local_many_to_many:
                through = field.remote_field.through
                if through._meta.auto_created and through._meta.db_table not in tables:
                    to_create.append((through, through._meta.db_table))
        if not to_create:
            return

        names = [table for _, table in to_create]
        if self._dry_run:
            for table in names:
                self._changes += 1
                self._report(f"[dry run] would create table {table}")
            return

        try:
            with transaction.atomic():
                self._set_lock_timeout()
                with connection.schema_editor(atomic=False) as editor:
                    for model, _ in to_create:
                        editor.create_model(model)
        except Exception as exc:  # report and keep going; never stop startup here
            self._fail(f"Could not create tables {', '.join(names)}", exc)
            return
        for table in names:
            self._changes += 1
            self._report(f"Created table {table}")

    # -- step 2 ---------------------------------------------------------------

    def _add_missing_columns(self, models, tables):
        """Add each missing column in its own transaction."""
        for model in models:
            table = model._meta.db_table
            if table not in tables:
                continue  # its creation failed above and was already reported
            existing = self._columns(table)
            for field in model._meta.local_concrete_fields:
                if field.column in existing:
                    continue
                name = f"{table}.{field.column}"
                if self._dry_run:
                    self._changes += 1
                    self._report(f"[dry run] would add column {name}")
                    continue
                try:
                    with transaction.atomic():
                        self._set_lock_timeout()
                        with connection.schema_editor(atomic=False) as editor:
                            editor.add_field(model, field)
                except Exception as exc:
                    self._fail(f"Could not add column {name}", exc)
                    continue
                self._changes += 1
                self._report(f"Added column {name}")

    # -- step 3 ---------------------------------------------------------------

    def _report_drift(self, models, tables):
        """WARN when an existing column's type or nullability differs from the model."""
        for model in models:
            table = model._meta.db_table
            if table not in tables:
                continue
            existing = self._columns(table)
            for field in model._meta.local_concrete_fields:
                column = existing.get(field.column)
                if column is None:
                    continue
                db_type, db_nullable = column
                expected = field.db_type(connection)
                if expected and _normalize_type(expected) != _normalize_type(db_type):
                    self._warn(
                        f"Type drift on {table}.{field.column}: database has "
                        f"{db_type}, model expects {expected} (not repaired)"
                    )
                if db_nullable != field.null:
                    self._warn(
                        f"Nullability drift on {table}.{field.column}: database is "
                        f"{'NULL' if db_nullable else 'NOT NULL'}, model is "
                        f"{'NULL' if field.null else 'NOT NULL'} (not repaired)"
                    )

    # -- helpers --------------------------------------------------------------

    def _fail(self, description, exc):
        # Only the exception class: database error text can quote values.
        message = f"{description} ({type(exc).__name__})"
        self._failures.append(message)
        _logger.error("add_missing_model_columns: %s", message)
        self.stderr.write(message)

    def _report(self, message):
        _logger.info(message)
        self.stdout.write(message)

    def _warn(self, message):
        _logger.warning(message)
        self.stderr.write(f"WARNING: {message}")

    @staticmethod
    def _set_lock_timeout():
        with connection.cursor() as cursor:
            cursor.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")

    @staticmethod
    def _table_names():
        with connection.cursor() as cursor:
            return set(connection.introspection.table_names(cursor))

    @staticmethod
    def _columns(table):
        """Return {column name: (formatted type, is nullable)} for ``table``."""
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT a.attname, format_type(a.atttypid, a.atttypmod), NOT a.attnotnull
                FROM pg_attribute a
                WHERE a.attrelid = to_regclass(%s) AND a.attnum > 0 AND NOT a.attisdropped
                """,
                [connection.ops.quote_name(table)],
            )
            return {name: (db_type, nullable) for name, db_type, nullable in cursor.fetchall()}
