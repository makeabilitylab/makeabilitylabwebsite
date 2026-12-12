"""
Tests for the static-file checks in ``scripts/preflight_settings.py`` (#1528).

The deploy runs the preflight in the new image with the checkout mounted at
``/code``, before the running site is replaced. It must fail when the image's
collected static files are missing or don't match that checkout, and say why
without printing a traceback (the log is public).
"""

import contextlib
import importlib.util
import io
import os
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from django.apps import apps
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
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = tmp / "checkout" / "app" / "static"
        self.root = tmp / "staticfiles"
        (self.source / "app").mkdir(parents=True)
        (self.source / "app" / "a.css").write_text("a { color: red; }")
        (self.source / "app" / "b.js").write_text("let b;")
        # collectstatic skips dotfiles and dot-folders, so the check must too.
        (self.source / "app" / ".DS_Store").write_text("x")
        (self.source / "app" / ".cache").mkdir()
        (self.source / "app" / ".cache" / "c.js").write_text("x")
        shutil.copytree(self.source, self.root, ignore=shutil.ignore_patterns(".*"))
        self.write_manifest('{"paths": {}, "version": "1.1", "hash": "abc123"}')

    def write_manifest(self, text):
        (self.root / "staticfiles.json").write_text(text)

    def run_main(self, django_env="TEST", whitenoise=True):
        """Run the script's main(); return ``(exit status, everything printed)``."""
        out = io.StringIO()
        with mock.patch.object(base_settings, "DJANGO_ENV", django_env), \
                mock.patch.object(base_settings, "STATIC_ROOT", str(self.root)), \
                mock.patch.object(base_settings, "WHITENOISE_INSTALLED", whitenoise), \
                mock.patch.object(self.preflight, "STATIC_SOURCE_DIRS", [str(self.source)]), \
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

    def test_passes_and_prints_the_manifest_hash_when_everything_matches(self):
        for env in ("TEST", "PROD"):
            with self.subTest(env=env):
                status, printed = self.run_main(django_env=env)
                self.assertEqual(status, 0, printed)
                self.assertIn("PREFLIGHT OK", printed)
                self.assertIn("abc123", printed)

    def test_fails_when_a_file_differs_from_its_collected_copy(self):
        """A stale image: what went unnoticed until #1528."""
        edited = self.source / "app" / "a.css"
        edited.write_text("a { color: tan; }")
        # Same size and modification time, so only comparing the contents tells.
        collected = (self.root / "app" / "a.css").stat()
        os.utime(edited, ns=(collected.st_atime_ns, collected.st_mtime_ns))
        self.assertEqual(edited.stat().st_size, collected.st_size)
        for env in ("TEST", "PROD"):
            with self.subTest(env=env):
                printed = self.assertFails("app/a.css", django_env=env)
                self.assertNotIn("app/b.js", printed)

    def test_fails_when_a_file_was_not_collected(self):
        (self.source / "app" / "new.js").write_text("let n;")
        self.assertFails("app/new.js")

    def test_lists_at_most_ten_files(self):
        for n in range(12):
            (self.source / "app" / f"new{n:02}.js").write_text("x")
        printed = self.assertFails("12 static file(s)")
        self.assertEqual(printed.count("app/new"), 10)

    def test_fails_without_a_usable_manifest(self):
        for text in ("{not json", "[]", "{}"):
            with self.subTest(text=text):
                self.write_manifest(text)
                self.assertFails("staticfiles.json")
        (self.root / "staticfiles.json").unlink()
        self.assertFails("staticfiles.json")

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


class PreflightSourceDirsTests(SimpleTestCase):

    def test_every_in_repo_static_folder_is_compared(self):
        in_repo = {str(Path(config.path, "static")) for config in apps.get_app_configs()
                   if Path(config.path).is_relative_to(REPO_ROOT)
                   and Path(config.path, "static").is_dir()}
        self.assertEqual(set(load_preflight().STATIC_SOURCE_DIRS), in_repo)
