"""
Regression tests for the hero carousel motion accessibility work (#1294).

These pin the *template contract* the reduced-motion JS depends on, rendered
through the real index view / base template:

1. The hero ``<video>`` keeps its ``autoplay`` attribute. This is deliberate
   (progressive enhancement): with JS disabled the video must still play exactly
   as before; carousel.js pauses it under ``prefers-reduced-motion`` and via the
   pause control. A regression that drops ``autoplay`` would silently break the
   no-JS baseline — so we lock it here.
2. A ``poster`` is emitted for the video when the banner has an image, so a
   still frame shows while the video is paused.
3. The WCAG 2.2.2 pause/play control (``.carousel-motion-toggle``) is present.

The JS behavior itself (pausing under reduced motion, toggling) is verified
manually + via Pa11y; these tests guard the markup it hooks into.
"""

import re
import shutil
import tempfile

from django.test import override_settings
from django.urls import reverse

from website.models import Banner
from website.tests.base import DatabaseTestCase


def _make_png_upload(name="poster.png", size=(1600, 500)):
    """A real (tiny) in-memory PNG so easy_thumbnails can generate a poster."""
    from io import BytesIO

    from PIL import Image
    from django.core.files.uploadedfile import SimpleUploadedFile

    buffer = BytesIO()
    Image.new("RGB", size, (90, 9, 121)).save(buffer, format="PNG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/png")


class HeroVideoMarkupTests(DatabaseTestCase):
    """The hero <video> markup contract that the #1294 JS relies on."""

    def _get_index(self):
        return self.client.get(reverse("website:index"))

    def test_video_banner_keeps_autoplay(self):
        """autoplay must stay in the markup (no-JS baseline must still play)."""
        Banner.objects.create(
            title="Vid", landing_page=True, video="banner/videos/clip.mp4"
        )
        html = self._get_index().content.decode()
        self.assertIn("<video", html)
        self.assertIn("autoplay", html)

    @override_settings(MEDIA_ROOT=tempfile.mkdtemp())
    def test_video_banner_with_image_emits_poster(self):
        """A banner image becomes the video's poster (still frame when paused)."""
        Banner.objects.create(
            title="VidWithPoster",
            landing_page=True,
            video="banner/videos/clip.mp4",
            image=_make_png_upload(),
        )
        html = self._get_index().content.decode()
        self.assertIn("<video", html)
        self.assertIn("poster=", html)

    def test_video_banner_without_image_has_no_poster(self):
        """No banner image -> no poster attribute (browser uses first frame)."""
        Banner.objects.create(
            title="VidNoPoster", landing_page=True, video="banner/videos/clip.mp4"
        )
        html = self._get_index().content.decode()
        self.assertIn("<video", html)
        self.assertNotIn("poster=", html)


class CarouselPauseControlTests(DatabaseTestCase):
    """WCAG 2.2.2 pause/play control is present in the carousel markup."""

    def test_pause_control_rendered(self):
        Banner.objects.create(
            title="Vid", landing_page=True, video="banner/videos/clip.mp4"
        )
        html = self.client.get(reverse("website:index")).content.decode()
        self.assertIn("carousel-motion-toggle", html)


class HeroVideoLoadingTests(DatabaseTestCase):
    """Hero markup from #1468: a truthful (or absent) ``type``, only the first
    slide autoplays, and, for a banner with an image (its poster), inactive
    slides don't preload and every source is gated on
    ``prefers-reduced-motion: no-preference``, so a visitor who prefers reduced
    motion downloads no video at all. A banner with no image is never gated:
    its first frame is all that can fill the hero."""

    def setUp(self):
        super().setUp()
        media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media_root, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=media_root)
        override.enable()
        self.addCleanup(override.disable)

    def _videos(self, *names, image=True):
        for i, name in enumerate(names):
            Banner.objects.create(title=f"V{i}", landing_page=True, favorite=True,
                                  video=f"banner/videos/{name}",
                                  image=_make_png_upload(f"p{i}.png") if image else None)
        # The landing view shuffles banners, so assertions below are about
        # position in the page, not about which file lands where.
        html = self.client.get(reverse("website:index")).content.decode()
        return re.findall(r"<video\b.*?</video>", html, re.S)

    def _source(self, video_html):
        return re.search(r"<source\b[^>]*>", video_html).group(0)

    def _tag(self, video_html):
        return video_html.split(">")[0]

    def test_source_type_follows_extension(self):
        for name, mime in (("a.mp4", "video/mp4"), ("b.m4v", "video/mp4"),
                           ("c.webm", "video/webm"), ("d.MP4", "video/mp4")):
            with self.subTest(name):
                Banner.objects.all().delete()
                (video,) = self._videos(name)
                self.assertIn(f'type="{mime}"', self._source(video))

    def test_mov_source_has_no_type_attribute(self):
        # Chromium doesn't claim video/quicktime, so a truthful type would make
        # it skip a .mov it can actually play. With no type it fetches and decides.
        (video,) = self._videos("legacy.mov")
        self.assertNotIn("type=", self._source(video))
        self.assertIn("legacy.mov", self._source(video))

    def test_only_first_slide_autoplays(self):
        for image in (True, False):
            with self.subTest(image=image):
                Banner.objects.all().delete()
                videos = self._videos("a.mp4", "b.mp4", "c.mp4", image=image)
                self.assertEqual(len(videos), 3)
                self.assertEqual([("autoplay" in self._tag(v)) for v in videos],
                                 [True, False, False])

    def test_inactive_slides_have_preload_none(self):
        videos = self._videos("a.mp4", "b.mp4")
        self.assertNotIn('preload="none"', self._tag(videos[0]))
        self.assertIn('preload="none"', self._tag(videos[1]))

    def test_sources_are_gated_on_reduced_motion(self):
        for video in self._videos("a.mp4", "b.mov"):
            self.assertIn('media="(prefers-reduced-motion: no-preference)"',
                          self._source(video))

    def test_banner_without_image_is_not_gated_and_preloads(self):
        # No poster: the paused first frame is the only thing that can fill the
        # hero, so the browser must be allowed to fetch it.
        videos = self._videos("a.mp4", "b.mp4", image=False)
        for video in videos:
            self.assertNotIn("media=", self._source(video))
            self.assertNotIn('preload="none"', self._tag(video))
