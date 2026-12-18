"""
Regression tests for sharp news header images on HiDPI screens (#1543).

Bug this pins
-------------
The news page header was rendered as a single 750x450 JPEG and the listing
cards as a single 500x300 JPEG, while the CSS stretches each to the full width
of its column. On a screen with a device pixel ratio of 2 the browser upscaled
those images 2x, so headers looked soft and pixelated even though editors
upload 1600x960 originals.

The fix adds a ``srcset`` with a 1x and a 2x candidate. Every candidate keeps
the crop field's 5:3 ratio (see ``test_crop_aspect_ratio.py``), so the editor's
crop box is never trimmed by a second center-crop.

These tests render the real pages with a real uploaded image and check the
pixel size of each generated file, not just the markup. They also pin the
failure path: when a thumbnail cannot be generated (e.g. the source file is
missing on disk), ``srcset`` is left out entirely, because an empty candidate
(``" 1x,  2x"``) makes browsers request relative URLs named ``1x`` and ``2x``.
"""

import io
import os
import re
import shutil
import tempfile
from html.parser import HTMLParser
from urllib.parse import unquote

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from PIL import Image

from website.models.news import NEWS_THUMBNAIL_SIZE
from website.tests.base import DatabaseTestCase


def _jpeg_upload(name="header.jpg", size=(1600, 960)):
    """Return an in-memory JPEG upload of the given size (a 5:3 header by default)."""
    buffer = io.BytesIO()
    Image.new("RGB", size, (75, 46, 131)).save(buffer, format="JPEG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/jpeg")


class _ImgCollector(HTMLParser):
    """Collect the attributes of every ``<img>`` tag in a page."""

    def __init__(self):
        super().__init__()
        self.imgs = []

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            self.imgs.append(dict(attrs))


def _imgs(html):
    """Return a list of attribute dicts, one per ``<img>`` in ``html``."""
    parser = _ImgCollector()
    parser.feed(html)
    return parser.imgs


def _parse_srcset(srcset):
    """
    Parse a ``srcset`` value into a ``{descriptor: url}`` dict.

    Example:
        >>> _parse_srcset("/a.jpg 1x, /b.jpg 2x")
        {'1x': '/a.jpg', '2x': '/b.jpg'}
    """
    candidates = {}
    for part in srcset.split(","):
        url, descriptor = part.strip().rsplit(None, 1)
        if descriptor in candidates:
            raise AssertionError(f"duplicate {descriptor} candidate in srcset {srcset!r}")
        candidates[descriptor] = url
    return candidates


def _pixel_size(url):
    """Open the generated thumbnail behind a media URL and return its (w, h)."""
    if not url.startswith(settings.MEDIA_URL):
        raise AssertionError(f"{url!r} is not under MEDIA_URL {settings.MEDIA_URL!r}")
    rel = unquote(url[len(settings.MEDIA_URL):])
    with Image.open(os.path.join(settings.MEDIA_ROOT, rel)) as image:
        return image.size


class NewsHeaderSrcsetTests(DatabaseTestCase):
    """The news page header and listing cards offer a 2x image for HiDPI screens."""

    @classmethod
    def setUpClass(cls):
        # A temp MEDIA_ROOT made here, not at import time, so a filtered test
        # run that never reaches this class leaves no directory behind.
        cls._media_root = tempfile.mkdtemp(prefix="ml_news_srcset_")
        cls.addClassCleanup(shutil.rmtree, cls._media_root, ignore_errors=True)
        media_override = override_settings(MEDIA_ROOT=cls._media_root)
        media_override.enable()
        cls.addClassCleanup(media_override.disable)
        super().setUpClass()

    def setUp(self):
        self.item = self.make_news_item(
            title="Sharp Header Test",
            image=_jpeg_upload(),
            cropping="0,0,1600,960",
            alt_text="A purple test image.",
        )

    def _header_img(self, html, css_class):
        """Return the attrs of the one ``<img>`` whose class includes ``css_class``."""
        matches = [i for i in _imgs(html) if css_class in i.get("class", "").split()]
        self.assertEqual(len(matches), 1, f"expected one <img class={css_class}>")
        return matches[0]

    def _assert_1x_2x(self, img, size_1x, size_2x):
        """Assert ``src`` is the 1x size and ``srcset`` offers that 1x plus a 2x."""
        self.assertIn("srcset", img, "header <img> has no srcset")
        candidates = _parse_srcset(img["srcset"])
        self.assertEqual(set(candidates), {"1x", "2x"})
        self.assertEqual(candidates["1x"], img["src"])
        self.assertEqual(_pixel_size(candidates["1x"]), size_1x)
        self.assertEqual(_pixel_size(candidates["2x"]), size_2x)

    def test_news_page_header_has_1x_and_2x(self):
        response = self.client.get(
            reverse("website:news_item_by_slug", kwargs={"slug": self.item.slug})
        )
        self.assertEqual(response.status_code, 200)
        img = self._header_img(response.content.decode(), "news-item-image")
        self._assert_1x_2x(img, (750, 450), (1500, 900))

    def test_news_listing_card_has_1x_and_2x(self):
        response = self.client.get(reverse("website:news_listing"))
        self.assertEqual(response.status_code, 200)
        cards = [
            i for i in _imgs(response.content.decode())
            if i.get("alt") == "A purple test image."
        ]
        self.assertEqual(len(cards), 1, "expected exactly one card <img> for the item")
        # The template hardcodes the 2x size; pin it to twice the 1x so the two
        # cannot drift apart if NEWS_THUMBNAIL_SIZE changes.
        width, height = NEWS_THUMBNAIL_SIZE
        self._assert_1x_2x(cards[0], (width, height), (2 * width, 2 * height))

    def test_small_upload_still_renders_both_sizes(self):
        """``upscale=True`` keeps a small upload working at both densities."""
        small = self.make_news_item(
            title="Small Header Test",
            image=_jpeg_upload("small.jpg", size=(500, 300)),
            cropping="0,0,500,300",
            alt_text="A small purple test image.",
        )
        response = self.client.get(
            reverse("website:news_item_by_slug", kwargs={"slug": small.slug})
        )
        img = self._header_img(response.content.decode(), "news-item-image")
        self._assert_1x_2x(img, (750, 450), (1500, 900))

    def test_item_without_image_has_no_srcset(self):
        """The default placeholder is a static file, so it gets no srcset."""
        plain = self.make_news_item(title="No Image Test")
        response = self.client.get(
            reverse("website:news_item_by_slug", kwargs={"slug": plain.slug})
        )
        img = self._header_img(response.content.decode(), "news-item-image")
        self.assertNotIn("srcset", img)
        self.assertTrue(re.search(r"news-thumbnails/", img["src"]))

    def _assert_no_srcset_on_failed_render(self, html, img):
        """A failed thumbnail must not leave a bare ``1x``/``2x`` token in the page."""
        self.assertNotIn("srcset", img)
        self.assertNotRegex(html, r'srcset="\s*1x')

    def test_missing_source_file_omits_srcset(self):
        """If the source image is gone from disk, both pages still render, without srcset."""
        os.remove(self.item.image.path)

        response = self.client.get(
            reverse("website:news_item_by_slug", kwargs={"slug": self.item.slug})
        )
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self._assert_no_srcset_on_failed_render(
            html, self._header_img(html, "news-item-image")
        )

        response = self.client.get(reverse("website:news_listing"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        cards = [i for i in _imgs(html) if i.get("alt") == "A purple test image."]
        self.assertEqual(len(cards), 1)
        self._assert_no_srcset_on_failed_render(html, cards[0])
