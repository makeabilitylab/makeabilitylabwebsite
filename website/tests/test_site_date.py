"""
"Today" must be the site's date, not the UTC date (#1479).

``timezone.now()`` is an aware UTC datetime, so ``timezone.now().date()`` is the
UTC calendar date. ``TIME_ZONE`` is ``America/Los_Angeles``, so from 16:00 (17:00
in summer) until midnight Pacific that date is already tomorrow. Code that wants
"today" must use ``timezone.localdate()``.

The tests here freeze the clock at 04:00 UTC on 4 Mar 2031, which is 20:00 on
3 Mar in Seattle, and check each "today" decision that used to read the UTC
date. ``FrozenClockMixin`` follows the pattern of ``test_project_status.py``
and ``test_project_activity.py``: patch ``django.utils.timezone.now``, which
``timezone.localdate()`` reads too.

The patch does not freeze ``date.today()`` or naive ``datetime.now()``. Those
already give the site date (Django sets ``TZ`` from ``TIME_ZONE``), but a test
can't freeze them. ``video.py`` and ``ml_utils.py`` used naive
``datetime.now().date()`` before #1479, so no frozen test could fail first on
them; they now call ``timezone.localdate()``, and ``Video.get_age_in_ms`` has a
frozen test below. :class:`NowDateGuardTests` keeps the old form out.
"""

import datetime
import re
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.db import models
from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from website.admin.utils import (get_active_mentors_queryset,
                                 get_active_professors_queryset)
from website.models import Person, Position, ProjectRole
from website.models.position import Role, Title
from website.tests.base import DatabaseTestCase

# 04:00 UTC on 4 Mar 2031 is 20:00 PST on 3 Mar, so the two dates differ.
FROZEN_NOW = datetime.datetime(2031, 3, 4, 4, 0, tzinfo=datetime.timezone.utc)
SITE_TODAY = datetime.date(2031, 3, 3)
SITE_TOMORROW = datetime.date(2031, 3, 4)  # also the UTC date at FROZEN_NOW


class FrozenClockMixin:
    """Freeze ``timezone.now()`` at :data:`FROZEN_NOW` for every test.

    Asserts the premise too: if the site date and the UTC date ever stopped
    differing at this instant (say ``TIME_ZONE`` changed), the tests below
    would pass for the wrong reason.
    """

    def setUp(self):
        patcher = mock.patch("django.utils.timezone.now", return_value=FROZEN_NOW)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertEqual(timezone.localdate(), SITE_TODAY)
        self.assertEqual(timezone.now().date(), SITE_TOMORROW)
        super().setUp()


class SiteDateTests(FrozenClockMixin, DatabaseTestCase):
    """Each "today" decision uses the site date in the Pacific evening."""

    def make_person_with_position(self, title, start_date, end_date,
                                  role=Role.MEMBER, **person_kwargs):
        """Create a person holding one position, and return the person."""
        person = self.make_person(**person_kwargs)
        Position.objects.create(person=person, title=title, role=role,
                                start_date=start_date, end_date=end_date)
        return person

    def refetch(self, person):
        """Return a fresh instance, so cached properties are recomputed."""
        return Person.objects.get(pk=person.pk)

    # Admin advisor and mentor choices (website/admin/utils.py)

    def test_professor_on_last_day_is_active(self):
        prof = self.make_person_with_position(
            Position.get_prof_titles()[0], datetime.date(2020, 1, 1), SITE_TODAY)
        self.assertIn(prof, get_active_professors_queryset(prioritized_name=None))

    def test_professor_starting_tomorrow_is_not_active(self):
        prof = self.make_person_with_position(
            Position.get_prof_titles()[0], SITE_TOMORROW, None)
        self.assertNotIn(prof, get_active_professors_queryset(prioritized_name=None))

    def test_mentor_on_last_day_is_active(self):
        mentor = self.make_person_with_position(
            Title.PHD_STUDENT, datetime.date(2020, 1, 1), SITE_TODAY)
        self.assertIn(mentor, get_active_mentors_queryset())

    def test_mentor_starting_tomorrow_is_not_active(self):
        mentor = self.make_person_with_position(Title.PHD_STUDENT, SITE_TOMORROW, None)
        self.assertNotIn(mentor, get_active_mentors_queryset())

    # Person.is_alumni_member: a member position has ended once end_date < today

    def test_member_position_ending_tomorrow_is_not_alumni(self):
        person = self.make_person_with_position(
            Title.PHD_STUDENT, datetime.date(2025, 1, 1), SITE_TOMORROW)
        self.assertFalse(self.refetch(person).is_alumni_member)

    def test_member_position_ending_today_is_not_alumni(self):
        # The last day is still a day in the lab, as in
        # Position.is_alumni_member and is_current_member.
        person = self.make_person_with_position(
            Title.PHD_STUDENT, datetime.date(2025, 1, 1), SITE_TODAY)
        self.assertFalse(self.refetch(person).is_alumni_member)

    def test_member_position_ended_yesterday_is_alumni(self):
        # Control: passes before and after the fix.
        person = self.make_person_with_position(
            Title.PHD_STUDENT, datetime.date(2025, 1, 1), SITE_TODAY - timedelta(days=1))
        self.assertTrue(self.refetch(person).is_alumni_member)

    # Person.save(): bio_datetime_modified

    def test_bio_date_stamped_on_create(self):
        person = self.make_person()
        self.assertEqual(person.bio_datetime_modified, SITE_TODAY)

    def test_bio_date_stamped_on_bio_change(self):
        person = self.make_person(bio="original bio")
        Person.objects.filter(pk=person.pk).update(bio_datetime_modified="2000-01-01")
        person.refresh_from_db()
        person.bio = "a brand new bio"
        person.save()
        self.assertEqual(person.bio_datetime_modified, SITE_TODAY)

    # Data Health CSV export filename

    def test_csv_export_filename_uses_site_date(self):
        superuser = User.objects.create_superuser("root", "r@example.com", "pw")
        self.client.force_login(superuser)
        response = self.client.get(
            reverse("admin:data_health_export", args=["duplicate-people"]))
        self.assertEqual(response["Content-Disposition"],
                         'attachment; filename="duplicate-people-2031-03-03.csv"')

    # Time on project for an ongoing role (end_date is None)

    def make_ongoing_role(self):
        """Return (person, project) with a role that began two site-days ago."""
        project = self.make_project()
        person = self.make_person()
        ProjectRole.objects.create(person=person, project=project,
                                   start_date=SITE_TODAY - timedelta(days=2))
        return person, project

    def test_project_get_people_ongoing_role_duration(self):
        _, project = self.make_ongoing_role()
        self.assertEqual(project.get_people()[0].total_time_worked, timedelta(days=2))

    def test_person_total_time_on_project_ongoing_role(self):
        person, project = self.make_ongoing_role()
        self.assertEqual(person.get_total_time_on_project(project), timedelta(days=2))

    # Video age (website/models/video.py)

    def test_video_age_counts_from_site_date(self):
        video = self.make_video(date=SITE_TODAY - timedelta(days=7))
        self.assertEqual(video.get_age_in_ms(), timedelta(days=7) / timedelta(milliseconds=1))


class DateFieldPrepTests(SimpleTestCase):
    """Pin the Django conversion that some "today" lookups rely on.

    A ``DateField`` lookup given an aware datetime converts it to the date in
    the default time zone (``TIME_ZONE``), not the UTC date. That is why
    ``filter(end_date__gt=timezone.now())`` in ``sponsor_admin.py`` is already
    correct, and it defined the alumni rule before #1346 (``end_date__lt=now``).
    """

    def test_aware_datetime_becomes_site_date(self):
        self.assertEqual(models.DateField().get_prep_value(FROZEN_NOW), SITE_TODAY)


# Guard: no ``now().date()`` in shipped code
#
# Repo root: website/tests/this_file.py -> parents[2]. Only the packages that
# ship are scanned, never the whole repo root, so a stray local directory
# can't turn the guard red. Add any new top-level package to this list.
REPO_ROOT = Path(__file__).resolve().parents[2]
SHIPPED_ROOTS = ("website", "makeabilitylab", "image_cropping",
                 "sortedm2m_filter_horizontal_widget", "ckeditor_uploader",
                 "scripts", "manage.py")
SKIP_DIRS = {"tests", "migrations", "__pycache__"}
# Any now(...).date(), arguments included: datetime.now(timezone.utc).date()
# is the UTC date written out explicitly. Python's re has no recursion, so the
# argument pattern allows balanced parentheses two levels deep, enough for
# now(datetime.timezone(timedelta(0))). Balanced, not ".*?", so that
# "now() - obj.get(1).date()" on one line is not a hit.
_NO_PARENS = r"[^()]*"
_ONE_LEVEL = r"(?:[^()]|\(" + _NO_PARENS + r"\))*"
_TWO_LEVELS = r"(?:[^()]|\(" + _ONE_LEVEL + r"\))*"
NOW_DATE_RE = re.compile(r"now\(" + _TWO_LEVELS + r"\)\s*\.date\(\s*\)")


def _shipped_python_files():
    """Yield every ``*.py`` file in :data:`SHIPPED_ROOTS`, minus tests and migrations."""
    for name in SHIPPED_ROOTS:
        root = REPO_ROOT / name
        if root.is_file():
            yield root
            continue
        for path in root.rglob("*.py"):
            if SKIP_DIRS.intersection(path.relative_to(root).parts):
                continue
            yield path


def _now_date_lines(text):
    """Return the 1-based line numbers of ``text`` that call ``now().date()``.

    Example::

        >>> _now_date_lines("a = timezone.now().date()\\nb = timezone.localdate()")
        [1]
    """
    return [n for n, line in enumerate(text.splitlines(), 1) if NOW_DATE_RE.search(line)]


class NowDateGuardTests(SimpleTestCase):
    """Fail on any ``now().date()`` in shipped code.

    ``timezone.now().date()`` is the UTC date, a day ahead of the site in the
    Pacific evening. ``datetime.now().date()`` happens to be right (local
    time), but it can't be frozen in tests, so it is banned too and the rule
    needs no allowlist.

    Limits: the guard is a line regex, so it misses a split form such as
    ``n = timezone.now(); n.date()``, and it also matches the banned form in a
    comment or docstring (reword those). It only scans :data:`SHIPPED_ROOTS`.
    """

    def test_no_now_date_in_shipped_code(self):
        offenders = []
        for path in _shipped_python_files():
            for n in _now_date_lines(path.read_text(encoding="utf-8")):
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{n}")

        self.assertEqual(
            offenders, [],
            "`now().date()` found. `timezone.now().date()` is the UTC date, which "
            "is tomorrow in the Pacific evening. Use `timezone.localdate()` for "
            "the site's today (#1479). A hit in a comment or docstring counts "
            "too; reword it:\n  " + "\n  ".join(offenders),
        )

    def test_detector_flags_now_date_and_passes_localdate(self):
        self.assertEqual(_now_date_lines("today = timezone.now().date()"), [1])
        self.assertEqual(_now_date_lines("today = datetime.now().date()"), [1])
        self.assertEqual(_now_date_lines("x = datetime.datetime.now( ).date( )"), [1])
        self.assertEqual(_now_date_lines("x = datetime.now(timezone.utc).date()"), [1])
        self.assertEqual(_now_date_lines("x = datetime.now(tz=utc).date()"), [1])
        self.assertEqual(_now_date_lines("today = timezone.localdate()"), [])
        self.assertEqual(_now_date_lines("stamp = timezone.now()"), [])
        # Arguments that are calls themselves, up to two levels deep.
        self.assertEqual(_now_date_lines('x = datetime.now(ZoneInfo("UTC")).date()'), [1])
        self.assertEqual(_now_date_lines('x = datetime.now(pytz.timezone("UTC")).date()'), [1])
        self.assertEqual(
            _now_date_lines("x = datetime.now(datetime.timezone(timedelta(0))).date()"), [1])
        self.assertEqual(
            _now_date_lines("x = datetime.now(timezone.get_fixed_timezone(0)).date()"), [1])
        # A later, unrelated .date() call on the same line is not now().date().
        self.assertEqual(_now_date_lines("age = timezone.now() - video.get(1).date()"), [])

    def test_scan_reads_known_shipped_files(self):
        # Keeps the guard from passing vacuously: a broken glob or a dropped
        # root would scan nothing and report no offenders.
        # One known file per root, so dropping any root fails here.
        scanned = {path.relative_to(REPO_ROOT).as_posix() for path in _shipped_python_files()}
        for expected in ("website/models/person.py", "website/admin/utils.py",
                         "makeabilitylab/settings.py", "image_cropping/fields.py",
                         "sortedm2m_filter_horizontal_widget/forms.py",
                         "ckeditor_uploader/fields.py", "scripts/preflight_settings.py",
                         "manage.py"):
            self.assertIn(expected, scanned)
        skipped = [name for name in scanned if SKIP_DIRS.intersection(name.split("/")[:-1])]
        self.assertEqual(skipped, [], f"{sorted(SKIP_DIRS)} must be skipped")

    def test_every_shipped_root_exists(self):
        missing = [name for name in SHIPPED_ROOTS if not (REPO_ROOT / name).exists()]
        self.assertEqual(missing, [], "A listed root is gone; update SHIPPED_ROOTS.")
