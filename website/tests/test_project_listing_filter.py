"""
Tests for the project gallery's topic filter markup (issue #1474).

The client-side filter (project-listing-filter.js) shows a card when the
clicked button's ``data-filter`` value appears in the card's
``data-project-keywords``. Those keywords used to be space-joined and matched
by substring, so "Design" also matched "Maker/Design Tools", and a short name
containing a space could never be matched reliably. The card now renders a
``|``-joined list that the JS splits and compares whole. These tests pin the
server side of that contract, plus the accessible markup of the redesigned
sidebar.
"""

import html
import re
from datetime import date
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase
from django.urls import reverse

from website.models import ProjectUmbrella
from website.tests.base import DatabaseTestCase


# The model owns the delimiter (ProjectUmbrella.clean_fields() rejects it in short
# names, #1488). KeywordDelimiterAgreementTests pins the JS to it, and
# test_card_lists_each_topic_whole splits the rendered template on it.
KEYWORD_DELIMITER = ProjectUmbrella.SHORT_NAME_DELIMITER

FILTER_JS = (Path(settings.BASE_DIR) / "website" / "static" / "website" / "js"
             / "project-listing-filter.js")


class KeywordDelimiterAgreementTests(SimpleTestCase):
    """The template, these tests and the JS all split topics on one delimiter."""

    def test_js_delimiter_matches(self):
        # Either quote style, any spacing, optional semicolon.
        match = re.search(r"""const\s+KEYWORD_DELIMITER\s*=\s*(['"`])(.*?)\1\s*;?""",
                          FILTER_JS.read_text())
        self.assertIsNotNone(match, "KEYWORD_DELIMITER not found in project-listing-filter.js")
        self.assertEqual(match.group(2), KEYWORD_DELIMITER)


class ProjectListingFilterMarkupTests(DatabaseTestCase):
    """The filter buttons and the cards agree on an exact-match topic format."""

    def setUp(self):
        # Two umbrellas whose names overlap: "Design" is a substring of
        # "Maker/Design Tools", which is what broke the old substring match.
        self.design = ProjectUmbrella.objects.create(
            name="Design", short_name="Design"
        )
        self.maker = ProjectUmbrella.objects.create(
            name="Maker and Design Tools", short_name="Maker/Design Tools"
        )

        self.both = self._make_listed_project("Both Topics", "bothtopics")
        self.both.project_umbrellas.add(self.design, self.maker)

        self.maker_only = self._make_listed_project("Maker Only", "makeronly")
        self.maker_only.project_umbrellas.add(self.maker)

        self.response = self.client.get(reverse("website:projects"))
        self.content = self.response.content.decode()

    def _make_listed_project(self, name, short_name):
        """A visible, active project that renders on the gallery page."""
        project = self.make_project(
            name=name, short_name=short_name, with_thumbnail=True,
            is_visible=True, start_date=date(2020, 1, 1),
        )
        pub = self.make_publication(title=f"Pub for {name}")
        pub.projects.add(project)
        return project

    def _card_keywords(self, project):
        """
        Return the list of topics in the card for ``project``, split exactly
        as the JS does. The card is the last data-project-keywords attribute
        before the project's first link (the thumbnail link opens the card).
        """
        project_href = reverse("website:project", args=[project.short_name])
        link_at = self.content.find(f'href="{project_href}"')
        self.assertNotEqual(link_at, -1, f"No card found for {project.short_name}")
        attrs = re.findall(r'data-project-keywords="([^"]*)"', self.content[:link_at])
        self.assertTrue(attrs, f"No keywords before {project.short_name}'s link")
        attr = attrs[-1]
        raw = html.unescape(attr)
        return raw.split(KEYWORD_DELIMITER) if raw else []

    def _filter_values(self):
        """The data-filter values of the desktop filter buttons."""
        return [html.unescape(v) for v in re.findall(r'data-filter="([^"]*)"', self.content)]

    def _mobile_option_values(self):
        """The non-empty <option value>s of the mobile filter <select>."""
        start = self.content.index('id="filter-mobile-select"')
        end = self.content.index("</select>", start)
        values = re.findall(r'<option value="([^"]*)"', self.content[start:end])
        return [html.unescape(v) for v in values if v]

    def test_card_lists_each_topic_whole(self):
        self.assertEqual(
            sorted(self._card_keywords(self.both)),
            ["Design", "Maker/Design Tools"],
        )

    def test_overlapping_name_does_not_match(self):
        """A card tagged only "Maker/Design Tools" is not in the "Design" topic."""
        keywords = self._card_keywords(self.maker_only)
        self.assertEqual(keywords, ["Maker/Design Tools"])
        self.assertNotIn("Design", keywords)

    def test_no_space_joined_keywords(self):
        """The old format ("Design Maker/Design Tools ") must not come back."""
        self.assertNotRegex(self.content, r'data-project-keywords="[^"]* "')

    def test_filter_buttons_use_same_values_as_cards(self):
        """Each button's data-filter is a value the cards can contain exactly."""
        self.assertCountEqual(self._filter_values(), ["Design", "Maker/Design Tools"])
        card_topics = set(self._card_keywords(self.both)) | set(
            self._card_keywords(self.maker_only)
        )
        self.assertEqual(set(self._filter_values()), card_topics)

    def test_mobile_options_use_same_values_as_buttons(self):
        """The mobile <select> sends the same exact names the buttons do."""
        self.assertCountEqual(self._mobile_option_values(), self._filter_values())

    def test_count_name_is_plural_for_many(self):
        """A topic with two projects reads "2 projects" (plural)."""
        self.assertInHTML(
            '<span class="filter-count">2<span class="sr-only"> projects</span></span>',
            self.content,
        )


class ProjectListingSidebarMarkupTests(DatabaseTestCase):
    """Accessible structure of the redesigned sidebar (#1474, Direction A)."""

    def setUp(self):
        umbrella = ProjectUmbrella.objects.create(
            name="Accessibility", short_name="Accessibility"
        )
        project = self.make_project(
            name="Access Project", short_name="accessproject", with_thumbnail=True, is_visible=True,
            start_date=date(2020, 1, 1),
        )
        project.project_umbrellas.add(umbrella)
        pub = self.make_publication(title="A11y Pub")
        pub.projects.add(project)
        self.content = self.client.get(reverse("website:projects")).content.decode()

    def test_h1_precedes_filter_heading(self):
        """The page h1 comes before the sidebar's h2 in DOM order."""
        h1 = self.content.index("<h1>Projects</h1>")
        filter_h2 = self.content.index('<h2 class="filter-heading">Topics</h2>')
        self.assertLess(h1, filter_h2)

    def test_count_is_in_button_name(self):
        """The count reads as "1 project" inside the button, not via aria-describedby."""
        self.assertInHTML(
            '<span class="filter-count">1<span class="sr-only"> project</span></span>',
            self.content,
        )
        self.assertNotIn("filter-count-1", self.content)

    def test_clear_button_starts_hidden_with_name(self):
        # assertInHTML ignores attribute order and whitespace, so a djlint
        # reformat of the template doesn't break this.
        self.assertInHTML(
            '<button type="button" id="filter-reset-btn" class="filter-reset-btn" '
            'aria-label="Clear filter and show all projects" hidden>Clear</button>',
            self.content,
        )
