"""
Apply migrations as a deploy step, with a lock timeout and a public-safe
failure report (#1317).

The deploy workflows run this in a one-off container after the new image is
built and before the serving container is replaced::

    docker compose run --rm --no-deps -T website python manage.py migrate_safely

It is ``manage.py migrate --noinput`` with three differences:

1. **A lock timeout.** Every connection it opens sets ``lock_timeout`` to
   :data:`LOCK_TIMEOUT` (set through Django's ``connection_created`` signal and
   checked with ``SHOW`` before anything runs). DDL needs an exclusive lock;
   without a timeout, an ``ALTER TABLE`` queued behind a long request would
   block every later query on that table, so the live site would hang until the
   request finished. With it, the statement gives up after a few seconds, the
   migration's transaction rolls back and the deploy fails with a message that
   says to retry (exit status :data:`RETRY_EXIT_STATUS`).
2. **A failure report that is safe in a public log.** The Actions log is
   public. A PostgreSQL error message can quote row data (a 23502 not-null
   violation's DETAIL is the whole failing row), so the report never includes
   the message, only: the exception class, the SQLSTATE code and its name, and
   catalog identifiers (schema, table, column, constraint, data type) from the
   error's diagnostics. The original exception is suppressed (``from None``),
   so no traceback carries it either.
3. **Step labels, flushed as written**, so a failure in the log is next to the
   last thing that ran.

It always runs ``migrate`` even when nothing is pending, because ``migrate``
also creates the content types and permissions of new models (its
``post_migrate`` signal), which ``setup_admin_groups`` relies on.

Exit status: 0 on success, :data:`RETRY_EXIT_STATUS` when a lock was not
available (retry the deploy), 1 on any other failure.

Usage::

    python manage.py migrate_safely
"""

import io
import logging
import re
import sys

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.backends.signals import connection_created
from django.db.migrations.executor import MigrationExecutor

_logger = logging.getLogger(__name__)

LOCK_TIMEOUT = '3s'

# EX_TEMPFAIL from sysexits.h: "try again later".
RETRY_EXIT_STATUS = 75

# SQLSTATE codes that mean "someone else held a lock; nothing is wrong with the
# migration itself". 55P03 is lock_not_available, raised by lock_timeout.
RETRYABLE_PGCODES = {'55P03'}

# Diagnostics fields that name catalog objects. Never message_primary,
# message_detail, message_hint, context or internal_query: those can quote data.
SAFE_DIAG_FIELDS = ('schema_name', 'table_name', 'column_name', 'constraint_name',
                    'datatype_name')

# A catalog identifier as it may appear in the report; anything else is withheld.
_IDENTIFIER_RE = re.compile(r'^[A-Za-z0-9_$.\-]{1,128}$')

# Exceptions whose messages name only migrations and apps, never data. Not the
# whole django.db.migrations.exceptions module: MigrationSchemaMissing quotes
# the driver's message.
_MESSAGE_SAFE_CLASSES = ('AmbiguityError', 'BadMigrationError', 'CircularDependencyError',
                         'InconsistentMigrationHistory', 'InvalidBasesError',
                         'IrreversibleError', 'NodeNotFoundError')
_MAX_MESSAGE_LENGTH = 300


class _OwnCheckFailed(CommandError):
    """A refusal raised by this command itself; its message is ours and safe."""


def _set_lock_timeout(sender, connection, **kwargs):
    """``connection_created`` receiver: set the session's lock timeout."""
    if connection.vendor == 'postgresql':
        with connection.cursor() as cursor:
            cursor.execute(f"SET lock_timeout = '{LOCK_TIMEOUT}'")


def _database_error(exc):
    """Return the driver exception (one with ``pgcode``) in ``exc``'s chain, or None.

    Django re-raises a psycopg2 error as ``django.db.utils.<Class>`` ``from`` the
    original, so the code and diagnostics live on ``__cause__``.
    """
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if getattr(exc, 'pgcode', None):
            return exc
        exc = exc.__cause__ or exc.__context__
    return None


def describe_failure(exc):
    """Return a one-line, public-safe description of a failed migration.

    Example: ``OperationalError, SQLSTATE 55P03 (LOCK_NOT_AVAILABLE),
    table=website_person``.
    """
    parts = [type(exc).__name__]
    if (type(exc).__module__ == 'django.db.migrations.exceptions'
            and type(exc).__name__ in _MESSAGE_SAFE_CLASSES):
        parts.append(str(exc)[:_MAX_MESSAGE_LENGTH])
    db_error = _database_error(exc)
    if db_error is not None:
        pgcode = db_error.pgcode
        try:
            from psycopg2 import errorcodes
            name = errorcodes.lookup(pgcode)
        except (ImportError, KeyError):
            name = 'unknown'
        parts.append(f'SQLSTATE {pgcode} ({name})')
        diag = getattr(db_error, 'diag', None)
        for field in SAFE_DIAG_FIELDS:
            value = getattr(diag, field, None)
            if value:
                shown = value if _IDENTIFIER_RE.fullmatch(value) else '(withheld)'
                parts.append(f'{field.removesuffix("_name")}={shown}')
    return ', '.join(parts)


def is_retryable(exc):
    db_error = _database_error(exc)
    return db_error is not None and db_error.pgcode in RETRYABLE_PGCODES


class _FlushingStream(io.TextIOBase):
    """Write through to ``out`` and flush after every write."""

    def __init__(self, out):
        self._out = out

    def write(self, text):
        written = self._out.write(text)
        self._out.flush()
        return written

    def isatty(self):
        return hasattr(self._out, 'isatty') and self._out.isatty()


class Command(BaseCommand):
    help = ('Applies migrations with a lock timeout and a failure report that is '
            'safe in a public log (#1317). Used by the deploy workflows.')

    def handle(self, *args, **options):
        out = _FlushingStream(options.get('stdout') or sys.stdout)
        connection = connections[DEFAULT_DB_ALIAS]
        step = 'connecting'

        def label(text):
            out.write(f'migrate_safely: {text}\n')

        connection_created.connect(_set_lock_timeout, dispatch_uid='migrate_safely_lock_timeout')
        try:
            label(f'1/3 connecting with lock_timeout={LOCK_TIMEOUT}')
            # Reconnect so the receiver above runs on the connection we use.
            connection.close()
            connection.ensure_connection()
            with connection.cursor() as cursor:
                cursor.execute('SHOW lock_timeout')
                actual = cursor.fetchone()[0]
            if actual != LOCK_TIMEOUT:
                raise _OwnCheckFailed(
                    f'migrate_safely: lock_timeout is {actual!r}, expected {LOCK_TIMEOUT!r}; '
                    'nothing was migrated')

            step = 'planning'
            executor = MigrationExecutor(connection)
            plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
            label(f'2/3 {len(plan)} migration(s) to apply')
            for migration, backwards in plan:
                label(f'    {"unapply" if backwards else "apply"} {migration.app_label}.{migration.name}')

            step = 'migrating'
            label('3/3 running migrate')
            self._run_migrate(out)
            label('done')
        except _OwnCheckFailed:
            raise
        # Everything else, a CommandError from migrate or a RunPython included,
        # is reported the same safe way: its message could quote data.
        except Exception as exc:
            summary = describe_failure(exc)
            if is_retryable(exc):
                message = (f'migrate_safely: FAILED while {step}: {summary}. Another session '
                           f'held a lock for more than {LOCK_TIMEOUT}; the migration was rolled '
                           'back. Retry the deploy.')
                status = RETRY_EXIT_STATUS
            else:
                message = f'migrate_safely: FAILED while {step}: {summary}'
                status = 1
            _logger.error('%s', message)
            raise CommandError(message, returncode=status) from None
        finally:
            connection_created.disconnect(dispatch_uid='migrate_safely_lock_timeout')
            # Don't leave a connection with the short lock timeout behind for
            # whatever runs next in this process (tests, mostly).
            connection.close()

    def _run_migrate(self, out):
        """Run ``migrate``. A separate method so tests can put a real failing
        statement in its place."""
        call_command('migrate', interactive=False, verbosity=1, stdout=out)
