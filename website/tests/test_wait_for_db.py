"""
Tests for the ``wait_for_db`` management command and its place in startup.

Deploys recreate Postgres and the website together, so the website can start
first. The command must outlast a slow database, give up eventually, and run
before anything in ``docker-entrypoint.sh`` that needs the database.
"""

import io
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.utils import OperationalError, ProgrammingError
from django.test import SimpleTestCase

MODULE = "website.management.commands.wait_for_db"


class WaitForDbTests(SimpleTestCase):
    """No real database or real sleeping: the connection and clock are mocked."""

    def setUp(self):
        self.now = 0.0
        self.connection = self._patch("connection")
        clock = self._patch("time")
        clock.monotonic.side_effect = lambda: self.now
        clock.sleep.side_effect = self._sleep
        self.sleep = clock.sleep

    def _patch(self, name):
        patcher = mock.patch(f"{MODULE}.{name}")
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _sleep(self, seconds):
        self.now += seconds

    def test_returns_at_once_when_the_database_is_up(self):
        out = io.StringIO()
        call_command("wait_for_db", stdout=out)
        self.assertEqual(self.connection.ensure_connection.call_count, 1)
        self.sleep.assert_not_called()
        self.assertIn("Database ready", out.getvalue())

    def test_retries_until_the_database_accepts_connections(self):
        self.connection.ensure_connection.side_effect = [
            OperationalError("refused"), OperationalError("starting up"), None]
        out = io.StringIO()
        call_command("wait_for_db", stdout=out)
        self.assertEqual(self.connection.ensure_connection.call_count, 3)
        self.assertIn("3 attempts", out.getvalue())

    def test_gives_up_after_the_timeout_without_quoting_the_driver(self):
        self.connection.ensure_connection.side_effect = OperationalError(
            "connection to server at secret-host failed")
        with self.assertLogs(MODULE, "ERROR") as logs, \
                self.assertRaises(CommandError) as raised:
            call_command("wait_for_db", timeout=5)
        self.assertEqual(self.now, 5)
        for text in (str(raised.exception), "".join(logs.output)):
            self.assertIn("OperationalError", text)
            self.assertNotIn("secret-host", text)

    def test_other_errors_are_not_retried(self):
        self.connection.ensure_connection.side_effect = ProgrammingError("bug")
        with self.assertRaises(ProgrammingError):
            call_command("wait_for_db")
        self.sleep.assert_not_called()


class EntrypointOrderTests(SimpleTestCase):
    def test_startup_waits_before_any_schema_step(self):
        text = (Path(__file__).resolve().parents[2] / "docker-entrypoint.sh").read_text(
            encoding="utf-8")
        runs = [line.strip() for line in text.splitlines()
                if line.strip().startswith("python manage.py ")]
        wait = [i for i, line in enumerate(runs) if "wait_for_db" in line]
        self.assertEqual(len(wait), 1, runs)
        # A timeout is reported and startup continues, like the other steps.
        self.assertIn("||", runs[wait[0]])
        before = [line.split()[2] for line in runs[:wait[0]]]
        self.assertEqual(before, ["tidy_rotated_logs", "collectstatic"])
