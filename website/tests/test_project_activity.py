"""
Tests for the derived Active/Past project status (#1473).

A project is *past* when:

1. it has an explicit ``end_date`` that is before today (an editor's date always
   wins: a future ``end_date`` keeps a project active even if it's dormant), or
2. it has no ``end_date``, ``keep_active`` is off, and its last activity is more
   than ``INACTIVE_AFTER_DAYS`` (365) days ago.

"Last activity" is the newest publication / talk / poster / video / tagged news
item date, or ``start_date`` (the grace period for new projects). A project with
no signal at all stays active.

The status is computed, never written: ``has_ended()`` keeps meaning "explicit
end_date has passed" so ProjectRole auto-closing doesn't fire on inactivity.
"""

import datetime
from datetime import timedelta
from unittest import mock

from django.urls import reverse
from django.utils import timezone

from website.models import Project, ProjectRole
from website.models.project import INACTIVE_AFTER_DAYS
from website.tests.base import DatabaseTestCase
from website.tests.factories import PosterFactory


def _days_ago(n):
    return timezone.localdate() - timedelta(days=n)


RECENT = 30 * 11   # about 11 months: still active
STALE = 30 * 13    # about 13 months: past

# 07:59:59 UTC on 4 Mar 2031 is 23:59:59 on 3 Mar in America/Los_Angeles
# (TIME_ZONE), the same instant test_project_status.py freezes. A test that
# builds "365 days ago" in setUp and checks it in the body can't straddle local
# midnight, and a call site that takes "today" from the UTC date (one day ahead)
# lands on the wrong side of the 365-day boundary and fails.
FROZEN_NOW = datetime.datetime(2031, 3, 4, 7, 59, 59, tzinfo=datetime.timezone.utc)


class FrozenClockTestCase(DatabaseTestCase):
    """DatabaseTestCase with timezone.now() frozen at FROZEN_NOW."""

    def setUp(self):
        patcher = mock.patch("django.utils.timezone.now", return_value=FROZEN_NOW)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertEqual(timezone.localdate(), datetime.date(2031, 3, 3))
        super().setUp()


class ProjectActivityRuleTests(FrozenClockTestCase):
    """is_past() and Project.objects.active()/past() implement the rule and agree."""

    def _project(self, name, **kwargs):
        return self.make_project(name=name, is_visible=True, **kwargs)

    def assertPast(self, project, expected):
        project = Project.objects.get(pk=project.pk)  # fresh, no cached annotation
        self.assertEqual(project.is_past(), expected, f"{project.name}.is_past()")
        self.assertEqual(Project.objects.past().filter(pk=project.pk).exists(), expected,
                         f"{project.name} in past()")
        self.assertEqual(Project.objects.active().filter(pk=project.pk).exists(), not expected,
                         f"{project.name} in active()")

    def test_window_boundary(self):
        self.assertEqual(INACTIVE_AFTER_DAYS, 365)
        self.assertPast(self._project("Recent Start", start_date=_days_ago(RECENT)), False)
        self.assertPast(self._project("Stale Start", start_date=_days_ago(STALE)), True)
        self.assertPast(self._project("Exactly 365", start_date=_days_ago(365)), False)
        self.assertPast(self._project("Day 366", start_date=_days_ago(366)), True)

    def test_each_activity_signal_counts(self):
        makers = {
            "publication": lambda p: self.make_publication(date=_days_ago(RECENT)).projects.add(p),
            "talk": lambda p: self.make_talk(date=_days_ago(RECENT)).projects.add(p),
            "poster": lambda p: PosterFactory(date=_days_ago(RECENT)).projects.add(p),
            "video": lambda p: self.make_video(date=_days_ago(RECENT)).projects.add(p),
            "news": lambda p: self.make_news_item(date=_days_ago(RECENT)).project.add(p),
        }
        for kind, attach in makers.items():
            project = self._project(f"Signal {kind}", start_date=_days_ago(5 * 365))
            self.assertPast(project, True)  # stale start alone → past
            attach(project)
            self.assertPast(project, False)

    def test_stale_artifacts_are_past(self):
        project = self._project("Old Paper")
        self.make_publication(date=_days_ago(STALE)).projects.add(project)
        self.assertPast(project, True)

    def test_explicit_end_date_wins(self):
        ended = self._project("Ended", end_date=_days_ago(1))
        self.make_publication(date=_days_ago(5)).projects.add(ended)
        self.assertPast(ended, True)

        future = self._project("Future End", start_date=_days_ago(5 * 365),
                               end_date=timezone.localdate() + timedelta(days=60))
        self.assertPast(future, False)

    def test_keep_active(self):
        pinned = self._project("Pinned", start_date=_days_ago(5 * 365), keep_active=True)
        self.assertPast(pinned, False)
        pinned_but_ended = self._project("Pinned Ended", keep_active=True, end_date=_days_ago(1))
        self.assertPast(pinned_but_ended, True)

    def test_no_signal_stays_active(self):
        self.assertPast(self._project("Nothing"), False)

    def test_annotation_matches_model(self):
        project = self._project("Annotated", start_date=_days_ago(STALE))
        self.make_talk(date=_days_ago(STALE - 10)).projects.add(project)
        annotated = Project.objects.with_activity().get(pk=project.pk)
        fresh = Project.objects.get(pk=project.pk)
        self.assertEqual(annotated.last_activity_date, _days_ago(STALE - 10))
        self.assertEqual(fresh.get_last_activity_date(), _days_ago(STALE - 10))

    def test_display_end_date_and_range(self):
        start = timezone.localdate().replace(year=timezone.localdate().year - 6, month=1, day=1)
        dormant = self._project("Dormant", start_date=start)
        pub_date = start.replace(year=start.year + 2)
        self.make_publication(date=pub_date).projects.add(dormant)
        dormant = Project.objects.get(pk=dormant.pk)
        self.assertEqual(dormant.get_display_end_date(), pub_date)
        self.assertEqual(dormant.get_project_dates_str(), f"{start.year}–{pub_date.year}")

        live = self._project("Live", start_date=_days_ago(RECENT))
        self.assertIsNone(live.get_display_end_date())
        self.assertTrue(live.get_project_dates_str().endswith("–Present"))

    def test_inactive_past_does_not_close_roles(self):
        """has_ended() stays explicit-only, so saving a role doesn't auto-close it."""
        project = self._project("Dormant Roles", start_date=_days_ago(5 * 365))
        self.assertTrue(project.is_past())
        self.assertFalse(project.has_ended())
        role = ProjectRole.objects.create(person=self.make_person(), project=project,
                                          start_date=_days_ago(5 * 365))
        role.refresh_from_db()
        self.assertIsNone(role.end_date)


class ProjectActivityViewTests(FrozenClockTestCase):
    """Listing, landing page, and project page use the derived status."""

    def setUp(self):
        super().setUp()
        self.active = self.make_project(name="Active One", short_name="activeone",
                                        is_visible=True, start_date=_days_ago(RECENT))
        self.dormant = self.make_project(name="Dormant One", short_name="dormantone",
                                         is_visible=True, start_date=_days_ago(5 * 365))
        self.pinned = self.make_project(name="Pinned One", short_name="pinnedone",
                                        is_visible=True, start_date=_days_ago(5 * 365),
                                        keep_active=True)

    def test_listing_sections(self):
        response = self.client.get(reverse("website:projects"))
        active_ids = {p.id for p in response.context["active_projects"]}
        past_ids = {p.id for p in response.context["past_projects"]}
        self.assertEqual(active_ids, {self.active.id, self.pinned.id})
        self.assertEqual(past_ids, {self.dormant.id})
        html = response.content.decode()
        self.assertIn("Past Projects", html)
        self.assertNotIn("Completed Projects", html)

    def test_landing_page_only_active(self):
        response = self.client.get(reverse("website:index"))
        shown = {p.id for p in response.context["projects"]}
        self.assertEqual(shown, {self.active.id, self.pinned.id})

    def test_project_page_chip(self):
        html = self.client.get(reverse("website:project", args=["dormantone"])).content.decode()
        self.assertIn('project-chip--status">Past<', html)
        html = self.client.get(reverse("website:project", args=["pinnedone"])).content.decode()
        self.assertIn('project-chip--status">Active<', html)


class ProjectActivityHealthCheckTests(FrozenClockTestCase):
    """The data-health check flags only projects that are past by inactivity."""

    def test_flags_only_inactive_past(self):
        from website.admin.data_health.registry import get_check

        self.make_project(name="Fresh", is_visible=True, start_date=_days_ago(RECENT))
        dormant = self.make_project(name="Dormant", is_visible=True, start_date=_days_ago(5 * 365))
        self.make_project(name="Ended", is_visible=True, end_date=_days_ago(10),
                          start_date=_days_ago(5 * 365))
        self.make_project(name="Pinned", is_visible=True, keep_active=True,
                          start_date=_days_ago(5 * 365))
        no_signal = self.make_project(name="No Signal", is_visible=True)

        rows = get_check("project-activity").get_rows()
        self.assertEqual({r["id"] for r in rows}, {dormant.id, no_signal.id})
