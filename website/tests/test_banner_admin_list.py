"""
The banner changelist must give every row a click target to its edit page.

Most banners have no title (hero images carry no text, per
docs/PROJECT_VIDEO_PLAYBOOK.md), so a link on the Title column alone left
untitled rows with only a tiny "-" (or nothing) to click. The Preview
thumbnail is linked as well.

Because the thumbnail is now the content of a link (and the first linked
column, so Django renders it as the row's ``<th>``), it must have an
accessible name: an image thumbnail gets a non-empty ``alt``, and the
video-only indicator keeps visible text.
"""

import re
import shutil
import tempfile
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from PIL import Image

from website.models import Banner
from website.tests.base import DatabaseTestCase


def _png(name="banner.png"):
    buffer = BytesIO()
    Image.new("RGB", (1600, 500), (90, 9, 121)).save(buffer, format="PNG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/png")


class BannerChangelistLinkTests(DatabaseTestCase):

    def setUp(self):
        super().setUp()
        media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media_root, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=media_root)
        override.enable()
        self.addCleanup(override.disable)
        user = get_user_model().objects.create_superuser(username="root", password="pw")
        self.client.force_login(user)

    def _thumbnail_cell(self, banner):
        """The Preview cell of ``banner``'s row in the changelist."""
        response = self.client.get(reverse("admin:website_banner_changelist"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        rows = re.findall(r"<tr[ >].*?</tr>", html, re.S)
        row = next((r for r in rows
                    if f'name="_selected_action" value="{banner.pk}"' in r), None)
        self.assertIsNotNone(row, f"no changelist row for banner {banner.pk}")
        cell = re.search(r'<t[hd] class="field-thumbnail">(.*?)</t[hd]>', row, re.S)
        self.assertIsNotNone(cell)
        return cell.group(1)

    def _linked_img_alt(self, banner):
        cell = self._thumbnail_cell(banner)
        change_url = reverse("admin:website_banner_change", args=[banner.pk])
        self.assertIn(f'href="{change_url}"', cell)
        alt = re.search(r'<img [^>]*alt="([^"]*)"', cell)
        self.assertIsNotNone(alt, cell)
        return alt.group(1)

    def test_untitled_banner_preview_links_to_edit_page(self):
        banner = Banner.objects.create(title=None, landing_page=True,
                                       video="banner/videos/clip.mp4")
        cell = self._thumbnail_cell(banner)
        change_url = reverse("admin:website_banner_change", args=[banner.pk])
        self.assertIn(f'href="{change_url}"', cell)
        # The link's accessible name is the visible "video" text.
        self.assertIn("video", re.sub(r"<[^>]+>", "", cell))

    def test_image_thumbnail_alt_uses_alt_text(self):
        project = self.make_project(name="Alt Project", short_name="altproject")
        banner = Banner.objects.create(title=None, image=_png(), project=project,
                                       alt_text="People <testing> a ramp")
        self.assertEqual(self._linked_img_alt(banner), "People &lt;testing&gt; a ramp")

    def test_image_thumbnail_alt_falls_back_to_project_name(self):
        project = self.make_project(name="Alt Project", short_name="altproject")
        banner = Banner.objects.create(title=None, image=_png(), project=project)
        self.assertEqual(self._linked_img_alt(banner), "Alt Project")

    def test_image_thumbnail_alt_falls_back_to_banner_id(self):
        banner = Banner.objects.create(title=None, image=_png(), alt_text="  ")
        self.assertEqual(self._linked_img_alt(banner), f"Banner {banner.pk}")
