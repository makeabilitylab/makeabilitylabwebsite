"""
Test-only Django settings.

Run with:
    python manage.py test website --settings=makeabilitylab.settings_test

What it changes
---------------
Logging goes nowhere, passwords hash fast, login throttling is off, banner
video conversions run inline, and static files are served unhashed (each is
explained where it is set below). The database comes from the
``DATABASE_HOST``/``DATABASE_PORT`` environment variables when they are set
(CI), else from the base settings.

The test database is built by running the committed migrations, exactly as a
server applies them (#1317). Until 2026-12 ``website/migrations/`` was
gitignored, and this file set ``MIGRATION_MODULES = {'website': None}`` to
build the website tables straight from the models instead (#1267); that shim
is gone.
"""
import os

from makeabilitylab.settings import *  # noqa: F401,F403

# Let CI point the database at its Postgres service container. Locally (inside
# the website container) these env vars are unset, so we inherit HOST='db' from
# the base settings fallback; CI sets DATABASE_HOST=localhost.
DATABASES["default"]["HOST"] = os.environ.get(  # noqa: F405
    "DATABASE_HOST", DATABASES["default"]["HOST"]  # noqa: F405
)
DATABASES["default"]["PORT"] = os.environ.get(  # noqa: F405
    "DATABASE_PORT", DATABASES["default"].get("PORT", "5432")  # noqa: F405
)

# The base settings wire a rotating file handler to /code/media/debug.log (a
# container path). Django evaluates LOGGING at startup, so on any host without
# that directory — a CI runner, a fresh checkout — django.setup() crashes
# before a single test runs. Swap just the 'file' handler for a no-op; this
# keeps every logger's handler reference valid while never touching disk.
LOGGING["handlers"]["file"] = {"class": "logging.NullHandler"}  # noqa: F405
# Keep the derived setting honest — it names the handler class actually wired
# up, and /version.json reports it (#1439).
LOG_ROTATION = "NullHandler"

# Speed up the auth tests (Data Health suite creates real superuser rows).
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# Login throttling (django-axes) is off for the suite: its auth backend needs
# the HttpRequest, which `self.client.login(...)` does not pass, and lockout
# state would leak between tests that share a username. The tests that cover
# the throttle itself (test_login_throttle.py) switch it back on.
AXES_ENABLED = False

# Run banner video conversions (#1468) inside the on_commit callback instead of
# a background thread, so a test can capture the callback and see the result.
BANNER_VIDEO_CONVERT_INLINE = True

# Plain, unhashed static files (#1528). The test runner turns DEBUG off, and the
# real storage would then need a collected manifest, which a checkout doesn't
# have. test_static_files.py switches back to the real one.
STORAGES = {
    **STORAGES,  # noqa: F405
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
# Don't scan STATIC_ROOT each time a test client is created.
WHITENOISE_AUTOREFRESH = True
