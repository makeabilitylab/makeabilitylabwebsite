"""Delete numbered copies of the application log (``debug.log.1`` ...).

The file log is a single ``debug.log`` with no rotated copies (``backupCount=0``
in ``_file_log_handler`` in settings.py). Earlier configurations kept six,
``debug.log.1`` to ``debug.log.6``, beside it in ``LOG_DIR``, which is inside
the web-served media tree. Nothing writes to those names any more, so without
this command they would stay there indefinitely.

Runs on every container start (``docker-entrypoint.sh``, before the server
starts). **It deletes files**: anyone who wants the old copies should take them
off the shared filesystem over SSH before deploying the change that added it.

Only names of the form ``<log file name>.<digits>`` in the log file's own
directory are touched; the live log and every other media file are left alone.
Idempotent and silent when there is nothing to do, and it never fails startup:
a missing directory is fine, and a file that cannot be removed is reported and
skipped. The outcome is also logged (INFO with the count removed, WARNING with
the count left behind), because the container's own output is not readable on
the servers and ``debug.log`` is, over SSH.

Usage::

    python manage.py tidy_rotated_logs
"""

import logging
import os
import re

from django.conf import settings
from django.core.management.base import BaseCommand

_logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Delete numbered copies of the application log (debug.log.1, ...) next to LOG_FILE."

    def handle(self, *args, **options):
        log_dir, log_name = os.path.split(settings.LOG_FILE)
        pattern = re.compile(re.escape(log_name) + r"\.[0-9]+")  # ASCII digits only

        try:
            names = os.listdir(log_dir)
        except OSError:
            # No log directory (or not listable): nothing to tidy.
            return

        removed = 0
        failed = 0
        for name in names:
            if not pattern.fullmatch(name):
                continue
            path = os.path.join(log_dir, name)
            if not os.path.isfile(path) or os.path.islink(path):
                continue
            try:
                os.remove(path)
                removed += 1
            except OSError:
                failed += 1

        # Counts only: neither the startup output nor the log names a file
        # under the media tree.
        if removed:
            message = f"Removed {removed} rotated log file(s)."
            self.stdout.write(message)
            _logger.info(message)
        if failed:
            message = f"Could not remove {failed} rotated log file(s); check permissions."
            self.stderr.write(message)
            _logger.warning(message)
