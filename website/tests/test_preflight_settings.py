"""
Tests for the static-file checks in ``scripts/preflight_settings.py`` (#1528).

The deploy runs the preflight in the new image with the checkout mounted at
``/code``, before the running site is replaced. It must fail when the image has
no usable collected static files, and say why without printing a traceback (the
log is public).
"""

import contextlib
import importlib.util
import io
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from makeabilitylab import settings as base_settings

REPO_ROOT = Path(__file__).resolve().parents[2]


def load_preflight():
    """Import the script by path: ``scripts/`` is not a package."""
    spec = importlib.util.spec_from_file_location(
        "preflight_settings", REPO_ROOT / "scripts" / "preflight_settings.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PreflightStaticTests(SimpleTestCase):

    def setUp(self):
        self.preflight = load_preflight()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "staticfiles"
        self.root.mkdir()
        self.write_manifest('{"paths": {}, "version": "1.1", "hash": "abc123"}')

    def write_manifest(self, text):
        (self.root / "staticfiles.json").write_text(text)

    def run_main(self, django_env="TEST", whitenoise=True):
        """Run the script's main(); return ``(exit status, everything printed)``."""
        out = io.StringIO()
        with mock.patch.object(base_settings, "DJANGO_ENV", django_env), \
                mock.patch.object(base_settings, "STATIC_ROOT", str(self.root)), \
                mock.patch.object(base_settings, "WHITENOISE_INSTALLED", whitenoise), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            status = self.preflight.main()
        self.assertNotIn("Traceback", out.getvalue())
        return status, out.getvalue()

    def assertFails(self, expected, **kwargs):
        status, printed = self.run_main(**kwargs)
        self.assertEqual(status, 1, printed)
        self.assertIn("PREFLIGHT FAILED", printed)
        self.assertIn(expected, printed)
        return printed

    def test_passes_and_prints_the_manifest_hash(self):
        for env in ("TEST", "PROD"):
            with self.subTest(env=env):
                status, printed = self.run_main(django_env=env)
                self.assertEqual(status, 0, printed)
                self.assertIn("PREFLIGHT OK", printed)
                self.assertIn("abc123", printed)

    def test_fails_without_a_usable_manifest(self):
        for text in ("{not json", "[]", "{}"):
            with self.subTest(text=text):
                self.write_manifest(text)
                self.assertFails("staticfiles.json")
        (self.root / "staticfiles.json").unlink()
        for env in ("TEST", "PROD"):
            with self.subTest(env=env):
                self.assertFails("staticfiles.json", django_env=env)

    def test_fails_when_whitenoise_is_missing(self):
        self.assertFails("whitenoise", whitenoise=False)

    def test_static_files_are_not_checked_off_server(self):
        shutil.rmtree(self.root)
        status, printed = self.run_main(django_env="DEBUG")
        self.assertEqual(status, 0, printed)

    def test_unexpected_errors_are_reported_by_type_only(self):
        with mock.patch.object(self.preflight, "static_problem",
                               side_effect=RuntimeError("hidden detail")):
            printed = self.assertFails("RuntimeError")
        self.assertNotIn("hidden detail", printed)
