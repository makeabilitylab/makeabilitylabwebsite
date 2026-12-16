"""Tests for the machine-readable version / build-info endpoint (#1366).

``/version/`` (and ``/version.json``) returns JSON describing the running build
so we can confirm what code a server is actually deploying without scraping the
HTML comment in ``base.html``. These pin:
  - routing of both URLs to the same view,
  - the JSON shape and that version/description/environment come from settings,
  - ``Cache-Control: no-store`` (so a proxy can't serve a stale version),
  - that git_sha/built_at are read from the entrypoint-written build-info file,
    and fall back to ``"unknown"`` when the file is absent (e.g. local dev),
  - that log_to_file/log_file report logging health (#1283) -- with no console
    access on -test or prod, this endpoint is how we confirm a deployed server
    is actually writing logs rather than silently discarding them.
"""

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone

from unittest import mock

from django.test import SimpleTestCase, override_settings
from django.urls import resolve, reverse

import importlib

# Import the submodule (not the re-exported `version` function, which shadows the
# `website.views.version` name in the package namespace) so we can read/patch its
# module-level BUILD_INFO_PATH.
version_module = importlib.import_module("website.views.version")


class VersionRoutingTests(SimpleTestCase):
    def test_version_url_resolves(self):
        match = resolve("/version/")
        self.assertEqual(match.url_name, "version")
        self.assertIs(match.func, version_module.version)

    def test_version_json_url_resolves_to_same_view(self):
        match = resolve("/version.json")
        self.assertIs(match.func, version_module.version)

    def test_reverse(self):
        self.assertEqual(reverse("website:version"), "/version/")


@override_settings(
    ML_WEBSITE_VERSION="9.9.9",
    ML_WEBSITE_VERSION_DESCRIPTION="Test description.",
    DJANGO_ENV="TEST",
)
class VersionResponseTests(SimpleTestCase):
    # SimpleTestCase forbids queries; migrations_applied is tested with a
    # database in test_migration_status.py.
    def setUp(self):
        patcher = mock.patch.object(version_module, "migrations_applied", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_payload_from_settings_and_no_store_header(self):
        response = self.client.get("/version/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertEqual(response["Cache-Control"], "no-store")
        data = json.loads(response.content)
        self.assertEqual(data["version"], "9.9.9")
        self.assertEqual(data["description"], "Test description.")
        self.assertEqual(data["environment"], "TEST")
        # Always present, even without a build-info file.
        self.assertIn("git_sha", data)
        self.assertIn("built_at", data)
        # The live WSGI server's self-reported SERVER_SOFTWARE (#1034); always
        # present so we can confirm gunicorn vs. the dev runserver in deploys.
        self.assertIn("server", data)
        # Logging health (#1283) -- always present so a deploy check can assert on it.
        self.assertIn("log_to_file", data)
        self.assertIn("log_file", data)
        # Which rotation handler is live (#1439) -- the only remote way to see
        # that the multiprocess-safe handler degraded.
        self.assertIn("log_rotation", data)
        # Backup health (#1443) -- the dumps live in a Docker volume on a host
        # with no shell, so these fields are the only way to check backups
        # without logging into /admin.
        self.assertIn("backup_ok", data)
        self.assertIn("last_backup_at", data)
        self.assertIn("backup_age_hours", data)
        self.assertIn("backup_count", data)

    def test_reports_backup_health_from_status_file(self):
        """A healthy status file surfaces as ``backup_ok: true`` plus its age."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "status.json")
            now = datetime.now(timezone.utc)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({
                    "last_attempt_ok": True,
                    "error": None,
                    "last_backup_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "last_backup_file": "makeability-2026-08-07.sql.gz",
                    "last_backup_bytes": 12684,
                    "backup_count": 14,
                    "retention_days": 14,
                }, handle)
            with override_settings(BACKUP_STATUS_FILE=path):
                data = json.loads(self.client.get("/version/").content)

        self.assertTrue(data["backup_ok"])
        self.assertEqual(data["backup_count"], 14)
        self.assertIsNotNone(data["last_backup_at"])
        self.assertLess(data["backup_age_hours"], 1)

    def test_reports_unhealthy_backup_without_leaking_internals(self):
        """A stale backup reports ``backup_ok: false``.

        The endpoint is public, so it deliberately carries no error text and no
        filesystem paths -- just enough for an external check to go red.
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "status.json")
            stale = datetime.now(timezone.utc) - timedelta(hours=100)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({
                    "last_attempt_ok": False,
                    "error": "pg_dump failed (exit 1): connection refused",
                    "last_backup_at": stale.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "backup_count": 3,
                }, handle)
            with override_settings(BACKUP_STATUS_FILE=path):
                data = json.loads(self.client.get("/version/").content)

        self.assertFalse(data["backup_ok"])
        self.assertNotIn("backup_problem", data)
        self.assertNotIn("connection refused", json.dumps(data))
        self.assertNotIn(path, json.dumps(data))

    def test_server_reflects_wsgi_server_software(self):
        # The view reports request.META["SERVER_SOFTWARE"] verbatim; on the real
        # servers that's "gunicorn/<ver>" after #1034. Simulate it here.
        data = json.loads(
            self.client.get("/version/", SERVER_SOFTWARE="gunicorn/23.0.0").content
        )
        self.assertEqual(data["server"], "gunicorn/23.0.0")

    @override_settings(LOG_TO_FILE=True, LOG_FILE="/code/media/debug.log")
    def test_reports_healthy_logging(self):
        data = json.loads(self.client.get("/version/").content)
        self.assertTrue(data["log_to_file"])
        self.assertEqual(data["log_file"], "/code/media/debug.log")

    @override_settings(LOG_TO_FILE=False, LOG_FILE="/nope/debug.log")
    def test_reports_degraded_logging(self):
        """``log_to_file: false`` is the remote signal that a server is logging
        nowhere (#1283); ``log_file`` names the directory that failed."""
        data = json.loads(self.client.get("/version/").content)
        self.assertFalse(data["log_to_file"])
        self.assertEqual(data["log_file"], "/nope/debug.log")

    @override_settings(LOG_ROTATION="RotatingFileHandler")
    def test_reports_degraded_rotation(self):
        """Anything but ``ConcurrentRotatingFileHandler`` means Gunicorn's three
        workers can race on rollover again (#1439) -- invisible otherwise, since
        there's no console on -test or prod."""
        data = json.loads(self.client.get("/version/").content)
        self.assertEqual(data["log_rotation"], "RotatingFileHandler")

    def test_reports_ffmpeg_availability(self):
        """``ffmpeg`` says whether this server can convert banner videos (#1468).
        False means the image lacks ffmpeg (or, in local dev, the checkout is
        ahead of the image), so banner uploads over 10 MB are refused."""
        from unittest import mock
        from website.utils import video_utils
        for available in (True, False):
            with mock.patch.object(video_utils, "ffmpeg_available", return_value=available):
                data = json.loads(self.client.get("/version/").content)
            self.assertIs(data["ffmpeg"], available)

    def _env_without_build_vars(self):
        """Patch the environment so ML_GIT_SHA / ML_BUILT_AT are unset: the
        entrypoint exports them, so a test run inside a container started by
        it would otherwise never reach the file fallback."""
        from unittest import mock
        env = {k: v for k, v in os.environ.items() if k not in ("ML_GIT_SHA", "ML_BUILT_AT")}
        return mock.patch.dict(os.environ, env, clear=True)

    def test_reports_how_static_files_are_served(self):
        """``static_serving`` says whether the app or the old Apache folder serves
        CSS and JS, and ``static_manifest_hash`` identifies the files this process
        loaded, so a deploy can be matched to its preflight log (#1528)."""
        from makeabilitylab import settings as base_settings
        with tempfile.TemporaryDirectory() as root:
            with open(os.path.join(root, "staticfiles.json"), "w") as f:
                json.dump({"paths": {}, "version": "1.1", "hash": "abc123"}, f)
            with override_settings(STORAGES=base_settings.STORAGES, STATIC_ROOT=root,
                                   STATIC_SERVING="app"):
                data = json.loads(self.client.get("/version/").content)
        self.assertEqual(data["static_serving"], "app")
        self.assertEqual(data["static_manifest_hash"], "abc123")

    @override_settings(STATIC_SERVING="legacy: whitenoise is not installed in this image")
    def test_static_manifest_hash_is_null_without_a_manifest(self):
        data = json.loads(self.client.get("/version/").content)
        self.assertTrue(data["static_serving"].startswith("legacy"))
        self.assertIsNone(data["static_manifest_hash"])

    def test_build_info_missing_falls_back_to_unknown(self):
        with self._env_without_build_vars():
            # Point at a path that doesn't exist.
            original = version_module.BUILD_INFO_PATH
            version_module.BUILD_INFO_PATH = "/nonexistent/build-info.json"
            try:
                data = json.loads(self.client.get("/version/").content)
            finally:
                version_module.BUILD_INFO_PATH = original
        self.assertEqual(data["git_sha"], "unknown")
        self.assertEqual(data["built_at"], "unknown")

    def test_build_info_read_from_file(self):
        path = os.path.join(
            os.path.dirname(__file__), "__version_build_info_probe.json"
        )
        with open(path, "w") as f:
            json.dump({"git_sha": "abc1234", "built_at": "2026-06-21T18:30:00-07:00"}, f)
        original = version_module.BUILD_INFO_PATH
        version_module.BUILD_INFO_PATH = path
        try:
            with self._env_without_build_vars():
                data = json.loads(self.client.get("/version/").content)
        finally:
            version_module.BUILD_INFO_PATH = original
            os.remove(path)
        self.assertEqual(data["git_sha"], "abc1234")
        self.assertEqual(data["built_at"], "2026-06-21T18:30:00-07:00")

    def _get_with_env(self, env):
        """GET /version/ with the build vars set to ``env`` (others unset) and
        no build-info file, returning the parsed JSON."""
        from unittest import mock
        original = version_module.BUILD_INFO_PATH
        version_module.BUILD_INFO_PATH = "/nonexistent/build-info.json"
        try:
            with self._env_without_build_vars(), mock.patch.dict(os.environ, env):
                return json.loads(self.client.get("/version/").content)
        finally:
            version_module.BUILD_INFO_PATH = original

    def test_build_info_read_from_environment(self):
        """On the servers the container cannot write build-info.json, so the
        entrypoint exports ML_GIT_SHA / ML_BUILT_AT instead (#1459)."""
        sha = "0123456789abcdef0123456789abcdef01234567"  # full SHA, as github.sha gives
        data = self._get_with_env({"ML_GIT_SHA": sha, "ML_BUILT_AT": "2026-12-06T10:00:00-08:00"})
        self.assertEqual(data["git_sha"], sha)
        self.assertEqual(data["built_at"], "2026-12-06T10:00:00-08:00")

    def test_environment_wins_over_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"git_sha": "abc1234", "built_at": "2026-06-21T18:30:00-07:00"}, f)
        path = f.name
        from unittest import mock
        original = version_module.BUILD_INFO_PATH
        version_module.BUILD_INFO_PATH = path
        try:
            with self._env_without_build_vars(), mock.patch.dict(os.environ, {"ML_GIT_SHA": "def5678"}):
                data = json.loads(self.client.get("/version/").content)
        finally:
            version_module.BUILD_INFO_PATH = original
            os.remove(path)
        self.assertEqual(data["git_sha"], "def5678")
        # Only the SHA came from the environment; built_at still comes from the file.
        self.assertEqual(data["built_at"], "2026-06-21T18:30:00-07:00")

    def test_empty_environment_sha_falls_through_to_the_file(self):
        """An image built without the ML_GIT_SHA build argument (local dev)
        bakes ML_GIT_SHA="" into its environment (#1533); a one-off container
        that skips the entrypoint sees it empty, which must count as unset."""
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"git_sha": "abc1234", "built_at": "2026-06-21T18:30:00-07:00"}, f)
        path = f.name
        from unittest import mock
        original = version_module.BUILD_INFO_PATH
        version_module.BUILD_INFO_PATH = path
        try:
            with self._env_without_build_vars(), mock.patch.dict(os.environ, {"ML_GIT_SHA": ""}):
                data = json.loads(self.client.get("/version/").content)
        finally:
            version_module.BUILD_INFO_PATH = original
            os.remove(path)
        self.assertEqual(data["git_sha"], "abc1234")

    def test_malformed_environment_values_are_not_echoed(self):
        """The endpoint is public: anything that is not a hex SHA or a plain
        timestamp is reported as "unknown", never echoed back."""
        for bad_sha in ("<script>", "unknown", "abc", "g" * 40, "a" * 41, "abc1234\nx"):
            with self.subTest(sha=bad_sha):
                data = self._get_with_env({"ML_GIT_SHA": bad_sha, "ML_BUILT_AT": "<b>x</b>"})
                self.assertEqual(data["git_sha"], "unknown")
                self.assertEqual(data["built_at"], "unknown")
