"""
Server-side tests for the windowed News pager (#1486).

Before #1486 the News listing linked every page (``paginator.page_range``), so
with a few hundred posts the pager was 30 boxes wide and scrolled sideways on
every screen. It now renders Django's elided range (first page, current page
plus or minus two, last page, with ellipses between), and on narrow screens the
CSS collapses it to "Newer / Page N of M / Older".

These tests pin the rendered HTML. The browser half (no horizontal scroll at
320 to 1280px, 44px targets, the visible "Page N of M" text) is in
test_news_pagination_e2e.py.

Some tests here are pins of behaviour that predates #1486 (the ``?page=``
fallbacks, the landmark, the query count); they pass before and after.
"""

import re
from datetime import date, timedelta

from django.test import TestCase
from django.urls import reverse

from website.models import News

# Mirrors website.views.news_listing.NEWS_ITEMS_PER_PAGE. Kept as a literal so
# this module imports on the pre-#1486 code too (failing-first evidence).
PER_PAGE = 12


def seed_news(num_pages):
    """
    Create exactly enough News rows for ``num_pages`` pages (the last page holds
    one item). ``bulk_create`` skips News.save(), so slugs are given explicitly;
    dates are distinct so the listing order is deterministic.
    """
    total = PER_PAGE * (num_pages - 1) + 1
    start = date(2024, 1, 1)
    News.objects.bulk_create([
        News(title=f"Pager News {i:04d}", slug=f"pager-news-{i:04d}",
             date=start - timedelta(days=i), content="<p>x</p>")
        for i in range(total)
    ])


_NAV_RE = re.compile(
    r'<nav class="news-pagination"[^>]*>.*?</nav>', re.DOTALL)
_LI_RE = re.compile(r'<li\b([^>]*)>(.*?)</li>', re.DOTALL)


class _PagerMixin:
    """Helpers that fetch a listing page and pull the pager out of it."""

    def get_page(self, query=""):
        url = reverse("website:news_listing") + query
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, url)
        return response

    def pager(self, response):
        """The pager's ``<nav>`` markup, or None if the page has no pager."""
        match = _NAV_RE.search(response.content.decode())
        return match.group(0) if match else None

    def items(self, nav):
        """The pager's ``<li>`` elements as (attrs, inner_html) pairs."""
        return _LI_RE.findall(nav)

    def page_links(self, nav):
        """Page numbers linked from the pager (Newer/Older included)."""
        return [int(n) for n in re.findall(r'href="\?page=(\d+)"', nav)]

    def numbered_items(self, nav):
        """``<li>``s that are not the Newer/Older links."""
        return [(a, h) for a, h in self.items(nav)
                if "Newer" not in h and "Older" not in h]

    def ellipses(self, nav):
        return [(a, h) for a, h in self.items(nav) if "…" in h]


class NewsPagerWindowTests(_PagerMixin, TestCase):
    """40 pages: the case the issue describes, scaled up."""

    @classmethod
    def setUpTestData(cls):
        seed_news(40)

    # ---- fail on master, pass after ---------------------------------------

    def test_middle_page_is_bounded(self):
        nav = self.pager(self.get_page("?page=20"))
        self.assertLessEqual(len(self.numbered_items(nav)), 9)
        self.assertLessEqual(len(self.items(nav)), 11)

    def test_middle_page_window(self):
        nav = self.pager(self.get_page("?page=20"))
        links = self.page_links(nav)
        for n in (1, 18, 19, 21, 22, 40):
            self.assertIn(n, links, f"page {n} should be linked from page 20")
        for n in (10, 17, 23, 30):
            self.assertNotIn(n, links, f"page {n} should be elided from page 20")

    def test_middle_page_has_two_hidden_ellipses(self):
        nav = self.pager(self.get_page("?page=20"))
        ellipses = self.ellipses(nav)
        self.assertEqual(len(ellipses), 2)
        for attrs, inner in ellipses:
            self.assertIn('aria-hidden="true"', attrs)
            self.assertNotIn("<a", inner)

    def test_first_page(self):
        nav = self.pager(self.get_page(""))
        self.assertLessEqual(len(self.items(nav)), 11)
        self.assertEqual(len(self.ellipses(nav)), 1)
        self.assertNotIn("Newer", nav)
        self.assertIn("Older", nav)
        self.assertIn(40, self.page_links(nav))

    def test_last_page(self):
        nav = self.pager(self.get_page("?page=40"))
        self.assertLessEqual(len(self.items(nav)), 11)
        self.assertEqual(len(self.ellipses(nav)), 1)
        self.assertIn("Newer", nav)
        self.assertNotIn("Older", nav)
        self.assertIn(1, self.page_links(nav))

    def test_newer_and_older_links(self):
        """Newer and Older keep their targets and accessible names."""
        nav = self.pager(self.get_page("?page=20"))
        self.assertRegex(
            nav, r'<a href="\?page=19"\s+aria-label="Go to newer news \(page 19\)">Newer</a>')
        self.assertRegex(
            nav, r'<a href="\?page=21"\s+aria-label="Go to older news \(page 21\)">Older</a>')

    def test_current_item_names_page_and_total(self):
        nav = self.pager(self.get_page("?page=20"))
        current = [h for a, h in self.items(nav) if 'aria-current="page"' in h]
        self.assertEqual(len(current), 1)
        html = current[0]
        self.assertRegex(html, r'<span class="sr-only">Page 20 of 40</span>')
        self.assertRegex(
            html, r'<span class="news-pagination-label" aria-hidden="true">')
        self.assertNotIn("(current page)", html)

    # ---- pins: pass before and after --------------------------------------

    def test_bad_page_parameters_fall_back(self):
        for query in ("?page=abc", "?page=", "?page=2.0"):
            response = self.get_page(query)
            self.assertEqual(response.context["news"].number, 1, query)
        for query in ("?page=999", "?page=0", "?page=-3"):
            response = self.get_page(query)
            self.assertEqual(response.context["news"].number, 40, query)
        response = self.get_page("?page=2&page=3")
        self.assertEqual(response.context["news"].number, 3)

    def test_landmark_and_single_current(self):
        response = self.get_page("?page=7")
        nav = self.pager(response)
        self.assertIn('aria-label="News pagination"', nav)
        self.assertEqual(response.content.decode().count('aria-current="page"'), 1)

    def test_query_count(self):
        # Read off master before the view change: the elided range reuses the
        # paginator's cached count, so it must not add a query.
        url = reverse("website:news_listing") + "?page=20"
        with self.assertNumQueries(3):
            self.client.get(url)


class NewsPagerSevenPagesTests(_PagerMixin, TestCase):
    """7 pages is the smallest count Django elides with these settings."""

    @classmethod
    def setUpTestData(cls):
        seed_news(7)

    def test_first_page_elides(self):
        nav = self.pager(self.get_page(""))
        numbers = [int(n) for n in re.findall(r'aria-label="Go to page (\d+)"', nav)]
        self.assertEqual(numbers, [2, 3, 7])
        self.assertEqual(len(self.ellipses(nav)), 1)


class NewsPagerSixPagesTests(_PagerMixin, TestCase):
    """6 pages or fewer are listed in full."""

    @classmethod
    def setUpTestData(cls):
        seed_news(6)

    def test_all_pages_listed(self):
        nav = self.pager(self.get_page("?page=3"))
        self.assertEqual(sorted(set(self.page_links(nav))), [1, 2, 4, 5, 6])
        self.assertEqual(self.ellipses(nav), [])


class NewsPagerSinglePageTests(_PagerMixin, TestCase):
    """One page of news renders no pager at all."""

    def test_no_pager(self):
        News.objects.bulk_create([
            News(title=f"Solo {i}", slug=f"solo-{i}", date=date(2024, 1, i + 1),
                 content="<p>x</p>")
            for i in range(PER_PAGE)
        ])
        self.assertIsNone(self.pager(self.get_page("")))


class SeedDemoNewsPagerTests(_PagerMixin, TestCase):
    """
    seed_demo_news makes exactly enough items for the pager states that
    .pa11yci.ci.json scans (#1504 review 1, finding 4). ``get_page`` falls back
    silently to the last page, so a drift in the seed count or the page size
    would otherwise make CI's Pa11y scan a different pager without failing.
    """

    def test_seed_matches_pa11y_ci_urls(self):
        import io
        import json
        from pathlib import Path

        from django.conf import settings
        from django.core.management import call_command

        call_command("seed_demo_news", stdout=io.StringIO())
        config = json.loads(
            (Path(settings.BASE_DIR) / ".pa11yci.ci.json").read_text())
        news_pages = sorted(
            int(u.rsplit("=", 1)[1]) for u in config["urls"]
            if "/news/?page=" in u)
        self.assertEqual(news_pages, [6, 11])

        middle = self.get_page("?page=6")
        self.assertEqual(middle.context["news"].number, 6)
        self.assertEqual(len(self.ellipses(self.pager(middle))), 2)

        last = self.get_page("?page=11")
        self.assertEqual(last.context["news"].number, 11)
        self.assertEqual(last.context["news"].paginator.num_pages, 11)
