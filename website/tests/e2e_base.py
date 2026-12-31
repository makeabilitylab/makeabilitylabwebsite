"""
Shared Playwright lifecycle for the browser (e2e) tests (#1489).

Every browser test class subclasses :class:`PlaywrightLiveServerTestCase`
rather than starting Playwright itself, so the driver and Chromium are started
and stopped in one place::

    from website.tests.e2e_base import PlaywrightLiveServerTestCase

    class MyPageE2ETests(PlaywrightLiveServerTestCase):
        def test_something(self):
            page = self._browser.new_page()
            self.addCleanup(page.close)
            page.goto(f"{self.live_server_url}/")

Playwright and its Chromium are not part of the normal test image, so a class
built on this base SKIPS itself (rather than erroring) when either is missing,
and ``python manage.py test website`` stays green without them. Set
``REQUIRE_PLAYWRIGHT=1`` to turn that skip into a failure; CI's ``e2e`` job
does, so a broken browser can't pass as green with nothing run (#1509). That
job installs both and names each e2e module explicitly in
``.github/workflows/test.yml``; a new e2e module must be added there too, or it
never runs in CI.

This module is deliberately not named ``test_*``, so test discovery does not
collect it. Its lifecycle is unit-tested in ``test_e2e_base.py``.
"""

import os
import unittest

from django.contrib.staticfiles.testing import StaticLiveServerTestCase

try:
    from playwright.sync_api import sync_playwright
    _PLAYWRIGHT_IMPORT_ERROR = None
except Exception as exc:  # pragma: no cover - environment dependent
    sync_playwright = None
    _PLAYWRIGHT_IMPORT_ERROR = exc

# Playwright's sync API spins up its own subprocess; allow it inside Django's
# test thread.
os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "1")


def _unavailable(message):
    """The exception for a missing browser: a skip, or a failure if required."""
    if os.environ.get("REQUIRE_PLAYWRIGHT") == "1":
        return RuntimeError(f"REQUIRE_PLAYWRIGHT=1 but {message}")
    return unittest.SkipTest(message)


class PlaywrightBrowserMixin:
    """One Playwright driver and one Chromium per test class.

    Sets ``cls._pw`` (the driver) and ``cls._browser`` (Chromium). It does not
    depend on the live server, so it can be unit-tested on a plain
    ``unittest.TestCase``.

    Teardown is done with class cleanups, not a ``tearDownClass`` override:
    unittest runs them both after the class's tests and when ``setUpClass``
    raises (``SkipTest`` included), and each runs even if another fails. So a
    failed Chromium launch still stops the driver, and a failing
    ``browser.close()`` cannot skip ``pw.stop()``. On the normal path the
    order is ``browser.close``, ``pw.stop``, then Django's live-server
    shutdown.
    """

    @classmethod
    def setUpClass(cls):
        # Checked before super().setUpClass() so no live server is started.
        if sync_playwright is None:
            raise _unavailable(f"Playwright not installed ({_PLAYWRIGHT_IMPORT_ERROR})")
        super().setUpClass()
        try:
            cls._pw = sync_playwright().start()
            cls.addClassCleanup(cls._pw.stop)
            cls._browser = cls._pw.chromium.launch()
            cls.addClassCleanup(cls._browser.close)
        except Exception as exc:  # browser binary missing, etc.
            # Kept for parity with the old code. unittest runs the class
            # cleanups (server thread, settings, driver) itself; this only
            # rebalances available_apps. Do not add teardown work here.
            super().tearDownClass()
            raise _unavailable(f"Chromium unavailable for Playwright: {exc}") from exc


class PlaywrightLiveServerTestCase(PlaywrightBrowserMixin, StaticLiveServerTestCase):
    """A live-server test case with a shared Chromium (``self._browser``).

    ``StaticLiveServerTestCase`` serves collected and app static files, so the
    JS and CSS under test are loaded by the browser. It subclasses
    ``TransactionTestCase``, so fixtures created in ``setUp`` are visible to
    the live-server thread.
    """
