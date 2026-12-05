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

Rule 2 applies only while ``settings.PROJECT_INACTIVITY_PAST_ENABLED`` is on
(off by default). ``FrozenClockTestCase`` turns it on; ``InactivityRuleOffTests``
pins the default, where Past means only rule 1 and the Data Health check lists
the projects that *would* go Past.
"""

import datetime
from datetime import timedelta
from unittest import mock

import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from website.models import Project, ProjectRole, ProjectUmbrella
from website.models.project import INACTIVE_AFTER_DAYS, inactivity_past_enabled
from website.models.project_role import LeadProjectRoleTypes

# A status chip reading "Past" whose class list includes the Past colour class
# (#1490), in any order.
PAST_CHIP_RE = (r'class="(?=(?:[^"]*\s)?project-chip--status[\s"])'
                r'(?=(?:[^"]*\s)?project-chip--status-past[\s"])[^"]*">Past<')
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


@override_settings(PROJECT_INACTIVITY_PAST_ENABLED=True)
class FrozenClockTestCase(DatabaseTestCase):
    """DatabaseTestCase with timezone.now() frozen at FROZEN_NOW and the
    inactivity rule switched on (subclasses may override it back off)."""

    def setUp(self):
        patcher = mock.patch("django.utils.timezone.now", return_value=FROZEN_NOW)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertEqual(timezone.localdate(), datetime.date(2031, 3, 3))
        super().setUp()

    def count_queries(self, func):
        """Run func() and return how many queries it issued."""
        with CaptureQueriesContext(connection) as ctx:
            func()
        return len(ctx.captured_queries)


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
        # Past chips carry their own colour class (#1490); class order may vary.
        self.assertRegex(html, PAST_CHIP_RE)
        html = self.client.get(reverse("website:project", args=["pinnedone"])).content.decode()
        self.assertIn('project-chip--status">Active<', html)
        # The Active chip keeps the green and never gets the Past class.
        self.assertNotIn("project-chip--status-past", html)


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

    def test_check_reads_the_clock_once(self):
        """A project exactly at the cutoff isn't listed even if the date ticks
        over mid-check (G9): the cutoff and days_inactive share one date."""
        from website.admin.data_health.registry import get_check

        today = timezone.localdate()
        self.make_project(name="At Cutoff", is_visible=True, start_date=_days_ago(365))
        with mock.patch("django.utils.timezone.localdate",
                        side_effect=[today] + [today + timedelta(days=1)] * 20):
            rows = get_check("project-activity").get_rows()
        self.assertEqual(rows, [])

    def test_title_says_inactive_when_rule_on(self):
        from website.admin.data_health.registry import get_check

        dormant = self.make_project(name="Dormant", is_visible=True, start_date=_days_ago(5 * 365))
        check = get_check("project-activity")
        self.assertNotIn("would be Past", check.title)
        rows = {r["id"]: r for r in check.get_rows()}
        self.assertEqual(rows[dormant.id]["issues"], "inactive")


def _card_date_ranges(html):
    """Map each project card's title to its date-range text, whitespace-collapsed."""
    ranges = {}
    for card in html.split('<article class="project-card"')[1:]:
        title = re.search(r'line-clamp-one-line">([^<]+)<', card).group(1).strip()
        text = re.search(r'project-date-range">(.*?)</p>', card, re.S).group(1)
        text = re.sub(r"\{%.*?%\}", "", text)
        ranges[title] = " ".join(text.split())
    return ranges


class ProjectCardDateTests(FrozenClockTestCase):
    """Cards keep "Present" for every Active project (G6); only a project that is
    Past by inactivity shows its last-activity year, an ended one its end year."""

    def setUp(self):
        super().setUp()
        today = timezone.localdate()
        self.year = today.year
        self.make_project(name="No End", short_name="noend", is_visible=True,
                          start_date=_days_ago(RECENT))
        self.make_project(name="Future End", short_name="futureend", is_visible=True,
                          start_date=today.replace(year=self.year - 2),
                          end_date=today + timedelta(days=120))
        self.make_project(name="Ends Today", short_name="endstoday", is_visible=True,
                          start_date=today.replace(year=self.year - 2), end_date=today)
        self.make_project(name="Ended", short_name="ended", is_visible=True,
                          start_date=datetime.date(self.year - 6, 1, 1),
                          end_date=datetime.date(self.year - 3, 6, 1))
        dormant = self.make_project(name="Dormant", short_name="dormant", is_visible=True,
                                    start_date=datetime.date(self.year - 17, 1, 1))
        self.make_publication(date=datetime.date(self.year - 13, 5, 1)).projects.add(dormant)

    def expected(self):
        y = self.year
        return {
            "No End": f"{_days_ago(RECENT).year} – Present",
            "Future End": f"{y - 2} – Present",
            "Ends Today": f"{y - 2} – Present",
            "Ended": f"{y - 6} – {y - 3}",
            "Dormant": f"{y - 17} – {y - 13}",  # e.g. "2014 – 2018"
        }

    def test_listing_cards(self):
        html = self.client.get(reverse("website:projects")).content.decode()
        self.assertEqual(_card_date_ranges(html), self.expected())

    def test_get_card_end_date(self):
        today = timezone.localdate()
        by_name = {p.name: p for p in Project.objects.all()}
        self.assertIsNone(by_name["No End"].get_card_end_date())
        self.assertIsNone(by_name["Future End"].get_card_end_date())
        self.assertIsNone(by_name["Ends Today"].get_card_end_date())
        self.assertEqual(by_name["Ends Today"].get_card_end_date(today=today + timedelta(days=1)),
                         today)
        self.assertEqual(by_name["Ended"].get_card_end_date(), by_name["Ended"].end_date)
        self.assertEqual(by_name["Dormant"].get_card_end_date(),
                         datetime.date(self.year - 13, 5, 1))
        # The project page's range is unchanged: a future end date is shown there.
        self.assertEqual(by_name["Future End"].get_project_dates_str(),
                         f"{self.year - 2}–{(today + timedelta(days=120)).year}")

    @override_settings(PROJECT_INACTIVITY_PAST_ENABLED=False)
    def test_listing_cards_rule_off(self):
        """With the rule off the dormant project is Active, so its card says Present."""
        html = self.client.get(reverse("website:projects")).content.decode()
        expected = self.expected()
        expected["Dormant"] = f"{self.year - 17} – Present"
        self.assertEqual(_card_date_ranges(html), expected)


class ProjectClockTests(FrozenClockTestCase):
    """active()/past()/is_past() take an optional today, and the listing and the
    admin Status column read the clock once (G8, G10)."""

    def test_today_parameter(self):
        today = timezone.localdate()
        ends_today = self.make_project(name="Ends Today", is_visible=True, end_date=today)
        at_cutoff = self.make_project(name="At Cutoff", is_visible=True,
                                      start_date=_days_ago(365))
        tomorrow = today + timedelta(days=1)
        for project in (ends_today, at_cutoff):
            fresh = Project.objects.get(pk=project.pk)
            self.assertFalse(fresh.is_past(today=today))
            self.assertTrue(fresh.is_past(today=tomorrow))
            self.assertTrue(Project.objects.active(today=today).filter(pk=project.pk).exists())
            self.assertFalse(Project.objects.past(today=today).filter(pk=project.pk).exists())
            self.assertTrue(Project.objects.past(today=tomorrow).filter(pk=project.pk).exists())
            self.assertFalse(Project.objects.active(today=tomorrow).filter(pk=project.pk).exists())

    def test_listing_reads_the_clock_once(self):
        today = timezone.localdate()
        project = self.make_project(name="Ends Today", is_visible=True, end_date=today)
        with mock.patch("django.utils.timezone.localdate",
                        side_effect=[today] + [today + timedelta(days=1)] * 200):
            response = self.client.get(reverse("website:projects"))
        in_active = project.id in {p.id for p in response.context["active_projects"]}
        in_past = project.id in {p.id for p in response.context["past_projects"]}
        self.assertTrue(in_active != in_past, f"active={in_active} past={in_past}")

    def test_admin_status_reads_the_clock_once(self):
        from website.admin.admin_site import ml_admin_site
        from website.admin.project_admin import ProjectAdmin

        today = timezone.localdate()
        project = self.make_project(name="Ends Today", is_visible=True, end_date=today)
        admin = ProjectAdmin(Project, ml_admin_site)
        with mock.patch("django.utils.timezone.localdate",
                        side_effect=[today] + [today + timedelta(days=1)] * 20):
            self.assertEqual(admin.status(project), "Active")


class ProjectQueryCountTests(FrozenClockTestCase):
    """Pages that show many projects' status don't run a query per project."""

    def _projects(self, start, end, umbrella=None):
        for i in range(start, end):
            project = self.make_project(name=f"Proj {i}", short_name=f"proj{i}",
                                        is_visible=True, start_date=_days_ago(5 * 365))
            if umbrella:
                project.project_umbrellas.add(umbrella)

    def test_people_page_payload_is_flat(self):
        from website.views.view_project_people import _build_projects_payload

        self._projects(0, 4)
        n1 = self.count_queries(_build_projects_payload)
        self._projects(4, 12)
        n2 = self.count_queries(_build_projects_payload)
        self.assertEqual(n1, n2, f"_build_projects_payload N+1: {n1} -> {n2} queries")

    def test_related_projects_are_flat(self):
        umbrella = ProjectUmbrella.objects.create(name="Umbrella", short_name="umbrella")
        main = self.make_project(name="Main", is_visible=True)
        main.project_umbrellas.add(umbrella)

        def render_related():
            for match_all in (True, False):
                for p in main.get_related_projects_by_umbrella(match_all_umbrellas=match_all):
                    p.get_project_dates_str()

        self._projects(0, 1, umbrella)
        n1 = self.count_queries(render_related)
        self._projects(1, 5, umbrella)
        n2 = self.count_queries(render_related)
        self.assertEqual(n1, n2, f"related projects N+1: {n1} -> {n2} queries")
        dates = [p.get_project_dates_str() for p in main.get_related_projects_by_umbrella()]
        self.assertEqual(len(dates), 5)
        self.assertTrue(all(not d.endswith("Present") for d in dates), dates)

    def test_member_project_cards_need_no_status_queries(self):
        from website.views.member import get_member_projects

        person = self.make_person()
        self._projects(0, 3)
        for project in Project.objects.all():
            ProjectRole.objects.create(person=person, project=project,
                                       start_date=_days_ago(5 * 365))
        projects = get_member_projects(person)
        self.assertEqual(len(projects), 3)
        n = self.count_queries(lambda: [p.get_card_end_date() for p in projects])
        self.assertEqual(n, 0)

    def test_with_activity_is_idempotent(self):
        once = Project.objects.with_activity()
        twice = once.with_activity()
        self.assertIs(twice, once)
        self.assertEqual(str(once.active().query).count("GREATEST"),
                         str(Project.objects.active().query).count("GREATEST"))


class ProjectLeadershipTests(FrozenClockTestCase):
    """Dormant (Past by inactivity) projects: leadership and the Data Health
    leadership check follow the derived status where documented."""

    def test_dormant_project_leadership_split(self):
        """get_project_leadership() keys on has_ended(), so a dormant project's
        open PI role stays active and a closed student-lead role is inactive."""
        project = self.make_project(name="Dormant Lead", is_visible=True,
                                    start_date=_days_ago(5 * 365))
        pi = ProjectRole.objects.create(
            person=self.make_person(first_name="Pi", last_name="One"), project=project,
            start_date=_days_ago(5 * 365), lead_project_role=LeadProjectRoleTypes.PI)
        student = ProjectRole.objects.create(
            person=self.make_person(first_name="Stu", last_name="Dent"), project=project,
            start_date=_days_ago(5 * 365), end_date=_days_ago(3 * 365),
            lead_project_role=LeadProjectRoleTypes.STUDENT_LEAD)
        project = Project.objects.get(pk=project.pk)
        self.assertTrue(project.is_past())
        leadership = project.get_project_leadership()
        self.assertEqual(leadership["active_PIs"], [pi])
        self.assertEqual(leadership["inactive_PIs"], [])
        self.assertEqual(leadership["inactive_student_leads"], [student])
        self.assertEqual(leadership["active_student_leads"], [])

    def _leadership_rows(self):
        from website.admin.data_health.registry import get_check
        return {r["id"]: r for r in get_check("project-leadership").get_rows()}

    def _project_with_closed_pi(self, name, **kwargs):
        project = self.make_project(name=name, is_visible=True, **kwargs)
        ProjectRole.objects.create(
            person=self.make_person(first_name=name, last_name="PI"), project=project,
            start_date=_days_ago(5 * 365), end_date=_days_ago(2 * 365),
            lead_project_role=LeadProjectRoleTypes.PI)
        return project

    def test_leadership_check_skips_dormant_projects(self):
        dormant = self._project_with_closed_pi("Dormant", start_date=_days_ago(5 * 365))
        live = self._project_with_closed_pi("Live", start_date=_days_ago(RECENT))
        rows = self._leadership_rows()
        self.assertNotIn(dormant.id, rows)
        self.assertEqual(rows[live.id]["issues"], "no active PI")

    @override_settings(PROJECT_INACTIVITY_PAST_ENABLED=False)
    def test_leadership_check_flags_dormant_projects_when_rule_off(self):
        """With the rule off a dormant project is Active, so it needs an active PI."""
        dormant = self._project_with_closed_pi("Dormant", start_date=_days_ago(5 * 365))
        self.assertEqual(self._leadership_rows()[dormant.id]["issues"], "no active PI")


class ProjectAdminStatusTests(FrozenClockTestCase):
    """The admin changelist's Active/Past filter, the old Archived link, and the
    Status column use the derived status."""

    def setUp(self):
        super().setUp()
        self.superuser = get_user_model().objects.create_superuser(
            username="admin", email="admin@example.com", password="pw")
        self.client.force_login(self.superuser)
        self.live = self.make_project(name="Live", is_visible=True, start_date=_days_ago(RECENT))
        self.ended = self.make_project(name="Ended", is_visible=True, end_date=_days_ago(1),
                                       start_date=_days_ago(5 * 365))
        self.dormant = self.make_project(name="Dormant", is_visible=True,
                                         start_date=_days_ago(5 * 365))
        self.pinned = self.make_project(name="Pinned", is_visible=True, keep_active=True,
                                        start_date=_days_ago(5 * 365))

    def _changelist(self, **params):
        response = self.client.get(reverse("admin:website_project_changelist"), params)
        self.assertEqual(response.status_code, 200)
        cl = response.context["cl"]
        ids = {p.id for p in cl.result_list}
        spec = next(f for f in cl.filter_specs
                    if getattr(f, "parameter_name", None) == "active_project_status")
        selected = [c["display"] for c in spec.choices(cl) if c["selected"]]
        return ids, selected, response.content.decode()

    def test_default_is_active(self):
        ids, selected, _ = self._changelist()
        self.assertEqual(ids, {self.live.id, self.pinned.id})
        self.assertEqual(selected, ["Active"])

    def test_past(self):
        ids, selected, _ = self._changelist(active_project_status="Past")
        self.assertEqual(ids, {self.ended.id, self.dormant.id})
        self.assertEqual(selected, ["Past"])

    def test_old_archived_link_shows_and_highlights_past(self):
        ids, selected, _ = self._changelist(active_project_status="Archived")
        self.assertEqual(ids, {self.ended.id, self.dormant.id})
        self.assertEqual(selected, ["Past"])

    def test_all(self):
        ids, selected, _ = self._changelist(active_project_status="All")
        self.assertEqual(ids, {self.live.id, self.ended.id, self.dormant.id, self.pinned.id})
        self.assertEqual(selected, ["All"])

    def test_status_column(self):
        from website.admin.admin_site import ml_admin_site
        from website.admin.project_admin import ProjectAdmin

        admin = ProjectAdmin(Project, ml_admin_site)
        status = {p.name: admin.status(p) for p in Project.objects.with_activity()}
        self.assertEqual(status, {"Live": "Active", "Ended": "Past (end date)",
                                  "Dormant": "Past (inactive)", "Pinned": "Active"})
        _, _, html = self._changelist(active_project_status="All")
        self.assertIn("Past (inactive)", html)
        self.assertIn("Past (end date)", html)

    @override_settings(PROJECT_INACTIVITY_PAST_ENABLED=False)
    def test_rule_off(self):
        ids, _, _ = self._changelist(active_project_status="Past")
        self.assertEqual(ids, {self.ended.id})
        ids, _, _ = self._changelist()
        self.assertEqual(ids, {self.live.id, self.pinned.id, self.dormant.id})
        from website.admin.admin_site import ml_admin_site
        from website.admin.project_admin import ProjectAdmin
        self.assertEqual(ProjectAdmin(Project, ml_admin_site).status(self.dormant), "Active")


@override_settings(PROJECT_INACTIVITY_PAST_ENABLED=False)
class InactivityRuleOffTests(FrozenClockTestCase):
    """The default: the rule is off, so Past means only "end date passed" (as
    #1472 defines it) and nothing flips on deploy. Data Health still lists the
    projects that would go Past."""

    def setUp(self):
        super().setUp()
        self.dormant = self.make_project(name="Dormant One", short_name="dormantone",
                                         is_visible=True, start_date=_days_ago(5 * 365))
        self.ended = self.make_project(name="Ended One", short_name="endedone",
                                       is_visible=True, start_date=_days_ago(5 * 365),
                                       end_date=_days_ago(1))
        self.fresh = self.make_project(name="Fresh One", short_name="freshone",
                                       is_visible=True, start_date=_days_ago(RECENT))

    def test_flag_is_off(self):
        self.assertFalse(inactivity_past_enabled())

    def test_model_and_querysets(self):
        dormant = Project.objects.get(pk=self.dormant.pk)
        self.assertFalse(dormant.is_past())
        self.assertFalse(dormant.is_past_by_inactivity())
        self.assertTrue(dormant.is_inactive())  # the rule alone still sees it
        self.assertIsNone(dormant.get_display_end_date())
        self.assertTrue(dormant.get_project_dates_str().endswith("–Present"))
        self.assertTrue(Project.objects.get(pk=self.ended.pk).is_past())
        self.assertEqual(set(Project.objects.past()), {self.ended})
        self.assertEqual(set(Project.objects.active()), {self.dormant, self.fresh})
        self.assertEqual(set(Project.objects.inactive()), {self.dormant})

    def test_rule_off_querysets_skip_the_activity_annotation(self):
        self.assertNotIn("GREATEST", str(Project.objects.active().query))
        self.assertNotIn("GREATEST", str(Project.objects.past().query))

    def test_listing_landing_and_chip(self):
        response = self.client.get(reverse("website:projects"))
        self.assertEqual({p.id for p in response.context["active_projects"]},
                         {self.dormant.id, self.fresh.id})
        self.assertEqual({p.id for p in response.context["past_projects"]}, {self.ended.id})
        shown = {p.id for p in self.client.get(reverse("website:index")).context["projects"]}
        self.assertEqual(shown, {self.dormant.id, self.fresh.id})
        html = self.client.get(reverse("website:project", args=["dormantone"])).content.decode()
        self.assertIn('project-chip--status">Active<', html)

    def test_people_page_is_active(self):
        from website.views.view_project_people import _build_projects_payload
        active = {p["id"]: p["is_active"] for p in _build_projects_payload()}
        self.assertEqual(active, {self.dormant.id: True, self.ended.id: False,
                                  self.fresh.id: True})

    def test_data_health_lists_would_be_past(self):
        from website.admin.data_health.registry import get_check

        check = get_check("project-activity")
        self.assertIn("would be Past", check.title)
        self.assertIn("OFF", check.description)
        rows = {r["id"]: r for r in check.get_rows()}
        self.assertEqual(set(rows), {self.dormant.id})
        self.assertEqual(rows[self.dormant.id]["issues"], "would be Past (inactive)")

    def test_data_health_page_renders_would_be_past(self):
        superuser = get_user_model().objects.create_superuser(
            username="admin", email="admin@example.com", password="pw")
        self.client.force_login(superuser)
        html = self.client.get(reverse("admin:data_health_detail",
                                       args=["project-activity"])).content.decode()
        self.assertIn("would be Past", html)
        self.assertIn("Dormant One", html)


class PeoplePageStatusTests(FrozenClockTestCase):
    """The staff people page's sidebar uses is_past() for is_active."""

    def test_is_active(self):
        from website.views.view_project_people import _build_projects_payload

        dormant = self.make_project(name="Dormant", is_visible=True, start_date=_days_ago(5 * 365))
        fresh = self.make_project(name="Fresh", is_visible=True, start_date=_days_ago(RECENT))
        ended = self.make_project(name="Ended", is_visible=True, end_date=_days_ago(1))
        active = {p["id"]: p["is_active"] for p in _build_projects_payload()}
        self.assertEqual(active, {dormant.id: False, fresh.id: True, ended.id: False})


class InactivitySettingTests(SimpleTestCase):
    """settings.py reads ML_PROJECT_INACTIVITY_PAST_ENABLED at import time; load
    it fresh in a subprocess (same pattern as test_login_throttle.py)."""

    def load(self, value=None):
        import json, os, subprocess, sys
        code = ("import json\nfrom makeabilitylab import settings as s\n"
                "print(json.dumps(s.PROJECT_INACTIVITY_PAST_ENABLED))\n")
        env = {k: v for k, v in os.environ.items()
               if k not in ("DJANGO_ENV", "ML_PROJECT_INACTIVITY_PAST_ENABLED",
                            "DJANGO_SETTINGS_MODULE")}
        if value is not None:
            env["ML_PROJECT_INACTIVITY_PAST_ENABLED"] = value
        out = subprocess.run([sys.executable, "-c", code], cwd=settings.BASE_DIR,
                             env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        return json.loads(out.stdout.strip().splitlines()[-1])

    def test_off_by_default(self):
        self.assertIs(self.load(), False)
        for value in ("", "false", "0", "no"):
            self.assertIs(self.load(value), False, value)

    def test_turned_on(self):
        for value in ("true", "TRUE", "1", " yes ", "on"):
            self.assertIs(self.load(value), True, value)


class FormerLeadHeadingTests(FrozenClockTestCase):
    """The "Former" prefix on departed-lead headings is dropped only when the
    project's explicit end date has passed (#1245), not when it is Past only by
    inactivity, where it is the one word telling current and departed leads
    apart (maintainer decision on review 1's G4)."""

    def _project_with_departed_lead(self, short_name, **kwargs):
        project = self.make_project(name=short_name.title(), short_name=short_name,
                                    is_visible=True, **kwargs)
        ProjectRole.objects.create(
            person=self.make_person(first_name="Pat", last_name=short_name.title()),
            project=project, start_date=_days_ago(5 * 365),
            lead_project_role=LeadProjectRoleTypes.PI)
        ProjectRole.objects.create(
            person=self.make_person(first_name="Sam", last_name=short_name.title()),
            project=project, start_date=_days_ago(5 * 365), end_date=_days_ago(3 * 365),
            lead_project_role=LeadProjectRoleTypes.STUDENT_LEAD)
        return project

    def _student_heading(self, short_name):
        html = self.client.get(reverse("website:project", args=[short_name])).content.decode()
        match = re.search(r'project-sidebar-header">\s*([^<]*?Student Lead)\s*<', html)
        self.assertIsNotNone(match, "no departed student-lead heading rendered")
        return match.group(1)

    def test_dormant_project_keeps_former(self):
        project = self._project_with_departed_lead("dormant", start_date=_days_ago(5 * 365))
        self.assertTrue(Project.objects.get(pk=project.pk).is_past_by_inactivity())
        self.assertEqual(self._student_heading("dormant"), "Former Student Lead")

    def test_ended_project_drops_former(self):
        self._project_with_departed_lead("ended", start_date=_days_ago(5 * 365),
                                         end_date=_days_ago(30))
        self.assertEqual(self._student_heading("ended"), "Student Lead")

    def test_active_project_keeps_former(self):
        project = self._project_with_departed_lead("live", start_date=_days_ago(RECENT))
        self.assertFalse(Project.objects.get(pk=project.pk).is_past())
        self.assertEqual(self._student_heading("live"), "Former Student Lead")


class ReviewTwoPins(FrozenClockTestCase):
    """Pins from review 2: member-page de-duplication, the activity check's
    scope filters, and single clock reads where a decision has no end date."""

    def _ticking(self):
        today = timezone.localdate()
        return mock.patch("django.utils.timezone.localdate",
                          side_effect=[today] + [today + timedelta(days=1)] * 50)

    def test_member_with_several_roles_on_one_project_gets_one_card(self):
        from website.views.member import get_member_projects

        person = self.make_person()
        project = self.make_project(name="One", is_visible=True, start_date=_days_ago(RECENT))
        for i in range(3):
            ProjectRole.objects.create(person=person, project=project,
                                       start_date=_days_ago(RECENT - i))
        self.assertEqual([p.pk for p in get_member_projects(person)], [project.pk])

    def test_activity_check_skips_keep_active_with_no_signal(self):
        from website.admin.data_health.registry import get_check

        self.make_project(name="Pinned Empty", is_visible=True, keep_active=True)
        self.assertEqual(get_check("project-activity").get_rows(), [])

    def test_activity_check_lists_only_projects_shown_on_the_site(self):
        from website.admin.data_health.registry import get_check

        listed = self.make_project(name="Listed", is_visible=True, start_date=_days_ago(5 * 365))
        self.make_project(name="Unlisted", is_visible=False, start_date=_days_ago(5 * 365))
        self.assertEqual([r["id"] for r in get_check("project-activity").get_rows()], [listed.id])

    def test_inactive_queryset_takes_today(self):
        project = self.make_project(name="At Cutoff", is_visible=True, start_date=_days_ago(365))
        today = timezone.localdate()
        self.assertFalse(Project.objects.inactive(today=today).filter(pk=project.pk).exists())
        self.assertTrue(Project.objects.inactive(today=today + timedelta(days=1))
                        .filter(pk=project.pk).exists())

    def test_is_past_by_inactivity_takes_today(self):
        project = Project.objects.get(pk=self.make_project(
            name="At Cutoff", is_visible=True, start_date=_days_ago(365)).pk)
        today = timezone.localdate()
        self.assertFalse(project.is_past_by_inactivity(today=today))
        self.assertTrue(project.is_past_by_inactivity(today=today + timedelta(days=1)))

    def test_admin_status_reads_the_clock_once_without_end_date(self):
        from website.admin.admin_site import ml_admin_site
        from website.admin.project_admin import ProjectAdmin

        project = self.make_project(name="At Cutoff", is_visible=True, start_date=_days_ago(365))
        with self._ticking():
            self.assertEqual(ProjectAdmin(Project, ml_admin_site).status(project), "Active")

    def test_people_payload_reads_the_clock_once(self):
        from website.views.view_project_people import _build_projects_payload

        project = self.make_project(name="At Cutoff", is_visible=True, start_date=_days_ago(365))
        with self._ticking():
            payload = {p["id"]: p["is_active"] for p in _build_projects_payload()}
        self.assertEqual(payload, {project.id: True})

    def test_leadership_check_reads_the_clock_once(self):
        from website.admin.data_health.registry import get_check

        project = self.make_project(name="At Cutoff", is_visible=True, start_date=_days_ago(365))
        ProjectRole.objects.create(person=self.make_person(), project=project,
                                   start_date=_days_ago(5 * 365), end_date=_days_ago(2 * 365),
                                   lead_project_role=LeadProjectRoleTypes.PI)
        with self._ticking():
            rows = {r["id"]: r for r in get_check("project-leadership").get_rows()}
        self.assertEqual(rows[project.id]["issues"], "no active PI")


class CardWithoutStartDateTests(FrozenClockTestCase):
    """A card with no start_date shows no stray leading dash (review 1 G5 /
    review 2 R2-G4): the end year alone if there is one, otherwise nothing."""

    def test_no_start_date_cards(self):
        self.make_project(name="No Start Live", short_name="nostartlive", is_visible=True,
                          keep_active=True)
        dormant = self.make_project(name="No Start Dormant", short_name="nostartdormant",
                                    is_visible=True)
        self.make_publication(date=_days_ago(5 * 365)).projects.add(dormant)
        self.make_project(name="No Start Ended", short_name="nostartended", is_visible=True,
                          end_date=_days_ago(400))
        html = self.client.get(reverse("website:projects")).content.decode()
        self.assertEqual(_card_date_ranges(html), {
            "No Start Live": "",
            "No Start Dormant": str(_days_ago(5 * 365).year),
            "No Start Ended": str(_days_ago(400).year),
        })
