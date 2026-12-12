"""
Wait until the database accepts connections.

Why this exists: docker-entrypoint.sh runs ``migrate`` early and carries on when
a step fails. The deploy workflows recreate every container at once
(``docker compose up -d --force-recreate``), so the website can start while
Postgres is still starting up. Without a wait, the schema steps could fail on a
refused connection and be skipped while the deploy still reports success.

Exits non-zero if the database is still unreachable after about ``--timeout``
seconds. The clock is checked between attempts, so the last one can run over.
The entrypoint reports that and continues, as it does for other steps: a running
site can still answer ``/version.json``, which needs no database.

Only the exception class is reported, because driver messages can include
connection details.

Usage::

    python manage.py wait_for_db                # up to about 60 seconds
    python manage.py wait_for_db --timeout 120
"""

import logging
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.utils import OperationalError

_logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 60
RETRY_SECONDS = 1


class Command(BaseCommand):
    help = "Waits until the database accepts connections, up to about --timeout seconds."

    # System checks may query the database, which is what is being waited for.
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument(
            '--timeout',
            type=float,
            default=DEFAULT_TIMEOUT_SECONDS,
            help='Seconds to keep trying before giving up (default: %(default)s).',
        )

    def handle(self, *args, **options):
        start = time.monotonic()
        attempts = 0
        while True:
            attempts += 1
            try:
                connection.ensure_connection()
            except OperationalError as exc:
                elapsed = time.monotonic() - start
                if elapsed >= options['timeout']:
                    message = (
                        f"Database not reachable after {elapsed:.0f}s and "
                        f"{attempts} attempts ({type(exc).__name__})"
                    )
                    _logger.error("wait_for_db: %s", message)
                    raise CommandError(message) from None
                # If Postgres dropped the connection during Django's setup
                # queries, Django keeps the dead connection and the next
                # ensure_connection() would return without connecting.
                connection.close()
                time.sleep(RETRY_SECONDS)
            else:
                elapsed = time.monotonic() - start
                message = f"Database ready after {elapsed:.0f}s ({attempts} attempts)"
                _logger.info("wait_for_db: %s", message)
                self.stdout.write(message)
                return
