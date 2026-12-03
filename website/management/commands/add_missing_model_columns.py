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

* If the model's table is missing, it creates the table (``create_model``),
  which also creates the model's auto-created many-to-many tables.
* Otherwise it adds each local concrete field whose column is missing
  (``add_field``), and creates any auto-created many-to-many table that is
  missing.

What it never does: drop, alter, rename or retype anything. Extra columns and
tables the models no longer mention are left alone, and a column whose type
differs from the model is not touched. It logs table and column names only,
never row values.

Each repair runs in its own transaction. One that fails (e.g. a NOT NULL field
with no default on a table that has rows) is logged and skipped, the others
still apply, and the command exits non-zero at the end.

Usage::

    python manage.py add_missing_model_columns            # repair
    python manage.py add_missing_model_columns --dry-run  # report only
"""

import logging

from django.apps import apps
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

_logger = logging.getLogger(__name__)

APP_LABEL = 'website'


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
        dry_run = options['dry_run']
        self._failures = []
        self._changes = 0

        for model in apps.get_app_config(APP_LABEL).get_models():
            meta = model._meta
            if meta.proxy or not meta.managed:
                continue
            if meta.db_table not in self._table_names():
                # create_model also builds the auto-created M2M tables.
                self._apply(
                    dry_run,
                    f"Created table {meta.db_table}",
                    lambda editor, m=model: editor.create_model(m),
                )
                continue

            existing = self._column_names(meta.db_table)
            for field in meta.local_concrete_fields:
                if field.column in existing:
                    continue
                self._apply(
                    dry_run,
                    f"Added column {meta.db_table}.{field.column}",
                    lambda editor, m=model, f=field: editor.add_field(m, f),
                )

            for field in meta.local_many_to_many:
                through = field.remote_field.through
                if not through._meta.auto_created:
                    continue  # an explicit through model is checked on its own
                if through._meta.db_table in self._table_names():
                    continue
                self._apply(
                    dry_run,
                    f"Created table {through._meta.db_table}",
                    lambda editor, t=through: editor.create_model(t),
                )

        if self._changes == 0 and not self._failures:
            self._report("add_missing_model_columns: schema matches the models, nothing to add")
        if self._failures:
            raise CommandError(
                "add_missing_model_columns could not apply: " + "; ".join(self._failures)
            )

    def _apply(self, dry_run, description, operation):
        """Run one schema operation in its own transaction and report it."""
        if dry_run:
            self._changes += 1
            self._report(f"[dry run] would do: {description}")
            return
        try:
            with transaction.atomic():
                with connection.schema_editor(atomic=False) as editor:
                    operation(editor)
        except Exception as exc:  # report and keep going; never stop startup here
            # Only the exception class: database error text can quote values.
            self._failures.append(f"{description} ({type(exc).__name__})")
            _logger.error("add_missing_model_columns failed: %s (%s)", description, type(exc).__name__)
            self.stderr.write(f"FAILED: {description} ({type(exc).__name__})")
            return
        self._changes += 1
        self._report(description)

    def _report(self, message):
        _logger.info(message)
        self.stdout.write(message)

    @staticmethod
    def _table_names():
        with connection.cursor() as cursor:
            return set(connection.introspection.table_names(cursor))

    @staticmethod
    def _column_names(table):
        with connection.cursor() as cursor:
            return {
                col.name
                for col in connection.introspection.get_table_description(cursor, table)
            }
