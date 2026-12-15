"""
Tests for the ``tidy_rotated_logs`` management command.

The file log is a single ``debug.log`` with no rotated copies
(``backupCount=0``; see ``SingleLogFileTests`` in ``test_logging_config.py``).
Earlier configurations kept six numbered copies, ``debug.log.1`` to
``debug.log.6``, beside it in ``LOG_DIR``, which is inside the web-served media
tree. Nothing rotates into those names any more, so without this command they
would stay there for good. It runs on every container start
(``docker-entrypoint.sh``) and deletes them.

What matters: it deletes exactly the numbered copies and never the live log or
any other media file, it is quiet and harmless when there is nothing to do, and
it never fails container startup.
"""

import io
import os
import re
import shutil
import tempfile
from unittest import mock

from django.conf import settings
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings


LOGGER = "website.management.commands.tidy_rotated_logs"


class TidyRotatedLogsTests(SimpleTestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _touch(self, name):
        path = os.path.join(self.tmp, name)
        with open(path, "w") as f:
            f.write("x")
        return path

    def _run(self, log_dir, err=None):
        out = io.StringIO()
        with override_settings(LOG_DIR=log_dir,
                               LOG_FILE=os.path.join(log_dir, "debug.log")):
            call_command("tidy_rotated_logs", stdout=out, stderr=err or io.StringIO())
        return out.getvalue()

    def test_handles_only_numbered_rotations(self):
        removed = ["debug.log.1", "debug.log.6", "debug.log.12"]
        kept = [
            "debug.log",          # the live log
            "debug.log.txt",
            "debug.log.1.gz",
            "debug.1.log",
            "xdebug.log.1",       # a longer name that ends like a numbered copy
            "debug.log.",         # no digits after the dot
            "debug.log.\u0663",   # a non-ASCII digit (ARABIC-INDIC THREE)
            "other.log.1",
            "photo.jpg",
        ]
        for name in removed + kept:
            self._touch(name)
        os.mkdir(os.path.join(self.tmp, "publications"))

        with self.assertLogs(LOGGER, "INFO") as logs:
            output = self._run(self.tmp)

        self.assertEqual(
            sorted(os.listdir(self.tmp)), sorted(kept + ["publications"])
        )
        # A count only: neither the startup output nor debug.log names a file
        # under the media tree.
        self.assertIn("Removed 3 ", output)
        self.assertEqual([r.getMessage() for r in logs.records], [output.strip()])
        self.assertNotIn("debug.log.", output)

    def test_is_a_no_op_when_there_is_nothing_to_tidy(self):
        self._touch("debug.log")
        with self.assertNoLogs(LOGGER):
            self.assertEqual(self._run(self.tmp), "")
        self.assertEqual(os.listdir(self.tmp), ["debug.log"])

    def test_missing_log_dir_is_not_an_error(self):
        missing = os.path.join(self.tmp, "no", "such", "dir")
        self.assertEqual(self._run(missing), "")
        self.assertFalse(os.path.exists(missing))

    def test_dots_in_the_log_name_are_literal(self):
        """``debug.log`` is matched literally: ``.`` is not a wildcard."""
        self._touch("debug.log.2")
        self._touch("debugXlog.2")
        self._run(self.tmp)
        self.assertEqual(os.listdir(self.tmp), ["debugXlog.2"])

    def test_directories_and_symlinks_are_left_alone(self):
        """Only regular files are deleted, never a directory or a link (or its target).

        Both are skipped before any removal is tried, so neither shows up as a
        failure in the output or the log.
        """
        os.mkdir(os.path.join(self.tmp, "debug.log.4"))
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        target = os.path.join(outside, "elsewhere.txt")
        with open(target, "w") as f:
            f.write("x")
        os.symlink(target, os.path.join(self.tmp, "debug.log.5"))

        err = io.StringIO()
        with self.assertNoLogs(LOGGER):
            self.assertEqual(self._run(self.tmp, err=err), "")
        # Skipped, not attempted: neither is reported as a failed removal.
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(sorted(os.listdir(self.tmp)), ["debug.log.4", "debug.log.5"])
        self.assertTrue(os.path.isdir(os.path.join(self.tmp, "debug.log.4")))
        self.assertTrue(os.path.islink(os.path.join(self.tmp, "debug.log.5")))
        self.assertTrue(os.path.exists(target))

    def test_a_file_that_cannot_be_removed_is_reported_and_skipped(self):
        """Startup must not fail, the rest are still removed, and the failure is
        logged (the container's stderr is not readable on the servers)."""
        for name in ("debug.log.1", "debug.log.2", "debug.log.3"):
            self._touch(name)
        stuck = os.path.join(self.tmp, "debug.log.2")
        real_remove = os.remove

        def remove(path, *args, **kwargs):
            if path == stuck:
                raise PermissionError(13, "Permission denied", path)
            return real_remove(path, *args, **kwargs)

        err = io.StringIO()
        with mock.patch("website.management.commands.tidy_rotated_logs.os.remove",
                        side_effect=remove), \
                self.assertLogs(LOGGER, "INFO") as logs:
            output = self._run(self.tmp, err=err)

        self.assertEqual(os.listdir(self.tmp), ["debug.log.2"])
        self.assertIn("Removed 2 ", output)
        self.assertIn("Could not remove 1 ", err.getvalue())
        warnings = [r for r in logs.records if r.levelname == "WARNING"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("Could not remove 1 ", warnings[0].getMessage())
        self.assertNotIn("debug.log.", err.getvalue() + warnings[0].getMessage())

    def test_runs_at_container_start(self):
        """Wired into the entrypoint as a command line, before the server starts.

        Matched as a whole line so the ``echo`` banner that mentions the
        command cannot satisfy it on its own.
        """
        with open(os.path.join(settings.BASE_DIR, "docker-entrypoint.sh")) as f:
            entrypoint = f.read()
        command = re.search(r"^python manage\.py tidy_rotated_logs$", entrypoint, re.M)
        self.assertIsNotNone(command, "docker-entrypoint.sh does not run tidy_rotated_logs")
        self.assertLess(command.start(), entrypoint.index("exec gunicorn"))
