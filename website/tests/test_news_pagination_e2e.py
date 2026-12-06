"""
End-to-end browser tests for the windowed News pager (#1486).

test_news_pagination.py pins the server half (which pages are linked, the
ellipses, the screen-reader text). These tests check what only a browser can:
that the pager never makes the page scroll sideways, from 320px phones to a
1280px desktop; that narrow screens show the compact "Newer / Page N of M /
Older" form with its spaces intact (the list items are flex containers, which
drop bare whitespace between children); and that every control is at least
44 x 44 CSS px.

The Playwright lifecycle (and the skip when Playwright or Chromium is
missing) comes from the shared base in e2e_base.py
(``PlaywrightLiveServerTestCase``).

To run locally / in CI:
    pip install -r requirements-dev.txt
    python -m playwright install --with-deps chromium
    python manage.py test website.tests.test_news_pagination_e2e \
        --settings=makeabilitylab.settings_test
"""

from datetime import date, timedelta

from django.urls import reverse

from website.tests.e2e_base import PlaywrightLiveServerTestCase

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
      const visible = el.querySelector('.news-pagination-label') || el;
      return {text: visible.innerText.trim(), w: r.width, h: r.height};
    }),
    // Horizontal space between consecutive visible controls, left to right.
    gaps: targets.slice(1).map((el, i) =>
        el.getBoundingClientRect().left - targets[i].getBoundingClientRect().right),
  };
}
"""

# Compact-layout geometry: where Newer, the label and Older sit inside the
# pager list, and the current item's computed background.
_COMPACT_GEOMETRY_JS = """
() => {
  const nav = document.querySelector('.news-pagination');
  const box = el => el ? el.getBoundingClientRect() : null;
  const pick = r => r && {left: r.left, right: r.right, center: (r.left + r.right) / 2};
  const current = nav.querySelector('.news-pagination-current > span');
  return {
    nav: pick(box(nav)),
    newer: pick(box(nav.querySelector('.news-pagination-prev > a'))),
    current: pick(box(current)),
    label: pick(box(nav.querySelector('.news-pagination-label'))),
    older: pick(box(nav.querySelector('.news-pagination-next > a'))),
    currentBackground: getComputedStyle(current).backgroundColor,
    currentBorder: getComputedStyle(current).borderTopColor,
    currentTextAlign: getComputedStyle(current).textAlign,
  };
}
"""

# Page scroll width and how many rows the visible pager items occupy.
_ROWS_JS = """
() => {
  const doc = document.documentElement;
  const items = Array.from(document.querySelectorAll('.news-pagination .pagination > li'))
      .filter(el => el.getClientRects().length > 0);
  const tops = new Set(items.map(el => Math.round(el.getBoundingClientRect().top)));
  return {scrollWidth: doc.scrollWidth, clientWidth: doc.clientWidth, rows: tops.size};
}
"""


class NewsPaginationE2ETests(PlaywrightLiveServerTestCase):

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

    def _measure(self, width, page_number, script=_MEASURE_JS, root_font_px=None):
        """
        Open ``?page=page_number`` at ``width`` and run ``script``.
        ``root_font_px`` stands in for a larger browser default font size, set
        before first layout (the approach test_project_listing_e2e uses).
        """
        page = self._browser.new_page(viewport={"width": width, "height": 900})
        try:
            if root_font_px is not None:
                page.add_init_script(
                    "document.addEventListener('DOMContentLoaded', () => {"
                    "  const s = document.createElement('style');"
                    f"  s.textContent = 'html {{ font-size: {root_font_px}px !important; }}';"
                    "  document.head.appendChild(s);"
                    "});")
            page.goto(f"{self.live_server_url}{reverse('website:news_listing')}"
                      f"?page={page_number}")
            page.wait_for_selector(".news-pagination")
            return page.evaluate(script)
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
                    # Bootstrap 3 pulls each box 1px left; the reset keeps
                    # the full 4px gap (--space-1) between boxes.
                    for gap in m["gaps"]:
                        self.assertGreaterEqual(round(gap, 1), 4, m["gaps"])

    def test_compact_layout_pins_newer_left_label_centre_older_right(self):
        """
        The compact grid puts Newer at the left edge, the label in the centre
        and Older at the right edge, on every page, so Older does not move on
        page 1 where Newer is absent. The current page reads as plain text.
        """
        for width in (320, 768):
            for n in PAGES:
                with self.subTest(width=width, page=n):
                    g = self._measure(width, n, script=_COMPACT_GEOMETRY_JS)
                    nav = g["nav"]
                    self.assertAlmostEqual(g["current"]["center"], nav["center"], delta=1)
                    # Newer and Older keep their own width (justify-self)
                    # rather than stretching across their grid column.
                    if n > 1:
                        self.assertAlmostEqual(g["newer"]["left"], nav["left"], delta=1)
                        self.assertLess(g["newer"]["right"] - g["newer"]["left"], 80)
                    if n < NUM_PAGES:
                        self.assertAlmostEqual(g["older"]["right"], nav["right"], delta=1)
                        self.assertLess(g["older"]["right"] - g["older"]["left"], 80)
                    self.assertEqual(g["currentBackground"], "rgba(0, 0, 0, 0)")
                    self.assertEqual(g["currentBorder"], "rgba(0, 0, 0, 0)")
                    self.assertEqual(g["currentTextAlign"], "center")

    def test_compact_pager_does_not_overlap_with_larger_text(self):
        """
        With a larger browser default font (rem sizes grow), Newer, the label
        and Older still sit side by side: the label wraps rather than sliding
        under the links (#1504 review 1, finding 1).
        """
        # Not checked: very large text on narrow screens, where the single
        # row cannot fit. On middle pages the label still overlaps Older at
        # a 30px root font up to about 330px wide, at 32px up to about 350px
        # (at 320px: Newer 130px + Older 116px + two 24px gaps is 294px
        # against a 290px pager), and at 40px up to about 430px. Only the
        # 32px/320px middle-page cell of the grid below falls in that band.
        # Accepted as is (Jon, 2026-12-06): no stacked layout for that band.
        cases = [(f, w, n) for f in (20, 24, 32) for w in (320, 375)
                 for n in (1, 14, NUM_PAGES)
                 if not (f == 32 and w == 320 and 1 < n < NUM_PAGES)]
        for root_font_px, width, n in cases:
            with self.subTest(font=root_font_px, width=width, page=n):
                g = self._measure(width, n, script=_COMPACT_GEOMETRY_JS,
                                  root_font_px=root_font_px)
                boxes = [b for b in (g["newer"], g["current"], g["older"]) if b]
                for left, right in zip(boxes, boxes[1:]):
                    self.assertLessEqual(left["right"], right["left"] + 0.5, g)
                if g["newer"]:
                    self.assertGreaterEqual(g["label"]["left"] + 0.5, g["newer"]["right"], g)
                if g["older"]:
                    self.assertLessEqual(g["label"]["right"], g["older"]["left"] + 0.5, g)
                # And everything stays inside the pager: no control pushed
                # off-screen or making the page scroll sideways.
                nav = g["nav"]
                for b in boxes + [g["label"]]:
                    self.assertGreaterEqual(b["left"] + 0.5, nav["left"], g)
                    self.assertLessEqual(b["right"], nav["right"] + 0.5, g)

    def test_windowed_pager_wraps_with_larger_text(self):
        """
        Just above the compact breakpoint, a larger default font makes the
        windowed row wider than the container. ``flex-wrap: wrap`` on the
        list then moves controls onto a second row instead of making the page
        scroll sideways. Without that rule, these cases scroll (scrollWidth
        770 at 24px/769px, 896 to 1007 at 32px from 769 to 992px).
        """
        cases = [(24, 769), (24, 800), (32, 769), (32, 900), (32, 992)]
        middle_page = 14
        for root_font_px, width in cases:
            with self.subTest(font=root_font_px, width=width):
                m = self._measure(width, middle_page, script=_ROWS_JS,
                                  root_font_px=root_font_px)
                self.assertLessEqual(
                    m["scrollWidth"], m["clientWidth"],
                    f"horizontal scroll: scrollWidth {m['scrollWidth']}")
                # Guards the test itself: if the row stops wrapping here (a
                # smaller font scale, fewer controls), these cases no longer
                # exercise flex-wrap and need larger fonts or narrower widths.
                self.assertGreater(m["rows"], 1, m)
