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
import shutil
import tempfile
import unittest

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings

try:
    from playwright.sync_api import sync_playwright
    _PLAYWRIGHT_IMPORT_ERROR = None
except Exception as exc:  # pragma: no cover - environment dependent
    sync_playwright = None
    _PLAYWRIGHT_IMPORT_ERROR = exc

os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "1")

# How long to give the page to (not) request something before asserting.
SETTLE_MS = 1500


def _png_upload(name="poster.png"):
    """A small real PNG, so the banner has an image (and its video a poster)."""
    from io import BytesIO

    from django.core.files.uploadedfile import SimpleUploadedFile
    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (160, 50), (90, 9, 121)).save(buffer, format="PNG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/png")


class _BrowserMixin:
    """One Chromium per class; a temp MEDIA_ROOT per test."""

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

    def setUp(self):
        super().setUp()
        media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media_root, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=media_root)
        override.enable()
        self.addCleanup(override.disable)


@unittest.skipIf(sync_playwright is None,
                 f"Playwright not installed ({_PLAYWRIGHT_IMPORT_ERROR})")
class HeroCarouselVideoLoadingE2ETests(_BrowserMixin, StaticLiveServerTestCase):
    """Banners with an image: the image is the poster, so their videos are
    gated on reduced motion and the inactive ones don't preload."""

    # ---- fixtures -----------------------------------------------------------

    def setUp(self):
        super().setUp()
        from website.models import Banner
        for i in range(3):
            Banner.objects.create(title=f"Slide {i}", landing_page=True, favorite=True,
                                  video=f"banner/videos/slide{i}.mp4",
                                  image=_png_upload(f"poster{i}.png"))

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


# A one-second 320x160 H.264 clip, small enough to keep in the repo, so the
# browser has real frames to paint (the CI e2e job has no ffmpeg to make one).
FIXTURE_MP4 = os.path.join(os.path.dirname(__file__), "fixtures", "hero_frame.mp4")


@unittest.skipIf(sync_playwright is None,
                 f"Playwright not installed ({_PLAYWRIGHT_IMPORT_ERROR})")
class HeroVideoWithoutImageE2ETests(_BrowserMixin, StaticLiveServerTestCase):
    """A video banner with no image has no poster, so it is never gated: its
    first frame is the only thing that can fill the hero. Gating it would leave
    a black hero for reduced-motion visitors and for anyone who pauses (#1477
    review, finding 1)."""

    def setUp(self):
        super().setUp()
        from website.models import Banner
        for i in range(2):
            Banner.objects.create(title=f"Bare {i}", landing_page=True, favorite=True,
                                  video=f"banner/videos/bare{i}.mp4")
        with open(FIXTURE_MP4, "rb") as handle:
            self.clip = handle.read()

    def _open(self, reduced_motion):
        context = self._browser.new_context(
            viewport={"width": 1280, "height": 800}, reduced_motion=reduced_motion)
        self.addCleanup(context.close)
        page = context.new_page()
        page.route("**/media/banner/videos/**",
                   lambda route: route.fulfill(status=200, body=self.clip,
                                               content_type="video/mp4"))
        page.goto(f"{self.live_server_url}/")
        page.wait_for_selector("#main-carousel .item.active video")
        return page

    def _wait_for_frame(self, page, slide_index):
        """Wait until that slide's video has a frame to paint (readyState >= 2)."""
        page.wait_for_function(
            "i => { const v = document.querySelectorAll("
            "'#main-carousel .carousel-inner > .item video')[i];"
            " return v && v.readyState >= 2; }", arg=slide_index, timeout=5000)

    def test_first_frame_is_painted_under_reduced_motion(self):
        page = self._open("reduce")
        self._wait_for_frame(page, 0)
        video = page.locator("#main-carousel .item.active video")
        self.assertTrue(video.evaluate("v => v.paused"), "reduced motion must not play")

    def test_next_slide_has_a_frame_after_pause(self):
        page = self._open("no-preference")
        page.locator("#main-carousel .carousel-motion-toggle").click()  # Pause
        page.click("#main-carousel .carousel-indicators li:nth-child(2)")
        self._wait_for_frame(page, 1)


@unittest.skipIf(sync_playwright is None,
                 f"Playwright not installed ({_PLAYWRIGHT_IMPORT_ERROR})")
class BannerVideoSizeCheckE2ETests(_BrowserMixin, StaticLiveServerTestCase):
    """banner_video_size_check.js on the banner admin form."""

    def setUp(self):
        super().setUp()
        from django.contrib.auth import get_user_model
        get_user_model().objects.create_superuser("root", "r@example.com", "pw-e2e")

    def _add_page(self):
        context = self._browser.new_context(viewport={"width": 1280, "height": 900})
        self.addCleanup(context.close)
        page = context.new_page()
        page.goto(f"{self.live_server_url}/admin/login/")
        page.fill("#id_username", "root")
        page.fill("#id_password", "pw-e2e")
        page.click("input[type=submit]")
        page.goto(f"{self.live_server_url}/admin/website/banner/add/")
        # Shrink the ceiling so a small file stands in for an oversized one.
        page.eval_on_selector("#id_video", "el => el.setAttribute('data-max-upload-bytes', '100')")
        return page

    def test_oversized_file_blocks_submit_and_is_announced(self):
        page = self._add_page()
        posts = []
        page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
        page.set_input_files("#id_video", files=[{
            "name": "big.mp4", "mimeType": "video/mp4", "buffer": b"\x00" * 500}])
        error = page.locator("#id_video-size-error")
        self.assertEqual(error.get_attribute("role"), "alert")
        # One decimal, like the server's message: 500 bytes against a
        # 100-byte ceiling reads "0.0 MB", not "0 MB".
        self.assertIn("This file is 0.0 MB; a banner video upload can be at most 0.0 MB",
                      error.inner_text())
        self.assertEqual(page.get_attribute("#id_video", "aria-invalid"), "true")
        page.click("input[name=_save]")
        page.wait_for_timeout(500)
        self.assertEqual(posts, [], "the form must not be submitted")
        self.assertEqual(page.evaluate("document.activeElement.id"), "id_video")

    def test_valid_file_restores_aria_describedby(self):
        page = self._add_page()
        original = page.get_attribute("#id_video", "aria-describedby") or ""
        page.set_input_files("#id_video", files=[{
            "name": "big.mp4", "mimeType": "video/mp4", "buffer": b"\x00" * 500}])
        described = page.get_attribute("#id_video", "aria-describedby").split()
        self.assertIn("id_video-size-error", described)
        for token in original.split():
            self.assertIn(token, described)  # the help text stays linked
        page.set_input_files("#id_video", files=[{
            "name": "ok.mp4", "mimeType": "video/mp4", "buffer": b"\x00" * 50}])
        self.assertEqual(page.get_attribute("#id_video", "aria-describedby") or "", original)
        self.assertIsNone(page.get_attribute("#id_video", "aria-invalid"))
