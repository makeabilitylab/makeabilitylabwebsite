"""
Tests that every place deciding whether a Project with an explicit end date is
"active" or "past" agrees, especially on the end date itself.

The end-date rule is ``Project.has_ended()``: a project has ended once its
``end_date`` is strictly in the past (``end_date < today``), so a project is
still active on its end date itself. This matches ``Position``'s rule.

Since #1473 the site's displayed Active/Past status (``Project.is_past()`` and
``Project.objects.active()/past()``, used by the listing and landing page) also
counts a year without activity as Past; those rules live in
test_project_activity.py. For a project *with* an end_date, the displayed
status is exactly ``has_ended()``, which is what this module pins. The projects
here have no activity, so inactivity never decides them.
``get_project_leadership()`` keys its 45-day buffer on ``has_ended()``, not on
the displayed status.

Before this was pinned, four call sites disagreed:

  * ``has_ended()`` (project page chip) used ``end_date < today``;
  * the projects listing used ``end_date <= today`` for "completed", so a
    project ending today was listed as Completed while its page said Active;
  * the landing page required ``end_date IS NULL``, so a project with a future
    end date was Active on the listing but missing from the landing page;
  * ``get_project_leadership()`` used its own ``end_date <= today`` (UTC) to
    decide when the 45-day leadership buffer applies, so on the end date it
    listed departed PIs as current and duplicated leads.

The leadership tests also pin both sides of that buffer, that a role is
listed once, and that one call reads the clock once.
"""

import datetime
from datetime import timedelta
from unittest import mock

from django.urls import reverse
from django.utils import timezone

from website.models import ProjectRole
from website.models.project_role import LeadProjectRoleTypes
from website.tests.base import DatabaseTestCase


class ProjectStatusConsistencyTests(DatabaseTestCase):
    """For projects with an end date: has_ended(), the projects listing, the
    landing page, and get_project_leadership() agree."""

    # 07:59:59 UTC on 4 Mar 2031 is 23:59:59 on 3 Mar in America/Los_Angeles
    # (TIME_ZONE), so the UTC date is a day ahead of the site date. Freezing
    # the clock here does two things: a call site that takes "today" from
    # timezone.now().date() (the UTC date) gets the wrong day and fails, and
    # setUp() and the test body can't straddle local midnight.
    FROZEN_NOW = datetime.datetime(2031, 3, 4, 7, 59, 59, tzinfo=datetime.timezone.utc)

    def setUp(self):
        patcher = mock.patch("django.utils.timezone.now", return_value=self.FROZEN_NOW)
        patcher.start()
        self.addCleanup(patcher.stop)
        today = timezone.localdate()
        self.assertEqual(today, datetime.date(2031, 3, 3))
        self.ongoing = self.make_project(name="Ongoing", is_visible=True)
        self.ends_future = self.make_project(
            name="Ends Future", is_visible=True, end_date=today + timedelta(days=30))
        self.ends_today = self.make_project(
            name="Ends Today", is_visible=True, end_date=today)
        self.ended = self.make_project(
            name="Ended", is_visible=True, end_date=today - timedelta(days=1))
        self.active = [self.ongoing, self.ends_future, self.ends_today]

    def test_has_ended_boundary(self):
        for project in self.active:
            self.assertFalse(project.has_ended(), project.name)
        self.assertTrue(self.ended.has_ended())

    def test_listing_splits_on_has_ended(self):
        response = self.client.get(reverse("website:projects"))
        active_ids = {p.id for p in response.context["active_projects"]}
        completed_ids = {p.id for p in response.context["past_projects"]}
        self.assertEqual(active_ids, {p.id for p in self.active})
        self.assertEqual(completed_ids, {self.ended.id})

    def test_landing_page_shows_all_active(self):
        response = self.client.get(reverse("website:index"))
        shown_ids = {p.id for p in response.context["projects"]}
        self.assertEqual(shown_ids, {p.id for p in self.active})

    def test_leadership_follows_has_ended_on_end_date(self):
        """On its end date a project is active, so its leadership is too.

        get_project_leadership() used to treat a project as ended once
        ``end_date <= today`` (UTC). On the end date that listed a lead whose
        role ends with the project twice, and showed a PI who left 10 days
        earlier as a current PI, while the page chip said Active.
        """
        today = timezone.localdate()
        project = self.ends_today
        departed_pi = ProjectRole.objects.create(
            person=self.make_person(first_name="Departed", last_name="PI"),
            project=project, start_date=today - timedelta(days=1000),
            end_date=today - timedelta(days=10),
            lead_project_role=LeadProjectRoleTypes.PI)
        student_lead = ProjectRole.objects.create(
            person=self.make_person(first_name="Student", last_name="Lead"),
            project=project, start_date=today - timedelta(days=500),
            end_date=project.end_date,
            lead_project_role=LeadProjectRoleTypes.STUDENT_LEAD)

        leadership = project.get_project_leadership()

        self.assertEqual(leadership["active_student_leads"], [student_lead])
        self.assertEqual(leadership["active_PIs"], [])
        self.assertEqual(leadership["inactive_PIs"], [departed_pi])

    def test_leadership_buffer_applies_once_project_has_ended(self):
        """The day after its end date a project has ended, so a PI who left
        within the 45-day buffer before it is still listed as current; one who
        left earlier is a former PI."""
        project = self.ended
        end = project.end_date
        recent = ProjectRole.objects.create(
            person=self.make_person(first_name="Recent", last_name="PI"),
            project=project, start_date=end - timedelta(days=1000),
            end_date=end - timedelta(days=10),
            lead_project_role=LeadProjectRoleTypes.PI)
        old = ProjectRole.objects.create(
            person=self.make_person(first_name="Old", last_name="PI"),
            project=project, start_date=end - timedelta(days=1000),
            end_date=end - timedelta(days=60),
            lead_project_role=LeadProjectRoleTypes.PI)

        leadership = project.get_project_leadership()

        self.assertEqual(leadership["active_PIs"], [recent])
        self.assertEqual(leadership["inactive_PIs"], [old])

    def test_leadership_lists_role_outliving_ended_project_once(self):
        """A role that ends after today on an ended project matches both the
        current-role rule and the buffer rule; it must be listed once."""
        today = timezone.localdate()
        project = self.ended
        lead = ProjectRole.objects.create(
            person=self.make_person(first_name="Late", last_name="Lead"),
            project=project, start_date=today - timedelta(days=500),
            end_date=today + timedelta(days=5),
            lead_project_role=LeadProjectRoleTypes.STUDENT_LEAD)

        leadership = project.get_project_leadership()

        self.assertEqual(leadership["active_student_leads"], [lead])

    def test_leadership_reads_the_clock_once(self):
        """A call that straddles local midnight uses one date throughout.

        The first clock read is 23:59:59 on the end date (active); any later
        read is 00:00:01 the next day (ended). If the ended check re-read the
        clock, the 45-day buffer would apply and a PI who left 20 days before
        the end date would be listed as current.
        """
        project = self.ends_today
        departed_pi = ProjectRole.objects.create(
            person=self.make_person(first_name="Departed", last_name="PI"),
            project=project, start_date=project.end_date - timedelta(days=1000),
            end_date=project.end_date - timedelta(days=20),
            lead_project_role=LeadProjectRoleTypes.PI)
        after_midnight = self.FROZEN_NOW + timedelta(seconds=2)
        reads = iter([self.FROZEN_NOW])

        with mock.patch("django.utils.timezone.now",
                        side_effect=lambda: next(reads, after_midnight)):
            leadership = project.get_project_leadership()

        self.assertEqual(leadership["active_PIs"], [])
        self.assertEqual(leadership["inactive_PIs"], [departed_pi])
