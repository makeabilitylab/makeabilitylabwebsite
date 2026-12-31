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

A nested ``TestSuite.run()`` also runs the module-level fixtures and
``doModuleCleanups()`` for the module its tests appear to come from, so each
Probe is given a synthetic ``__module__``: that keeps the nested run from
draining module cleanups registered by real tests.
"""

import ast
import os
import tempfile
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

    # Not a real module, so the nested run has no module fixtures or cleanups
    # of ours to run (see the module docstring).
    Probe.__module__ = "__e2e_base_probe__"

    result = unittest.TestResult()
    unittest.TestSuite([Probe("test_x")]).run(result)
    return result, ran


def _recording_base(reached):
    """A TestCase base whose setUpClass records that it was reached."""
    class Base(unittest.TestCase):
        @classmethod
        def setUpClass(cls):
            reached.append(True)
            super().setUpClass()
    return Base


def _fake_driver():
    """A mock Playwright driver; ``launch()`` returns ``pw.chromium.launch.return_value``."""
    return mock.MagicMock(name="pw")


class PlaywrightBrowserMixinTests(SimpleTestCase):

    def setUp(self):
        # CI's e2e job sets this; these tests choose their own value.
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("REQUIRE_PLAYWRIGHT", None)

    def test_launch_failure_is_an_error_when_playwright_is_required(self):
        os.environ["REQUIRE_PLAYWRIGHT"] = "1"
        pw = _fake_driver()
        pw.chromium.launch.side_effect = RuntimeError("Executable doesn't exist")
        with mock.patch(_TARGET) as sync_playwright:
            sync_playwright.return_value.start.return_value = pw
            result, ran = _run_probe()

        self.assertEqual(result.skipped, [])
        self.assertEqual(len(result.errors), 1)
        self.assertIn("REQUIRE_PLAYWRIGHT=1 but Chromium unavailable", result.errors[0][1])
        self.assertEqual(ran, [])
        pw.stop.assert_called_once_with()

    def test_missing_playwright_is_an_error_when_required(self):
        os.environ["REQUIRE_PLAYWRIGHT"] = "1"
        with mock.patch(_TARGET, None):
            result, ran = _run_probe()

        self.assertEqual(result.skipped, [])
        self.assertEqual(len(result.errors), 1)
        self.assertIn("REQUIRE_PLAYWRIGHT=1 but Playwright not installed", result.errors[0][1])
        self.assertEqual(ran, [])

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
        reached = []
        with mock.patch(_TARGET) as sync_playwright:
            sync_playwright.return_value.start.return_value = pw
            result, ran = _run_probe(base=_recording_base(reached))

        self.assertTrue(result.wasSuccessful())
        self.assertEqual(reached, [True], "super().setUpClass() was not called")
        self.assertEqual(result.skipped, [])
        self.assertEqual(ran, [True])
        teardown = [name for name, _args, _kwargs in pw.mock_calls
                    if name in ("stop", "chromium.launch().close")]
        self.assertEqual(teardown, ["chromium.launch().close", "stop"])

    def test_playwright_not_installed_skips_before_super_setup(self):
        reached = []
        with mock.patch(_TARGET, None), \
                mock.patch.object(e2e_base, "_PLAYWRIGHT_IMPORT_ERROR",
                                  ModuleNotFoundError("No module named 'playwright'")):
            result, ran = _run_probe(base=_recording_base(reached))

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

    def test_stop_failure_on_skip_path_is_reported_not_swallowed(self):
        pw = _fake_driver()
        pw.chromium.launch.side_effect = RuntimeError("Executable doesn't exist")
        pw.stop.side_effect = RuntimeError("driver stop failed")
        with mock.patch(_TARGET) as sync_playwright:
            sync_playwright.return_value.start.return_value = pw
            result, ran = _run_probe()

        self.assertEqual(len(result.skipped), 1)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("setUpClass", str(result.errors[0][0]))
        self.assertIn("driver stop failed", result.errors[0][1])
        self.assertEqual(ran, [])


def _playwright_imports(source):
    """Return the line numbers where ``source`` imports playwright.

    Parses the code rather than matching text, so a docstring that mentions
    ``import playwright`` is ignored, and ``import os, playwright`` and
    ``importlib.import_module("playwright...")`` are caught. ``source`` may be
    bytes, so a BOM or coding cookie is honored as when Python imports it.
    It does not chase every spelling (keyword arguments, aliases, variables);
    it is a guard against the ordinary imports, not a sandbox.
    """
    def is_playwright(name):
        return name == "playwright" or name.startswith("playwright.")

    lines = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            if any(is_playwright(alias.name) for alias in node.names):
                lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and is_playwright(node.module or ""):
                lines.append(node.lineno)
        elif isinstance(node, ast.Call) and node.args:
            func = node.func
            name = getattr(func, "attr", None) or getattr(func, "id", None)
            arg = node.args[0]
            if (name in ("import_module", "__import__")
                    and isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                    and is_playwright(arg.value)):
                lines.append(node.lineno)
    return sorted(set(lines))


def _find_playwright_imports(tests_dir):
    """Return ``"relative/path.py:line"`` for every playwright import in the
    test modules under ``tests_dir``, subpackages included.

    Scans Django's default discovery pattern, ``test*.py``. Helpers that are
    not test modules (``e2e_base.py``) are deliberately not scanned.
    """
    tests_dir = Path(tests_dir)
    offenders = []
    for path in sorted(tests_dir.rglob("test*.py")):
        for lineno in _playwright_imports(path.read_bytes()):
            offenders.append(f"{path.relative_to(tests_dir).as_posix()}:{lineno}")
    return offenders


class E2EModulesUseSharedBaseTests(SimpleTestCase):
    """Test modules get Playwright only through ``e2e_base``, which owns its lifecycle."""

    def test_no_test_module_imports_playwright(self):
        offenders = _find_playwright_imports(Path(__file__).resolve().parent)
        self.assertEqual(
            offenders, [],
            "Test modules must not import playwright. Subclass "
            "PlaywrightLiveServerTestCase from website/tests/e2e_base.py; if a "
            "test needs a Playwright name (e.g. expect or TimeoutError), "
            "re-export it from e2e_base.py and import it from there.")

    def test_import_detector(self):
        """Pins what the guard above treats as a playwright import."""
        cases = {
            '"""\nimport playwright is mentioned in prose\n"""\n': [],
            "# from playwright.sync_api import expect\n": [],
            "import playwrightish\n": [],
            "from .playwright import x\n": [],
            "import playwright\n": [1],
            "import os, playwright.sync_api\n": [1],
            "from playwright.sync_api import sync_playwright\n": [1],
            "def f():\n    from playwright.sync_api import expect\n": [2],
            "import importlib\nimportlib.import_module('playwright.sync_api')\n": [2],
            "__import__('playwright')\n": [1],
            "def f():\n    import playwright\nimport playwright\n": [2, 3],
            "import playwright; from playwright import sync_api\n": [1],
            b"\xef\xbb\xbfimport playwright\n": [1],
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(_playwright_imports(source), expected)

    def test_scan_covers_subpackages_and_test_star(self):
        """Pins the guard's wiring: it walks subpackages, scans ``test*.py``
        (Django's default pattern), reads bytes, and skips non-test helpers."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sub").mkdir()
            files = {
                "test_clean.py": "import os\n",
                "test_top.py": "import os\nfrom playwright.sync_api import expect\n",
                "tests.py": "import playwright\n",
                "sub/test_nested.py": "import playwright\n",
                "e2e_helper.py": "import playwright\n",
            }
            for name, source in files.items():
                (root / name).write_text(source, encoding="utf-8")
            # A UTF-8 BOM, which Python imports fine; read as text it would
            # not parse.
            (root / "test_bom.py").write_bytes(b"\xef\xbb\xbfimport playwright\n")

            self.assertEqual(_find_playwright_imports(root),
                             ["sub/test_nested.py:1", "test_bom.py:1",
                              "test_top.py:2", "tests.py:1"])
