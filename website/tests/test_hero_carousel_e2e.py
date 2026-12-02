"""
Browser tests for how the hero carousel loads banner videos (#1468).

They count the browser's requests for banner video URLs, which the Django test
client cannot see:

* only the active slide's video is requested on load;
* another slide's video is requested when that slide is shown;
* a visitor who prefers reduced motion requests no video at all;
* pressing Play under reduced motion loads the active video, and every slide
  shown after that (the gate comes off in ``setVideoPlayback``, not only on the
  slide that was active when Play was pressed).

Each reduced-motion test first loads the same page with no preference and
asserts a video *is* requested, so it cannot pass just because nothing was ever
requested.

Media is not served by the test server (DEBUG is off), so the video requests
are intercepted and answered with a 404. Only whether a request was made
matters here.

Skip-guarded like ``test_member_e2e.py``: the module skips when Playwright or
its Chromium is missing. Run with:

    python manage.py test website.tests.test_hero_carousel_e2e \
        --settings=makeabilitylab.settings_test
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

os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "1")

# How long to give the page to (not) request something before asserting.
SETTLE_MS = 1500


@unittest.skipIf(sync_playwright is None,
                 f"Playwright not installed ({_PLAYWRIGHT_IMPORT_ERROR})")
class HeroCarouselVideoLoadingE2ETests(StaticLiveServerTestCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            cls._pw = sync_playwright().start()
            cls._browser = cls._pw.chromium.launch()
        except Exception as exc:  # browser binary missing, etc.
            super().tearDownClass()
            raise unittest.SkipTest(f"Chromium unavailable for Playwright: {exc}")

    @classmethod
    def tearDownClass(cls):
        try:
            cls._browser.close()
            cls._pw.stop()
        finally:
            super().tearDownClass()

    # ---- fixtures -----------------------------------------------------------

    def setUp(self):
        from website.models import Banner
        for i in range(3):
            Banner.objects.create(title=f"Slide {i}", landing_page=True, favorite=True,
                                  video=f"banner/videos/slide{i}.mp4")

    def _open(self, reduced_motion="no-preference"):
        """Open the landing page; return (page, list of requested video names)."""
        context = self._browser.new_context(
            viewport={"width": 1280, "height": 800}, reduced_motion=reduced_motion)
        self.addCleanup(context.close)
        page = context.new_page()
        requested = []

        def handle(route):
            requested.append(route.request.url.rsplit("/", 1)[-1])
            route.fulfill(status=404, body="")
        page.route("**/media/banner/videos/**", handle)
        page.goto(f"{self.live_server_url}/")
        page.wait_for_selector("#main-carousel .item.active video")
        page.wait_for_timeout(SETTLE_MS)
        return page, requested

    def _slide_video_names(self, page):
        """Video file names in slide order, as rendered."""
        return page.eval_on_selector_all(
            "#main-carousel .carousel-inner > .item source",
            "els => els.map(e => e.getAttribute('src').split('/').pop())")

    def _wait_for_request(self, page, requested, name):
        for _ in range(30):
            if name in requested:
                return
            page.wait_for_timeout(100)
        self.fail(f"{name} was never requested; requested: {requested}")

    # ---- tests --------------------------------------------------------------

    def test_only_active_slide_video_is_requested(self):
        page, requested = self._open()
        names = self._slide_video_names(page)
        self.assertEqual(len(names), 3)
        self.assertEqual(set(requested), {names[0]})

    def test_second_video_requested_when_its_slide_is_shown(self):
        page, requested = self._open()
        names = self._slide_video_names(page)
        self.assertNotIn(names[1], requested)
        page.click("#main-carousel .carousel-indicators li:nth-child(2)")
        self._wait_for_request(page, requested, names[1])
        self.assertNotIn(names[2], requested)

    def test_no_video_requested_under_reduced_motion(self):
        _, control = self._open()
        self.assertTrue(control, "control: with no preference a video must load")
        _, requested = self._open(reduced_motion="reduce")
        self.assertEqual(requested, [])

    def test_play_control_loads_video_under_reduced_motion(self):
        _, control = self._open()
        self.assertTrue(control, "control: with no preference a video must load")
        page, requested = self._open(reduced_motion="reduce")
        self.assertEqual(requested, [])
        names = self._slide_video_names(page)
        toggle = page.locator("#main-carousel .carousel-motion-toggle")
        self.assertEqual(toggle.get_attribute("aria-label"), "Play background motion")
        toggle.click()
        self._wait_for_request(page, requested, names[0])

    def test_after_play_under_reduced_motion_the_next_slide_also_loads(self):
        _, control = self._open()
        self.assertTrue(control, "control: with no preference a video must load")
        page, requested = self._open(reduced_motion="reduce")
        self.assertEqual(requested, [])
        names = self._slide_video_names(page)
        page.locator("#main-carousel .carousel-motion-toggle").click()
        self._wait_for_request(page, requested, names[0])
        page.click("#main-carousel .carousel-indicators li:nth-child(2)")
        self._wait_for_request(page, requested, names[1])
