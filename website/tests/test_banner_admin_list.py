"""
The banner changelist must give every row a click target to its edit page.

Most banners have no title (hero images carry no text, per
docs/PROJECT_VIDEO_PLAYBOOK.md), so a link on the Title column alone left
untitled rows with only a tiny "-" (or nothing) to click. The Preview
thumbnail is linked as well.
"""

import re

from django.contrib.auth import get_user_model
from django.urls import reverse

from website.models import Banner
from website.tests.base import DatabaseTestCase


class BannerChangelistLinkTests(DatabaseTestCase):

    def setUp(self):
        super().setUp()
        user = get_user_model().objects.create_superuser(username="root", password="pw")
        self.client.force_login(user)

    def test_untitled_banner_preview_links_to_edit_page(self):
        banner = Banner.objects.create(title=None, landing_page=True,
                                       video="banner/videos/clip.mp4")
        response = self.client.get(reverse("admin:website_banner_changelist"))
        self.assertEqual(response.status_code, 200)
        change_url = reverse("admin:website_banner_change", args=[banner.pk])
        cell = re.search(r'<t[hd] class="field-thumbnail">(.*?)</t[hd]>',
                         response.content.decode(), re.S)
        self.assertIsNotNone(cell)
        self.assertIn(f'href="{change_url}"', cell.group(1))
