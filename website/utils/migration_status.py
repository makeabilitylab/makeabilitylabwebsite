"""
Are all migrations applied to this server's database? (#1317)

``/version.json`` reports the answer as ``migrations_applied``. Since #1317 the
servers migrate only as a step of the deploy workflow (``migrate_safely``),
never on container start, so this is the remote check that the step ran and
the code that is serving matches the schema.

The answer is computed in-process with Django's ``MigrationExecutor`` (no
subprocess, no ``migrate --check``) and cached per worker for
:data:`CACHE_SECONDS`, because building the migration graph reads every
migration file and the endpoint is public.

Returns ``True`` (nothing to apply), ``False`` (something is unapplied, or the
migration files themselves are broken) or ``None`` (the database could not be
asked). Only the boolean leaves this module; details go to the log as the
exception class.

Example::

    >>> from website.utils.migration_status import migrations_applied
    >>> migrations_applied()
    True
"""

import logging
import threading
import time

from django.db import DEFAULT_DB_ALIAS, Error, connections
from django.db.migrations.executor import MigrationExecutor

_logger = logging.getLogger(__name__)

CACHE_SECONDS = 60

_lock = threading.Lock()
_cache = {'at': None, 'value': None}


def _compute():
    try:
        executor = MigrationExecutor(connections[DEFAULT_DB_ALIAS])
        return not executor.migration_plan(executor.loader.graph.leaf_nodes())
    except Error as exc:  # DatabaseError and InterfaceError (a dropped connection)
        _logger.warning('migrations_applied: database not reachable (%s)', type(exc).__name__)
        return None
    except Exception as exc:  # broken migration files: not "applied"
        _logger.error('migrations_applied: could not read the migrations (%s)', type(exc).__name__)
        return False


def migrations_applied(now=None):
    """Return ``True``/``False``/``None`` as described in the module docstring,
    recomputed at most every :data:`CACHE_SECONDS` per process."""
    now = time.monotonic() if now is None else now
    with _lock:
        if _cache['at'] is not None and now - _cache['at'] < CACHE_SECONDS:
            return _cache['value']
        value = _compute()
        _cache.update(at=now, value=value)
        return value


def clear_cache():
    """Forget the cached answer (for tests)."""
    with _lock:
        _cache.update(at=None, value=None)
