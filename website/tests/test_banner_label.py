"""
Regression tests for the hero slide's accessible name (#1521).

A banner with no alt text, caption or title used to be announced by screen
readers as "None", because ``striptags`` turns ``None`` into that text.
"""

import re
from html import unescape

from django.urls import reverse

from website.models import Banner
from website.tests.base import DatabaseTestCase


class BannerLabelTests(DatabaseTestCase):

    def _labels(self, **fields):
        """The aria-labels of the slide and its background image, for one banner."""
        # The file is never opened: a failed thumbnail renders as an empty URL.
        Banner.objects.create(landing_page=True, image="banner/missing.jpg", **fields)
        response = self.client.get(reverse("website:index"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        slide = re.search(r'aria-roledescription="slide"\s+aria-label="([^"]*)"', html)
        image = re.search(r'role="img"\s+aria-label="([^"]*)"', html)
        return [unescape(m.group(1)) for m in (slide, image)]

    def test_no_text_at_all_gets_a_generic_label(self):
        self.assertEqual(self._labels(), ["Banner image"] * 2)

    def test_project_name_is_used_before_the_generic_label(self):
        project = self.make_project(name="Label Project", short_name="labelproject",
                                    is_visible=True)
        self.assertEqual(self._labels(project=project), ["Label Project"] * 2)

    def test_order_is_alt_text_then_caption_then_title(self):
        self.assertEqual(self._labels(title="T", caption="C", alt_text="A"), ["A"] * 2)
        Banner.objects.all().delete()
        self.assertEqual(self._labels(title="T", caption="<em>C</em>"), ["C"] * 2)
        Banner.objects.all().delete()
        self.assertEqual(self._labels(title="<em>T</em>"), ["T"] * 2)

    def test_label_is_escaped_once(self):
        self.assertEqual(self._labels(alt_text='Q&A "live"'), ['Q&A "live"'] * 2)
