"""
Tests for ``scripts/preflight_settings.py``: the static-file checks (#1528) and
the code-permission check (#1533).

The deploy runs the preflight in the new image, as the container user, before
the running site is replaced. It must fail when the image has no usable
collected static files or when that user can't read the image's code, and say
why without printing a traceback (the log is public).
"""

import contextlib
import importlib.util
import io
import os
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
                mock.patch.object(self.preflight, "code_problem", return_value=None), \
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


class PreflightCodePermissionTests(SimpleTestCase):
    """``code_problem()`` on a small fake ``/code``.

    Tests may run as root, for whom real permission bits never deny a read, so
    ``os.access`` is replaced by a fake that denies the paths a test lists.
    """

    def setUp(self):
        self.preflight = load_preflight()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for rel in ("website/views/x.py", "website/static/a.css", "manage.py",
                    "docker-entrypoint.sh", "media/private/secret.pdf", "config.ini"):
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x")
        self.denied = {}  # relative path -> denied mode bits

    def fake_access(self, path, mode):
        rel = os.path.relpath(path, self.root).replace(os.sep, "/")
        return os.path.exists(path) and not (mode & self.denied.get(rel, 0))

    def problem(self, root=None):
        with mock.patch.object(self.preflight.os, "access", side_effect=self.fake_access), \
                mock.patch.object(self.preflight.os, "getuid", return_value=48):
            return self.preflight.code_problem(str(self.root) if root is None else root)

    def test_root_is_refused(self):
        """Root passes every R_OK test, so a check run as root proves nothing."""
        with mock.patch.object(self.preflight.os, "getuid", return_value=0):
            self.assertIn("root", self.preflight.code_problem(str(self.root)))

    def test_a_path_object_still_skips_media_and_config(self):
        self.denied.update({"media": os.R_OK | os.X_OK, "config.ini": os.R_OK})
        self.assertIsNone(self.problem(root=self.root))

    def test_readable_tree_passes(self):
        self.assertIsNone(self.problem())

    def test_unreadable_file_fails(self):
        self.denied["website/views/x.py"] = os.R_OK
        self.assertIn("1 path(s)", self.problem())
        self.assertIn(os.path.join("website", "views", "x.py"), self.problem())

    def test_directory_must_be_enterable(self):
        self.denied["website"] = os.X_OK
        self.assertIn("website", self.problem())

    def test_entrypoint_must_be_executable(self):
        self.denied["docker-entrypoint.sh"] = os.X_OK
        self.assertIn("docker-entrypoint.sh", self.problem())

    def test_missing_entrypoint_fails(self):
        (self.root / "docker-entrypoint.sh").unlink()
        self.assertIn("docker-entrypoint.sh", self.problem())

    def test_media_and_config_are_skipped(self):
        self.denied.update({"media": os.R_OK | os.X_OK, "media/private/secret.pdf": os.R_OK,
                            "config.ini": os.R_OK})
        self.assertIsNone(self.problem())

    def test_walk_errors_count_as_problems(self):
        """os.walk skips a directory it can't list unless onerror says otherwise."""
        real_walk = os.walk

        def walk(top, onerror=None, **kwargs):
            yield from real_walk(top, onerror=onerror, **kwargs)
            onerror(PermissionError(13, "denied", str(self.root / "website" / "hidden")))

        with mock.patch.object(self.preflight.os, "walk", side_effect=walk):
            self.assertIn(os.path.join("website", "hidden"), self.problem())

    def test_lists_a_count_and_at_most_three_paths(self):
        for i in range(5):
            (self.root / f"f{i}.py").write_text("x")
            self.denied[f"f{i}.py"] = os.R_OK
        problem = self.problem()
        self.assertIn("5 path(s)", problem)
        self.assertEqual(problem.count(".py"), 3)
        self.assertTrue(problem.endswith(", ..."))

    def test_main_fails_on_a_code_problem(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"DJANGO_ENV": "PROD"}), \
                mock.patch.object(self.preflight, "code_problem", return_value="2 path(s) not usable"), \
                contextlib.redirect_stdout(out):
            status = self.preflight.main()
        self.assertEqual(status, 1)
        self.assertIn("PREFLIGHT FAILED: code permissions: 2 path(s) not usable", out.getvalue())

    def test_main_reports_check_errors_by_type_only(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"DJANGO_ENV": "TEST"}), \
                mock.patch.object(self.preflight, "code_problem", side_effect=OSError("secret path")), \
                contextlib.redirect_stdout(out):
            status = self.preflight.main()
        self.assertEqual(status, 1)
        self.assertIn("OSError", out.getvalue())
        self.assertNotIn("secret path", out.getvalue())

    def test_code_is_not_checked_off_server(self):
        with mock.patch.dict(os.environ, {"DJANGO_ENV": "DEBUG"}), \
                mock.patch.object(self.preflight, "code_problem") as check, \
                contextlib.redirect_stdout(io.StringIO()):
            self.preflight.main()
        check.assert_not_called()
