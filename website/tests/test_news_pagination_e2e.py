"""
End-to-end browser tests for the windowed News pager (#1486).

test_news_pagination.py pins the server half (which pages are linked, the
ellipses, the screen-reader text). These tests check what only a browser can:
that the pager never makes the page scroll sideways, from 320px phones to a
1280px desktop; that narrow screens show the compact "Newer / Page N of M /
Older" form with its spaces intact (the list items are flex containers, which
drop bare whitespace between children); and that every control is at least
44 x 44 CSS px.

WHY SKIP-GUARDED: like test_member_e2e.py, this module SKIPS itself when
Playwright or its browser is missing, so ``python manage.py test website``
stays green without them.

To run locally / in CI:
    pip install -r requirements-dev.txt
    python -m playwright install --with-deps chromium
    python manage.py test website.tests.test_news_pagination_e2e \
        --settings=makeabilitylab.settings_test
"""

import os
import unittest
from datetime import date, timedelta

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse

try:
    from playwright.sync_api import sync_playwright
    _PLAYWRIGHT_IMPORT_ERROR = None
except Exception as exc:  # pragma: no cover - environment dependent
    sync_playwright = None
    _PLAYWRIGHT_IMPORT_ERROR = exc

# Playwright's sync API spins up its own subprocess; allow it inside Django's
# test thread.
os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "1")

# 330 items at 12 per page is 28 pages, about what the live site has.
NUM_ITEMS = 330
NUM_PAGES = 28
PAGES = (1, 5, 14, NUM_PAGES)
# The compact form applies at max-width: 768px; 769 is the first wide width.
COMPACT_WIDTHS = (320, 375, 768)
WIDE_WIDTHS = (769, 1280)
MIN_TARGET_PX = 44

# Measures the pager in the page. Visibility uses getClientRects, so
# display: none items (the page numbers and ellipses in compact mode) count as
# hidden.
_MEASURE_JS = """
() => {
  const doc = document.documentElement;
  const shown = el => el.getClientRects().length > 0;
  const nav = document.querySelector('.news-pagination');
  const items = Array.from(nav.querySelectorAll('.pagination > li')).filter(shown);
  const targets = Array.from(nav.querySelectorAll(
      '.pagination > li > a, .news-pagination-current > span')).filter(shown);
  const label = nav.querySelector('.news-pagination-label');
  return {
    scrollWidth: doc.scrollWidth,
    clientWidth: doc.clientWidth,
    visibleItems: items.length,
    visibleNumbers: items.filter(li =>
        li.matches('.news-pagination-page, .news-pagination-ellipsis')).length,
    label: label ? label.innerText.trim() : null,
    targets: targets.map(el => {
      const r = el.getBoundingClientRect();
      return {text: el.innerText.trim(), w: r.width, h: r.height};
    }),
  };
}
"""


@unittest.skipIf(sync_playwright is None,
                 f"Playwright not installed ({_PLAYWRIGHT_IMPORT_ERROR})")
class NewsPaginationE2ETests(StaticLiveServerTestCase):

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
        # The live-server case flushes the DB between tests, so seed per test.
        # bulk_create skips News.save(), so slugs are given explicitly.
        from website.models import News
        start = date(2024, 1, 1)
        News.objects.bulk_create([
            News(title=f"E2E News {i:04d}", slug=f"e2e-news-{i:04d}",
                 date=start - timedelta(days=i), content="<p>x</p>")
            for i in range(NUM_ITEMS)
        ])

    def _measure(self, width, page_number):
        page = self._browser.new_page(viewport={"width": width, "height": 900})
        try:
            page.goto(f"{self.live_server_url}{reverse('website:news_listing')}"
                      f"?page={page_number}")
            page.wait_for_selector(".news-pagination")
            return page.evaluate(_MEASURE_JS)
        finally:
            page.close()

    def _assert_common(self, m, width, page_number):
        where = f"{width}px, page {page_number}"
        self.assertLessEqual(
            m["scrollWidth"], m["clientWidth"],
            f"horizontal scroll at {where}: scrollWidth {m['scrollWidth']}")
        for t in m["targets"]:
            self.assertGreaterEqual(
                round(t["w"], 1), MIN_TARGET_PX,
                f"{t['text']!r} is {t['w']:.1f}px wide at {where}")
            self.assertGreaterEqual(
                round(t["h"], 1), MIN_TARGET_PX,
                f"{t['text']!r} is {t['h']:.1f}px tall at {where}")

    def test_compact_pager_at_narrow_widths(self):
        """Newer / "Page N of M" / Older, no page numbers, no sideways scroll."""
        for width in COMPACT_WIDTHS:
            for n in PAGES:
                with self.subTest(width=width, page=n):
                    m = self._measure(width, n)
                    self._assert_common(m, width, n)
                    self.assertEqual(m["label"], f"Page {n} of {NUM_PAGES}")
                    self.assertEqual(m["visibleNumbers"], 0)
                    expected = 1 + (n > 1) + (n < NUM_PAGES)
                    self.assertEqual(m["visibleItems"], expected)

    def test_windowed_pager_at_wide_widths(self):
        """At most 11 controls, the current item shows just its number."""
        for width in WIDE_WIDTHS:
            for n in PAGES:
                with self.subTest(width=width, page=n):
                    m = self._measure(width, n)
                    self._assert_common(m, width, n)
                    self.assertEqual(m["label"], str(n))
                    self.assertLessEqual(m["visibleItems"], 11)
                    self.assertGreater(m["visibleNumbers"], 0)
