"""Real PDF rendering through ImageMagick + Ghostscript (#1460).

The rest of the suite builds artifacts from a stub PDF (``%PDF-1.4 test`` in
``factories.py``) that cannot render, and ``generate_thumbnail_for_pdf`` logs a
render failure and returns ``None`` rather than raising. So until this module,
a Docker image whose ImageMagick, Ghostscript or ImageMagick policy was broken
passed every test while every new publication, talk and poster silently got no
thumbnail. This matters most when the base image changes (a Debian point
release, the planned ImageMagick 7 move), which is exactly when these
libraries change underneath us.

These tests render a small, real two-page PDF built in memory and check the
pixels: page 1 is black on its top half and white below, page 2 is all black.
A blank, missing or wrong-page thumbnail fails. They need the same system
setup as production: ImageMagick 6, Ghostscript, and ``imagemagick-policy.xml``
installed as the ImageMagick policy (the Dockerfile and the CI ``test`` job both
do this). They deliberately do not skip when those are missing.

Run (inside the container):
    python manage.py test website.tests.test_pdf_render --settings=makeabilitylab.settings_test
"""

import os
import shutil
import tempfile
from unittest.mock import MagicMock

from django.core.files.storage import FileSystemStorage
from django.test import SimpleTestCase, override_settings
from PIL import Image, ImageStat

from website.utils.fileutils import generate_thumbnail_for_pdf, get_pdf_page_count

# US Letter in PDF points (1/72 inch).
PAGE_W, PAGE_H = 612, 792


def build_pdf(page_streams):
    """Return the bytes of a minimal, valid PDF with one page per content stream.

    Each entry of ``page_streams`` is a PDF content stream (bytes) drawn on a
    US Letter page. Built by hand, with a correct xref table, so the test needs
    no PDF-writing dependency.

    Example:
        >>> pdf = build_pdf([b"0 0 0 rg 0 396 612 396 re f"])  # top half black
        >>> pdf.startswith(b"%PDF-1.4")
        True
    """
    n = len(page_streams)
    # Object numbers: 1 catalog, 2 pages, then (page, contents) pairs.
    page_ids = [3 + 2 * i for i in range(n)]
    objects = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % p for p in page_ids)
           + b"] /Count %d >>" % n,
    }
    for page_id, stream in zip(page_ids, page_streams):
        objects[page_id] = (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] "
                            b"/Contents %d 0 R /Resources << >> >>" % (PAGE_W, PAGE_H, page_id + 1))
        objects[page_id + 1] = b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = {}
    for num in sorted(objects):
        offsets[num] = len(out)
        out += b"%d 0 obj\n" % num + objects[num] + b"\nendobj\n"
    xref_at = len(out)
    size = max(objects) + 1
    out += b"xref\n0 %d\n0000000000 65535 f \n" % size
    for num in range(1, size):
        out += b"%010d 00000 n \n" % offsets[num]
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (size, xref_at)
    return bytes(out)


TOP_HALF_BLACK = b"0 0 0 rg 0 %d %d %d re f" % (PAGE_H // 2, PAGE_W, PAGE_H // 2)
ALL_BLACK = b"0 0 0 rg 0 0 %d %d re f" % (PAGE_W, PAGE_H)


class _FakePdfField:
    """Stand-in for a FieldFile: the ``.name``, ``.path`` and ``.storage`` the
    helpers read, with storage rooted at the file's directory."""

    def __init__(self, path):
        self.path = path
        self.name = os.path.basename(path)
        self.storage = FileSystemStorage(location=os.path.dirname(path))


class PdfThumbnailRenderTests(SimpleTestCase):
    """generate_thumbnail_for_pdf must produce a real image of page 1."""

    def setUp(self):
        self.media_root = tempfile.mkdtemp(prefix="pdf-render-")
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.media_root)
        override.enable()
        self.addCleanup(override.disable)

    def _write(self, name, data):
        path = os.path.join(self.media_root, name)
        with open(path, "wb") as f:
            f.write(data)
        return _FakePdfField(path)

    def test_renders_first_page_pixels(self):
        pdf = self._write("Two_Page_Test.pdf", build_pdf([TOP_HALF_BLACK, ALL_BLACK]))
        thumb_field = MagicMock()

        out = generate_thumbnail_for_pdf(pdf, thumb_field, "talks/images")

        self.assertIsNotNone(out, "ImageMagick/Ghostscript failed to render a valid PDF")
        self.assertTrue(os.path.isfile(out))
        self.assertEqual(thumb_field.name, os.path.join("talks/images", "Two_Page_Test.jpg"))
        with Image.open(out) as img:
            self.assertEqual(img.format, "JPEG")
            # The first DPI tried is 144, i.e. 2x the 72 dpi PDF point size.
            self.assertEqual(img.size, (PAGE_W * 2, PAGE_H * 2))
            gray = img.convert("L")
            w, h = gray.size
            top = ImageStat.Stat(gray.crop((0, 0, w, h // 2 - 4))).mean[0]
            bottom = ImageStat.Stat(gray.crop((0, h // 2 + 4, w, h))).mean[0]
        # Page 1's top half is black and its bottom half white. A blank render,
        # an unremoved alpha channel (black background) or page 2 (all black)
        # would each break one of these.
        self.assertLess(top, 30, f"top half should be black, mean gray {top:.1f}")
        self.assertGreater(bottom, 225, f"bottom half should be white, mean gray {bottom:.1f}")

    def test_unique_name_when_thumbnail_exists(self):
        pdf = self._write("Dup.pdf", build_pdf([TOP_HALF_BLACK]))
        first = generate_thumbnail_for_pdf(pdf, MagicMock(), "posters/images")
        second = generate_thumbnail_for_pdf(pdf, MagicMock(), "posters/images")
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertNotEqual(first, second)
        self.assertTrue(os.path.isfile(first) and os.path.isfile(second))

    def test_unrenderable_pdf_returns_none(self):
        """Documents today's contract: a broken PDF logs and returns None."""
        pdf = self._write("Stub.pdf", b"%PDF-1.4 test")
        thumb_field = MagicMock(name="thumb")
        thumb_field.name = "unchanged"
        with self.assertLogs("website.utils.fileutils", level="ERROR"):
            self.assertIsNone(generate_thumbnail_for_pdf(pdf, thumb_field, "talks/images"))
        self.assertEqual(thumb_field.name, "unchanged")

    def test_rejects_non_pdf(self):
        with self.assertRaises(ValueError):
            generate_thumbnail_for_pdf(_FakePdfField("/tmp/x.png"), MagicMock(), "talks/images")


class PdfPageCountTests(SimpleTestCase):
    """get_pdf_page_count reads a real PDF's page tree with pypdf."""

    def test_counts_pages_of_real_pdf(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "Three.pdf")
            with open(path, "wb") as f:
                f.write(build_pdf([TOP_HALF_BLACK, ALL_BLACK, TOP_HALF_BLACK]))
            self.assertEqual(get_pdf_page_count(_FakePdfField(path)), 3)
