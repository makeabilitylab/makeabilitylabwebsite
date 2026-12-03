"""
End-to-end browser tests for the Projects page topic filter (#1474).

test_project_listing_filter.py pins the server half of the exact-match
contract (the ``|``-joined ``data-project-keywords``). These tests run the
client half, project-listing-filter.js, in a real browser, so they fail if the
JS goes back to substring matching, splits on the wrong delimiter, or the
mobile ``<select>`` sends a value the cards don't contain. They also check the
one layout promise the sidebar makes: the "Topics" hairline and the "Active
Projects" hairline sit on the same line.

WHY SKIP-GUARDED: like test_member_e2e.py, this module SKIPS itself when
Playwright or its browser is missing, so ``python manage.py test website``
stays green without them.

To run locally / in CI:
    pip install -r requirements-dev.txt
    python -m playwright install --with-deps chromium
    python manage.py test website.tests.test_project_listing_e2e \
        --settings=makeabilitylab.settings_test

Pages are opened with ``reduced_motion="reduce"`` so the filter hides cards
immediately (adds ``.is-hidden``) instead of after its 500 ms fade.
"""

import os
import unittest
from datetime import date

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


@unittest.skipIf(sync_playwright is None,
                 f"Playwright not installed ({_PLAYWRIGHT_IMPORT_ERROR})")
class ProjectListingFilterE2ETests(StaticLiveServerTestCase):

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

    # ---- fixtures -----------------------------------------------------------

    def setUp(self):
        from website.models import ProjectUmbrella
        # "Design" is a substring of "Maker/Design Tools" (the #1474 bug), and
        # "Augmented Reality" has a space, which the old space-joined format
        # could never match.
        design = ProjectUmbrella.objects.create(name="Design", short_name="Design")
        maker = ProjectUmbrella.objects.create(
            name="Maker and Design Tools", short_name="Maker/Design Tools")
        ar = ProjectUmbrella.objects.create(
            name="Augmented Reality", short_name="Augmented Reality")

        self.both = self._make_project("Both Topics", "bothtopics", [design, maker])
        self.maker_only = self._make_project("Maker Only", "makeronly", [maker])
        self.ar_only = self._make_project("AR Only", "aronly", [ar])

    def _make_project(self, name, short_name, umbrellas):
        """A visible, active project with a thumbnail, tagged with ``umbrellas``."""
        from website.models import Project
        from website.tests.factories import image_upload
        project = Project.objects.create(
            name=name, short_name=short_name, is_visible=True,
            start_date=date(2020, 1, 1),
            gallery_image=image_upload(f"{short_name}_thumb.gif"),
        )
        project.project_umbrellas.add(*umbrellas)
        return project

    def _open(self, width, root_font_px=None):
        """
        Open /projects/ at ``width``. ``root_font_px`` stands in for a larger
        browser default font size: it sets the root size from an init script,
        before first layout. (Injecting a <style> after load raced: CI read
        the root at 20px while a rem-sized heading still computed at 13px.)
        """
        page = self._browser.new_page(
            viewport={"width": width, "height": 900}, reduced_motion="reduce")
        if root_font_px is not None:
            page.add_init_script(
                "document.addEventListener('DOMContentLoaded', () => {"
                "  const s = document.createElement('style');"
                f"  s.textContent = 'html {{ font-size: {root_font_px}px !important; }}';"
                "  document.head.appendChild(s);"
                "});")
        page.goto(f"{self.live_server_url}{reverse('website:projects')}")
        page.wait_for_selector(".project-card")
        return page

    def _visible_cards(self, page):
        """short_names of the cards the filter currently shows, sorted."""
        hrefs = page.eval_on_selector_all(
            ".project-card:not(.is-hidden) .project-image a",
            "links => links.map(a => a.getAttribute('href'))",
        )
        return sorted(h.rstrip("/").rsplit("/", 1)[-1] for h in hrefs)

    def _select_mobile_topic(self, page, topic):
        """Pick the mobile <select> option whose visible text names ``topic``."""
        index = page.eval_on_selector(
            "#filter-mobile-select",
            "(sel, topic) => Array.from(sel.options).findIndex("
            "  o => o.textContent.trim().startsWith(topic + ' ('))",
            topic,
        )
        self.assertNotEqual(index, -1, f"No mobile option for {topic!r}")
        page.select_option("#filter-mobile-select", index=index)

    # ---- desktop buttons ----------------------------------------------------

    def test_design_does_not_match_maker_design_tools(self):
        """Clicking "Design" shows only cards tagged exactly "Design" (#1474)."""
        page = self._open(1280)
        try:
            page.click('.filter-btn[data-filter="Design"]')
            self.assertEqual(self._visible_cards(page), ["bothtopics"])
        finally:
            page.close()

    def test_multi_topic_card_matches_each_of_its_topics(self):
        """A card with two topics shows under either one (delimiter split)."""
        page = self._open(1280)
        try:
            page.click('.filter-btn[data-filter="Maker/Design Tools"]')
            self.assertEqual(self._visible_cards(page), ["bothtopics", "makeronly"])
        finally:
            page.close()

    def test_topic_with_space_matches(self):
        page = self._open(1280)
        try:
            page.click('.filter-btn[data-filter="Augmented Reality"]')
            self.assertEqual(self._visible_cards(page), ["aronly"])
        finally:
            page.close()

    def test_clear_shows_all_and_hides_itself(self):
        page = self._open(1280)
        try:
            clear = page.locator("#filter-reset-btn")
            self.assertFalse(clear.is_visible())
            page.click('.filter-btn[data-filter="Design"]')
            self.assertTrue(clear.is_visible())
            clear.click()
            self.assertEqual(self._visible_cards(page),
                             ["aronly", "bothtopics", "makeronly"])
            self.assertFalse(clear.is_visible())
        finally:
            page.close()

    # ---- mobile <select> ----------------------------------------------------

    def test_mobile_select_matches_exactly(self):
        """The mobile <select> filters with the same exact match as the buttons."""
        page = self._open(400)
        try:
            self._select_mobile_topic(page, "Design")
            self.assertEqual(self._visible_cards(page), ["bothtopics"])
            self._select_mobile_topic(page, "Maker/Design Tools")
            self.assertEqual(self._visible_cards(page), ["bothtopics", "makeronly"])
            page.select_option("#filter-mobile-select", value="")
            self.assertEqual(self._visible_cards(page),
                             ["aronly", "bothtopics", "makeronly"])
        finally:
            page.close()

    # ---- layout -------------------------------------------------------------

    def test_topics_and_active_projects_hairlines_align(self):
        """
        The "Topics" rule and the "Active Projects" rule are one line at
        desktop widths: both boxes (each ending in its border-bottom) end at
        the same y. A heading-anchor line box taller than the heading's line
        pushed the right one about 2 px lower (#1476 review).
        """
        for width in (1024, 1280):
            page = self._open(width)
            try:
                page.evaluate("document.fonts.ready")
                delta = page.evaluate(
                    "document.querySelector('#active-projects-heading')"
                    ".getBoundingClientRect().bottom - "
                    "document.querySelector('.filter-head')"
                    ".getBoundingClientRect().bottom"
                )
                self.assertAlmostEqual(delta, 0, delta=0.5,
                                       msg=f"hairlines {delta:.2f}px apart at {width}px")
            finally:
                page.close()

    def test_hairlines_align_and_text_scales_with_larger_default_font(self):
        """
        With a 20 px browser default font (base.css sets html to 100%), the
        sidebar's sizes scale with it: the labels' line-height keeps its
        ratio to their font size instead of staying a fixed 20 px, and the
        two hairlines still meet (#1476 review, hard-coded px nit).
        """
        page = self._open(1280, root_font_px=20)
        try:
            page.evaluate("document.fonts.ready")
            self.assertEqual(page.evaluate(
                "getComputedStyle(document.documentElement).fontSize"), "20px")
            btn = page.evaluate(
                "(() => { const s = getComputedStyle("
                "document.querySelector('.filter-btn'));"
                " return [parseFloat(s.fontSize), parseFloat(s.lineHeight)]; })()"
            )
            font_size, line_height = btn
            self.assertAlmostEqual(line_height / font_size, 20 / 14, delta=0.02,
                                   msg=f"label line-height {line_height}px on "
                                       f"{font_size}px text")
            heading_font = page.evaluate(
                "parseFloat(getComputedStyle("
                "document.querySelector('.filter-heading')).fontSize)")
            self.assertAlmostEqual(heading_font, 13 * 20 / 16, delta=0.1)
            # The count and "Clear" (hidden, but still styled) use the same
            # 13px-at-16 size and must scale too.
            for selector in (".filter-count", "#filter-reset-btn"):
                size = page.evaluate(
                    "sel => parseFloat(getComputedStyle("
                    "document.querySelector(sel)).fontSize)", selector)
                self.assertAlmostEqual(size, 13 * 20 / 16, delta=0.1,
                                       msg=f"{selector} font-size {size}px")
            clear_lh = page.evaluate(
                "parseFloat(getComputedStyle("
                "document.querySelector('#filter-reset-btn')).lineHeight)")
            self.assertAlmostEqual(clear_lh, 22 * 20 / 16, delta=0.1,
                                   msg=f"Clear line-height {clear_lh}px")
            delta = page.evaluate(
                "document.querySelector('#active-projects-heading')"
                ".getBoundingClientRect().bottom - "
                "document.querySelector('.filter-head')"
                ".getBoundingClientRect().bottom"
            )
            self.assertAlmostEqual(delta, 0, delta=0.5,
                                   msg=f"hairlines {delta:.2f}px apart")
        finally:
            page.close()

    # ---- live region --------------------------------------------------------

    def _live_region_text(self, page):
        """Wait for the delayed announcement, then return it."""
        page.wait_for_function(
            "document.getElementById('filter-live-region').textContent.trim() !== ''")
        return page.eval_on_selector("#filter-live-region",
                                     "el => el.textContent.trim()")

    def test_announcement_points_to_clear_on_desktop(self):
        """
        "Clear" sits before the topic list, so a keyboard user deep in the
        list would not otherwise know it appeared; the announcement says so.
        """
        page = self._open(1280)
        try:
            page.click('.filter-btn[data-filter="Design"]')
            text = self._live_region_text(page)
            self.assertIn("Filtered by Design. Showing 1 project.", text)
            self.assertIn("Clear", text)
        finally:
            page.close()

    def test_announcement_does_not_mention_hidden_clear_on_mobile(self):
        """The mobile layout has no "Clear" button, so don't point to one."""
        page = self._open(400)
        try:
            self._select_mobile_topic(page, "Design")
            text = self._live_region_text(page)
            self.assertIn("Filtered by Design.", text)
            self.assertNotIn("Clear", text)
        finally:
            page.close()

    def test_live_region_is_rendered_at_mobile_and_desktop_widths(self):
        """
        Screen readers ignore a live region inside a display: none ancestor,
        so it must not live in the sidebar column that is hidden below 992px
        (#1476 review 2, G1); otherwise mobile <select> changes go unannounced.
        """
        for width in (400, 1280):
            page = self._open(width)
            try:
                rendered = page.eval_on_selector(
                    "#filter-live-region",
                    "el => el.checkVisibility() && el.getClientRects().length > 0")
                self.assertTrue(rendered, f"live region not rendered at {width}px")
            finally:
                page.close()

    def test_quick_clear_is_not_overwritten_by_stale_announcement(self):
        """
        The topic announcement is delayed ~550 ms for the fade. Clearing before
        it fires must leave "Filter cleared", not "Filtered by Design"
        (#1476 review 2, F4).
        """
        page = self._open(1280)
        try:
            page.click('.filter-btn[data-filter="Design"]')
            page.click("#filter-reset-btn")
            page.wait_for_timeout(900)
            text = page.eval_on_selector("#filter-live-region",
                                         "el => el.textContent.trim()")
            self.assertTrue(text.startswith("Filter cleared."), text)
        finally:
            page.close()
