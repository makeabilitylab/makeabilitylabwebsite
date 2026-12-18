"""
Regression test: a hero banner's caption shows even when its Title is blank.

With no Title, the hero shows the banner's project name as the title. The
caption used to be rendered only inside the ``{% if banner.title %}`` branch of
``base.html``, so a caption on an untitled project banner was silently dropped
(the 2026 hero video banners all had blank titles). The assertions match the
visible caption element, because the caption text also appears in the slide's
``aria-label`` when there is no alt text.
"""

from django.urls import reverse

from website.models import Banner
from website.tests.base import DatabaseTestCase


class BannerCaptionTests(DatabaseTestCase):
    """The hero caption renders whenever it is set: under an explicit title, under
    the project's name, or alone when the banner has neither."""

    def setUp(self):
        self.project = self.make_project(name="Caption Project",
                                         short_name="captionproject", is_visible=True)

    def _hero_html(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, url)
        return response.content.decode()

    def test_caption_shown_when_title_blank(self):
        Banner.objects.create(title=None, caption="A caption with no title",
                              landing_page=True, project=self.project)
        for url in (reverse("website:index"),
                    reverse("website:project", args=[self.project.short_name])):
            html = self._hero_html(url)
            self.assertIn('<div class="carousel-caption-title">Caption Project</div>', html, url)
            self.assertIn('<div class="carousel-caption-text">A caption with no title</div>', html, url)

    def test_caption_shown_with_explicit_title(self):
        Banner.objects.create(title="Explicit Title", caption="A caption under a title",
                              landing_page=True, project=self.project)
        html = self._hero_html(reverse("website:index"))
        self.assertIn('<div class="carousel-caption-title">Explicit Title</div>', html)
        self.assertIn('<div class="carousel-caption-text">A caption under a title</div>', html)

    def test_caption_shown_with_no_title_and_no_project(self):
        """A caption shows whenever it is set, even with nothing to title the slide."""
        Banner.objects.create(title=None, caption="A caption on its own",
                              landing_page=True)
        html = self._hero_html(reverse("website:index"))
        self.assertIn('<div class="carousel-caption-text">A caption on its own</div>', html)
        self.assertNotIn('<div class="carousel-caption-title">', html)
