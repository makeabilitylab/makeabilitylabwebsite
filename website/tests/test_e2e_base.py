"""
Unit tests for the shared Playwright lifecycle in ``e2e_base.py`` (#1489).

These need neither Playwright nor a database, so they run in CI's ``test`` job.
``sync_playwright`` is replaced by a mock, and each test builds a throwaway
``Probe(PlaywrightBrowserMixin, unittest.TestCase)`` class and runs it through
a real ``unittest.TestSuite``, so unittest's own class setup, skip and cleanup
handling is what gets exercised.

The regression these pin: when Chromium failed to launch, the old code raised
``SkipTest`` without stopping the Playwright driver, and the still-running
driver made every later e2e class skip with a misleading asyncio error.

Note: a nested ``TestSuite.run()`` also runs unittest's module-level fixtures
and ``doModuleCleanups()``. Nothing in ``website/`` registers any today; if
something ever does, these tests would run it early.
"""

import re
import unittest
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from website.tests import e2e_base
from website.tests.e2e_base import PlaywrightBrowserMixin

_TARGET = "website.tests.e2e_base.sync_playwright"


def _run_probe(base=unittest.TestCase):
    """Run a one-test Probe class built on the mixin; return (result, ran)."""
    ran = []

    class Probe(PlaywrightBrowserMixin, base):
        def test_x(self):
            ran.append(True)

    result = unittest.TestResult()
    unittest.TestSuite([Probe("test_x")]).run(result)
    return result, ran


def _fake_driver():
    """A mock Playwright driver; ``launch()`` returns ``pw.chromium.launch.return_value``."""
    return mock.MagicMock(name="pw")


class PlaywrightBrowserMixinTests(SimpleTestCase):

    def test_launch_failure_skips_and_stops_driver(self):
        pw = _fake_driver()
        pw.chromium.launch.side_effect = RuntimeError("Executable doesn't exist")
        with mock.patch(_TARGET) as sync_playwright:
            sync_playwright.return_value.start.return_value = pw
            result, ran = _run_probe()

        self.assertEqual(len(result.skipped), 1)
        self.assertIn("Chromium unavailable", result.skipped[0][1])
        self.assertEqual(result.errors, [])
        self.assertEqual(ran, [])
        pw.stop.assert_called_once_with()

    def test_close_failure_still_stops_driver(self):
        pw = _fake_driver()
        pw.chromium.launch.return_value.close.side_effect = RuntimeError("boom")
        with mock.patch(_TARGET) as sync_playwright:
            sync_playwright.return_value.start.return_value = pw
            result, ran = _run_probe()

        self.assertEqual(ran, [True])
        pw.stop.assert_called_once_with()
        self.assertEqual(len(result.errors), 1)
        self.assertIn("boom", result.errors[0][1])

    def test_happy_path_closes_browser_before_stopping_driver(self):
        pw = _fake_driver()
        with mock.patch(_TARGET) as sync_playwright:
            sync_playwright.return_value.start.return_value = pw
            result, ran = _run_probe()

        self.assertTrue(result.wasSuccessful())
        self.assertEqual(result.skipped, [])
        self.assertEqual(ran, [True])
        teardown = [name for name, _args, _kwargs in pw.mock_calls
                    if name in ("stop", "chromium.launch().close")]
        self.assertEqual(teardown, ["chromium.launch().close", "stop"])

    def test_playwright_not_installed_skips_before_super_setup(self):
        reached = []

        class Base(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                reached.append(True)
                super().setUpClass()

        with mock.patch(_TARGET, None), \
                mock.patch.object(e2e_base, "_PLAYWRIGHT_IMPORT_ERROR",
                                  ModuleNotFoundError("No module named 'playwright'")):
            result, ran = _run_probe(base=Base)

        self.assertEqual(len(result.skipped), 1)
        self.assertIn("Playwright not installed", result.skipped[0][1])
        self.assertEqual(result.errors, [])
        self.assertEqual(ran, [])
        self.assertEqual(reached, [], "super().setUpClass() ran with no Playwright")

    def test_driver_start_failure_skips(self):
        with mock.patch(_TARGET) as sync_playwright:
            sync_playwright.return_value.start.side_effect = RuntimeError("no driver")
            result, ran = _run_probe()

        self.assertEqual(len(result.skipped), 1)
        self.assertIn("no driver", result.skipped[0][1])
        self.assertEqual(result.errors, [])
        self.assertEqual(ran, [])


class E2EModulesUseSharedBaseTests(SimpleTestCase):
    """Test modules get Playwright only through ``e2e_base``, which owns its lifecycle."""

    def test_no_test_module_imports_playwright(self):
        tests_dir = Path(__file__).resolve().parent
        pattern = re.compile(r"^\s*(from|import)\s+playwright\b", re.MULTILINE)
        offenders = sorted(p.name for p in tests_dir.glob("test_*.py")
                           if pattern.search(p.read_text(encoding="utf-8")))
        self.assertEqual(offenders, [],
                         "Subclass PlaywrightLiveServerTestCase from "
                         "website/tests/e2e_base.py instead of importing playwright")
