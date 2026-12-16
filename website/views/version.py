"""
Machine-readable version / build-info endpoint (#1366).

Exposes the running code version as JSON at ``/version/`` (and ``/version.json``)
so the deployed build can be checked without fetching a full page and scraping
the ``<!-- Makeability Lab website version ... -->`` comment in ``base.html``.

``version`` / ``description`` / ``environment`` come straight from
``settings.py``. ``git_sha`` and ``built_at`` are captured *once at container
start* by ``docker-entrypoint.sh``, never per request, and read in this order:

1. The environment variables ``ML_GIT_SHA`` and ``ML_BUILT_AT``, which the
   entrypoint exports before starting Gunicorn, so all workers see one value.
   On the servers the image carries ``ML_GIT_SHA`` (the full 40-character
   ``github.sha``, a build argument baked in by the Dockerfile, #1533);
   otherwise the entrypoint uses ``git rev-parse --short HEAD``. This is the
   path that works on the servers, where the container user cannot write
   ``/code`` (#1459).
2. The build-info file at :data:`BUILD_INFO_PATH`, which the entrypoint also
   tries to write (it succeeds in local dev).
3. ``"unknown"``.

``git_sha`` must look like a hex SHA (7–40 characters) or it is reported as
``"unknown"``, since this endpoint is public. ``built_at`` is the **container
start time**, not an image build time; the name is kept for compatibility.
Compare deploys by ``git_sha`` (a prefix match works for short vs full SHAs).

These two fields are what actually answer *"is prod stale?"*: a bumped tag that
never deployed shows an old ``git_sha`` / ``built_at`` at a glance. No new info
is disclosed -- ``version`` / ``description`` are already public via the HTML
comment.

Example::

    GET /version/
    {
      "version": "2.16.3",
      "description": "Fix the project listing page ...",
      "environment": "PROD",
      "git_sha": "02909b0",
      "built_at": "2026-06-21T18:30:00-07:00",
      "server": "gunicorn/23.0.0",
      "log_to_file": true,
      "log_file": "/code/media/debug.log",
      "log_rotation": "ConcurrentRotatingFileHandler",
      ...
      "ffmpeg": true,
      "static_serving": "app",
      "static_manifest_hash": "0c2f6a1be4d7",
      "migrations_applied": true
    }

The ``server`` field is the WSGI server's self-reported ``SERVER_SOFTWARE``
(``gunicorn/<ver>`` vs. Django's ``WSGIServer/<ver> CPython/<ver>``), read off
the live request -- it's the ground-truth answer to *"is this actually running
Gunicorn?"* after the #1034 swap, not an inference from env vars or git_sha.

``log_to_file`` / ``log_file`` report whether the ``LOGGING`` file handler is live
or degraded to a NullHandler, and which path it resolved to (#1283). We have no
console access on the -test or prod servers, so without this a bad log directory
would silently blackhole every log record with no way to notice: ``log_to_file:
false`` means the app is running blind, and ``log_file`` says which directory was
at fault. Nothing new is disclosed -- the path is derivable from the public repo.

``log_rotation`` names the live rotation handler class (#1439). Gunicorn runs 3
workers over one debug.log, so it must be ``ConcurrentRotatingFileHandler``;
anything else means the multiprocess-safe handler degraded (package missing from
the image, or no usable lock directory), and the log then never rolls over and
grows without bound (see ``_file_log_handler`` in settings.py).

Note that ``log_to_file: true`` only means the log *directory* was writable at
startup. To confirm records are really landing, tail the file over SSH at
``/cse/web/research/makelab/www[-test]/debug.log`` -- there is no web path to the
log (the old ``/logs/`` URL is gone; see docs/DEPLOYMENT.md).

``static_serving`` is ``"app"`` when this process serves its own CSS and JS
(#1528); anything else names why it fell back to Apache's old ``/static/`` copy.
``static_manifest_hash`` identifies the static files the process loaded from its
image, and should equal the hash in that deploy's preflight log. ``version``
and ``git_sha`` come from the same image (the servers run its code, not a
mounted checkout, #1533); the hash differs between images only when a static
file changed. See "Verifying Deployment" in docs/DEPLOYMENT.md.

``migrations_applied`` is ``true`` when the database has every migration the
running code ships, ``false`` when it doesn't (the deploy's ``migrate_safely``
step did not run or failed), and ``null`` when the database could not be asked
(#1317; see ``website/utils/migration_status.py``).
"""

import json
import logging
import os
import re

from django.conf import settings
from django.contrib.staticfiles.storage import staticfiles_storage
from django.http import JsonResponse

from website.utils import video_utils
from website.utils.backup_status import get_backup_status
from website.utils.migration_status import migrations_applied

# Module logger (configured in settings.LOGGING).
_logger = logging.getLogger(__name__)

# Small JSON file written by docker-entrypoint.sh at container start. Not
# committed (gitignored); the view tolerates its absence.
BUILD_INFO_PATH = os.path.join(settings.BASE_DIR, "build-info.json")


# A git SHA as the entrypoint or GitHub Actions spells it: short or full hex.
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")

# Longest built_at accepted from the environment (an ISO 8601 timestamp is 25).
_MAX_BUILT_AT_LEN = 40


def _clean_sha(value):
    """Return ``value`` if it looks like a git SHA, else ``None``."""
    value = (value or "").strip().lower()
    return value if _SHA_RE.fullmatch(value) else None


def _clean_built_at(value):
    """Return ``value`` if it is a short printable timestamp string, else ``None``."""
    value = (value or "").strip()
    if value and len(value) <= _MAX_BUILT_AT_LEN and re.match(r"^[0-9T:+\-.Z ]+$", value):
        return value
    return None


def _read_build_info():
    """
    Return ``{"git_sha": ..., "built_at": ...}``: from the ``ML_GIT_SHA`` /
    ``ML_BUILT_AT`` environment variables when set and well-formed, else from
    the build-info file, else ``"unknown"``. Never raises -- a broken or absent
    source just yields the next one.

    Example: with ``ML_GIT_SHA=02909b0`` and ``ML_BUILT_AT=2026-12-06T10:00:00-08:00``
    in the environment, this returns those two values without touching the file;
    with ``ML_GIT_SHA=not-a-sha`` it falls through to the file for ``git_sha``.
    """
    env_sha = _clean_sha(os.environ.get("ML_GIT_SHA"))
    env_built_at = _clean_built_at(os.environ.get("ML_BUILT_AT"))
    if env_sha and env_built_at:
        return {"git_sha": env_sha, "built_at": env_built_at}
    file_info = _read_build_info_file()
    return {
        "git_sha": env_sha or file_info["git_sha"],
        "built_at": env_built_at or file_info["built_at"],
    }


def _read_build_info_file():
    """
    Return ``{"git_sha": ..., "built_at": ...}`` read from the build-info file,
    falling back to ``"unknown"`` for any missing/unreadable value. Never raises
    -- a broken or absent file just yields the fallbacks.
    """
    fallback = {"git_sha": "unknown", "built_at": "unknown"}
    try:
        with open(BUILD_INFO_PATH) as f:
            data = json.load(f)
    except FileNotFoundError:
        return fallback
    except (OSError, ValueError) as e:
        _logger.warning("Could not read build-info file %s: %s", BUILD_INFO_PATH, e)
        return fallback
    return {
        "git_sha": data.get("git_sha") or "unknown",
        "built_at": data.get("built_at") or "unknown",
    }


def version(request):
    """
    GET /version/ (and /version.json) -> JSON build/version info.

    Unauthenticated and free of sensitive data. Sets ``Cache-Control: no-store``
    so Apache or any intermediary can't serve a stale version string -- the whole
    point is to read the *current* deployed build.
    """
    build_info = _read_build_info()
    backup = get_backup_status()
    payload = {
        "version": settings.ML_WEBSITE_VERSION,
        "description": settings.ML_WEBSITE_VERSION_DESCRIPTION,
        "environment": settings.DJANGO_ENV or "unknown",
        "git_sha": build_info["git_sha"],
        "built_at": build_info["built_at"],
        # WSGI server handling this request: "gunicorn/<ver>" under #1034,
        # "WSGIServer/<ver> CPython/<ver>" if the dev runserver is somehow live.
        "server": request.META.get("SERVER_SOFTWARE", "unknown"),
        # Is the LOGGING file handler live, and where does it point (#1283)? False
        # means it degraded to a NullHandler and this server is logging nowhere --
        # the only remote way to notice, since we have no console on -test/prod.
        "log_to_file": settings.LOG_TO_FILE,
        "log_file": settings.LOG_FILE,
        # Which rotation handler is live (#1439). Anything other than
        # "ConcurrentRotatingFileHandler" means the multiprocess-safe handler
        # degraded, and the log then never rolls over and grows without bound.
        "log_rotation": settings.LOG_ROTATION,
        # Database backup health (#1443). The nightly dump lands in a Docker
        # volume on a host with no shell, so this is the only way to check it
        # without logging into /admin. backup_ok false means either the last
        # pass failed or the newest dump has gone stale -- backup_problem says
        # which. No paths or error internals beyond that: this endpoint is
        # public.
        "backup_ok": backup["healthy"],
        "last_backup_at": (
            backup["last_backup_at"].isoformat() if backup["last_backup_at"] else None
        ),
        "backup_age_hours": backup["age_hours"],
        "backup_count": backup["backup_count"],
        # Can this server convert banner videos (#1468)? False means ffmpeg is
        # missing (in local dev, the checkout is ahead of the image), so banner video
        # uploads over 10 MB are refused until the image is rebuilt.
        "ffmpeg": video_utils.ffmpeg_available(),
        # Who serves CSS and JS, and which collected set (#1528). The hash is
        # null in legacy mode, or when the image has no manifest.
        "static_serving": settings.STATIC_SERVING,
        "static_manifest_hash": getattr(staticfiles_storage, "manifest_hash", None) or None,
        # Are all migrations applied (#1317)? The servers migrate only in the
        # deploy workflow's migrate_safely step, so false means that step did
        # not run or failed. It reads the migration files of the running code,
        # which on the servers is the image's own copy (#1533). Null: the database could
        # not be asked. Cached per worker for a minute.
        "migrations_applied": migrations_applied(),
    }
    response = JsonResponse(payload)
    response["Cache-Control"] = "no-store"
    return response
