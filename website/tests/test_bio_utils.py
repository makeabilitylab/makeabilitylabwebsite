"""
Tests for website.utils.bio_utils.auto_generate_bio and its helpers.

Most tests use mocks rather than real Person/Position records so they don't
have to navigate Person.save() side-effects (random image assignment, file
I/O); the unit under test is pure presentation logic. MemberBioVisibilityTests
is the exception: a DB-backed regression test that renders the real member page.
"""

from datetime import date, timedelta
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from django.urls import reverse

from website.models import Position, Project, ProjectRole
from website.models.position import Title
from website.tests.base import DatabaseTestCase
from website.utils.bio_utils import (
    _join_with_oxford_comma,
    auto_generate_bio,
    humanize_duration,
)


# --- Mock fixtures ---------------------------------------------------------


class FakeQuerySet:
    """Minimal stand-in for a Django QuerySet with the methods auto-bio uses."""

    def __init__(self, items):
        self._items = list(items)

    def count(self):
        return len(self._items)

    def __iter__(self):
        return iter(self._items)

    def __getitem__(self, key):
        return self._items[key]


def _make_person(
    *,
    first_name="Jon",
    last_name="Doe",
    url_name="jondoe",
    has_started=True,
    is_current_member=False,
    is_alumni_member=False,
    is_current_collaborator=False,
    is_past_collaborator=False,
    is_active=False,
    current_title="PhD Student",
    latest_position=None,
    publications=0,
    projects=None,
    mentors=None,
    mentees=None,
    total_time_as_member=None,
):
    """Build a mock Person exposing only the attributes auto_generate_bio reads."""
    # If the caller indicates the person has started, default to a non-None
    # latest_position so the "no positions at all" early-return doesn't
    # short-circuit the role-branch tests. Callers exercising the no-position
    # case pass has_started=False and leave latest_position as None.
    if latest_position is None and has_started:
        latest_position = _make_position(
            start_date=date(2020, 1, 1), title=current_title
        )

    person = MagicMock(name=f"Person({first_name} {last_name})")
    person.first_name = first_name
    person.last_name = last_name
    person.get_full_name.return_value = f"{first_name} {last_name}"
    person.get_url_name.return_value = url_name
    person.has_started = has_started
    person.is_current_member = is_current_member
    person.is_alumni_member = is_alumni_member
    person.is_current_collaborator = is_current_collaborator
    person.is_past_collaborator = is_past_collaborator
    person.is_active = is_active
    person.get_current_title = current_title
    person.get_latest_position = latest_position
    person.get_total_time_as_member = total_time_as_member
    person.get_projects = projects or []

    publication_set = MagicMock()
    publication_set.exists.return_value = publications > 0
    publication_set.count.return_value = publications
    person.publication_set = publication_set

    person.get_grad_mentors.return_value = FakeQuerySet(mentors or [])
    person.get_mentees.return_value = FakeQuerySet(mentees or [])
    return person


def _make_link_person(first_name, last_name, url_name):
    p = MagicMock()
    p.get_full_name.return_value = f"{first_name} {last_name}"
    p.get_url_name.return_value = url_name
    return p


def _make_project(name, short_name, is_visible=True):
    p = MagicMock()
    p.name = name
    p.short_name = short_name
    p.is_visible = is_visible
    return p


def _make_position(start_date=None, end_date=None, title="PhD Student"):
    pos = MagicMock()
    pos.start_date = start_date
    pos.end_date = end_date
    pos.title = title
    return pos


# --- Role-sentence reachability matrix -------------------------------------


class RoleSentenceTests(SimpleTestCase):
    """One test per branch of _role_sentence."""

    def test_no_position_no_publication_returns_empty(self):
        """
        Regression for #1258: a Person with no Position records AND no
        publications must produce an empty bio, not "will be joining…".
        """
        person = _make_person(has_started=False, publications=0)
        self.assertEqual(auto_generate_bio(person), "")

    def test_no_position_with_publication_says_has_published(self):
        person = _make_person(has_started=False, publications=3)
        bio = auto_generate_bio(person)
        self.assertIn("Jon Doe has published with the Makeability Lab.", bio)
        # Contributions sentence follows.
        self.assertIn("3 publications", bio)

    def test_future_member_says_will_be_joining_with_pretty_date(self):
        future_pos = _make_position(start_date=date(2026, 9, 15))
        person = _make_person(has_started=False, latest_position=future_pos)
        bio = auto_generate_bio(person)
        self.assertEqual(
            bio,
            "Jon Doe will be joining the Makeability Lab on Sep 2026.",
        )

    def test_current_member_with_duration(self):
        person = _make_person(
            is_current_member=True,
            is_active=True,
            current_title="PhD Student",
            total_time_as_member=timedelta(days=int(365 * 3 + 180)),
        )
        bio = auto_generate_bio(person)
        self.assertIn(
            "Jon Doe is currently a PhD Student in the Makeability Lab.", bio
        )
        self.assertIn("Jon has been in the lab for", bio)
        self.assertIn("years.", bio)

    def test_current_member_without_duration_omits_duration_sentence(self):
        person = _make_person(
            is_current_member=True,
            is_active=True,
            current_title="PhD Student",
            total_time_as_member=None,
        )
        bio = auto_generate_bio(person)
        self.assertEqual(
            bio, "Jon Doe is currently a PhD Student in the Makeability Lab."
        )

    def test_current_member_ms_uses_an_article(self):
        person = _make_person(
            is_current_member=True,
            is_active=True,
            current_title="MS Student",
            total_time_as_member=None,
        )
        bio = auto_generate_bio(person)
        self.assertIn("is currently an MS Student", bio)

    @patch("website.utils.bio_utils._get_earliest_member_position")
    @patch("website.utils.bio_utils._get_latest_member_position")
    def test_alumni_member_branch(self, mock_latest, mock_earliest):
        pos = _make_position(
            start_date=date(2018, 9, 1),
            end_date=date(2024, 3, 15),
            title="PhD Student",
        )
        mock_latest.return_value = pos
        mock_earliest.return_value = pos
        person = _make_person(
            is_alumni_member=True,
            current_title="PhD Student",
            total_time_as_member=timedelta(days=int(365 * 5.5)),
        )
        bio = auto_generate_bio(person)
        self.assertIn("Jon Doe was a PhD Student in the Makeability Lab", bio)
        self.assertIn("(Sep 2018 to Mar 2024).", bio)
        # Duration appears between the title and the date range.
        self.assertIn("years (Sep 2018 to Mar 2024).", bio)

    @patch("website.utils.bio_utils._get_earliest_member_position")
    @patch("website.utils.bio_utils._get_latest_member_position")
    def test_alumni_member_now_collaborator_gets_two_sentences(
        self, mock_latest, mock_earliest
    ):
        """
        Pre-fix bug: a former member who later became a current collaborator
        was described as "was a Collaborator … (… to present)". Now the
        first sentence anchors on the latest MEMBER position, and the
        current collaborator status is a separate trailing sentence.
        """
        pos = _make_position(
            start_date=date(2018, 9, 1),
            end_date=date(2024, 3, 15),
            title="PhD Student",
        )
        mock_latest.return_value = pos
        mock_earliest.return_value = pos
        person = _make_person(
            is_alumni_member=True,
            is_current_collaborator=True,
            current_title="Collaborator",
            total_time_as_member=timedelta(days=int(365 * 5.5)),
        )
        bio = auto_generate_bio(person)
        self.assertIn(
            "Jon Doe was a PhD Student in the Makeability Lab", bio
        )
        self.assertIn("(Sep 2018 to Mar 2024).", bio)
        self.assertIn(
            "Jon is currently a collaborator with the Makeability Lab.", bio
        )
        # The first sentence must NOT say "Collaborator" (the title attribute
        # of get_latest_position would say that — bug we're guarding against).
        self.assertNotIn("was a Collaborator", bio)
        self.assertNotIn("to present", bio)

    def test_current_collaborator(self):
        person = _make_person(
            is_current_collaborator=True, is_active=True
        )
        bio = auto_generate_bio(person)
        self.assertEqual(
            bio, "Jon Doe is a collaborator with the Makeability Lab."
        )

    def test_past_collaborator(self):
        person = _make_person(is_past_collaborator=True)
        bio = auto_generate_bio(person)
        self.assertEqual(
            bio, "Jon Doe was a collaborator with the Makeability Lab."
        )


# --- Contributions sentence ------------------------------------------------


class ContributionsSentenceTests(SimpleTestCase):
    """Shape of the projects/publications sentence."""

    def test_pubs_only_singular(self):
        person = _make_person(has_started=False, publications=1)
        bio = auto_generate_bio(person)
        self.assertIn("They contributed to 1 publication.", bio)

    def test_pubs_only_plural(self):
        person = _make_person(has_started=False, publications=5)
        bio = auto_generate_bio(person)
        self.assertIn("They contributed to 5 publications.", bio)

    def test_one_project_no_pubs(self):
        proj = _make_project("Sound Watch", "soundwatch")
        person = _make_person(
            is_current_member=True,
            is_active=True,
            current_title="PhD Student",
            projects=[proj],
        )
        bio = auto_generate_bio(person)
        self.assertIn("They contributed to a project called <a href=", bio)
        self.assertIn(">Sound Watch</a>.", bio)

    def test_hidden_projects_are_not_named(self):
        """Hidden (private) projects must not leak into the public bio."""
        # The hidden projects sort BEFORE the visible one, so an implementation
        # that filters the count but takes names from the unfiltered sorted
        # list would name a hidden project here.
        projs = [
            _make_project("Zulu Public", "zulupublic"),
            _make_project("Alpha Hidden", "alphahidden", is_visible=False),
            _make_project("Bravo Unset", "bravounset", is_visible=None),
        ]
        person = _make_person(
            is_current_member=True,
            is_active=True,
            current_title="Undergrad",
            projects=projs,
        )
        bio = auto_generate_bio(person)
        self.assertIn("a project called <a href=", bio)
        self.assertIn(">Zulu Public</a>", bio)
        self.assertNotIn("Alpha Hidden", bio)
        self.assertNotIn("Bravo Unset", bio)

    def test_hidden_projects_excluded_from_multi_project_count(self):
        """Count and names on the multi-project path ignore hidden projects."""
        projs = [
            _make_project("Alpha Hidden", "alphahidden", is_visible=False),
            _make_project("Mike Public", "mikepublic"),
            _make_project("Zulu Public", "zulupublic"),
        ]
        person = _make_person(
            is_current_member=True,
            is_active=True,
            current_title="Undergrad",
            projects=projs,
        )
        bio = auto_generate_bio(person)
        self.assertIn("2 projects:", bio)
        self.assertIn(">Mike Public</a>", bio)
        self.assertIn(">Zulu Public</a>", bio)
        self.assertNotIn("Alpha Hidden", bio)

    def test_only_hidden_projects_and_no_pubs_has_no_contributions(self):
        person = _make_person(
            is_current_member=True,
            is_active=True,
            current_title="Undergrad",
            projects=[_make_project("Secret", "secret", is_visible=False)],
        )
        bio = auto_generate_bio(person)
        self.assertNotIn("contributed to", bio)
        self.assertNotIn("Secret", bio)

    def test_two_projects_uses_and(self):
        projs = [
            _make_project("Alpha", "alpha"),
            _make_project("Beta", "beta"),
        ]
        person = _make_person(
            is_current_member=True,
            is_active=True,
            current_title="PhD Student",
            projects=projs,
        )
        bio = auto_generate_bio(person)
        self.assertIn("They contributed to 2 projects:", bio)
        self.assertIn(">Alpha</a> and <a", bio)

    def test_three_projects_uses_oxford_comma(self):
        projs = [
            _make_project("Alpha", "alpha"),
            _make_project("Beta", "beta"),
            _make_project("Gamma", "gamma"),
        ]
        person = _make_person(
            is_current_member=True,
            is_active=True,
            current_title="PhD Student",
            projects=projs,
        )
        bio = auto_generate_bio(person)
        self.assertIn("3 projects:", bio)
        # Oxford comma + "and" before the last item.
        self.assertIn(">Beta</a>, and <a", bio)

    def test_four_or_more_projects_uses_including(self):
        projs = [_make_project(f"P{c}", f"p{c}") for c in "abcdef"]
        person = _make_person(
            is_current_member=True,
            is_active=True,
            current_title="PhD Student",
            projects=projs,
        )
        bio = auto_generate_bio(person)
        self.assertIn(f"{len(projs)} projects, including", bio)

    def test_project_and_pubs_joined_with_as_well_as(self):
        proj = _make_project("Alpha", "alpha")
        person = _make_person(
            is_current_member=True,
            is_active=True,
            current_title="PhD Student",
            projects=[proj],
            publications=4,
        )
        bio = auto_generate_bio(person)
        self.assertIn("as well as 4 publications.", bio)


# --- Mentor / mentee sentences --------------------------------------------


class MentorMenteeSentenceTests(SimpleTestCase):
    def test_no_mentors_no_mentees_no_sentence(self):
        person = _make_person(
            is_current_member=True, is_active=True, current_title="PhD Student"
        )
        bio = auto_generate_bio(person)
        self.assertNotIn("mentored", bio)

    def test_mentor_sentence_active_uses_is(self):
        m = _make_link_person("Alice", "Smith", "alicesmith")
        person = _make_person(
            is_current_member=True,
            is_active=True,
            current_title="PhD Student",
            mentors=[m],
        )
        bio = auto_generate_bio(person)
        self.assertIn("Jon is mentored by", bio)
        self.assertIn(">Alice Smith</a>.", bio)

    @patch("website.utils.bio_utils._get_earliest_member_position")
    @patch("website.utils.bio_utils._get_latest_member_position")
    def test_mentor_sentence_inactive_uses_was(self, mock_latest, mock_earliest):
        pos = _make_position(
            start_date=date(2018, 9, 1),
            end_date=date(2024, 3, 15),
            title="PhD Student",
        )
        mock_latest.return_value = pos
        mock_earliest.return_value = pos
        m = _make_link_person("Alice", "Smith", "alicesmith")
        person = _make_person(
            is_alumni_member=True,
            is_active=False,
            current_title="PhD Student",
            mentors=[m],
        )
        bio = auto_generate_bio(person)
        self.assertIn("Jon was mentored by", bio)

    def test_mentor_sentence_multiple_uses_oxford_comma(self):
        mentors = [
            _make_link_person("Alice", "Smith", "alicesmith"),
            _make_link_person("Bob", "Jones", "bobjones"),
            _make_link_person("Carol", "Lee", "carollee"),
        ]
        person = _make_person(
            is_current_member=True,
            is_active=True,
            current_title="PhD Student",
            mentors=mentors,
        )
        bio = auto_generate_bio(person)
        self.assertIn("Jon is mentored by", bio)
        self.assertIn(", and ", bio)

    def test_mentee_member_uses_during_their_time_intro(self):
        person = _make_person(
            is_current_member=True,
            is_active=True,
            current_title="PhD Student",
            mentees=[_make_link_person("Mia", "X", "miax")],
        )
        bio = auto_generate_bio(person)
        self.assertIn(
            "During their time in the lab, Jon mentored 1 Makeability Lab student",
            bio,
        )

    def test_mentee_collaborator_uses_has_mentored_intro(self):
        person = _make_person(
            is_current_collaborator=True,
            is_active=True,
            mentees=[_make_link_person("Mia", "X", "miax")],
        )
        bio = auto_generate_bio(person)
        self.assertNotIn("During their time in the lab", bio)
        self.assertIn("Jon has mentored 1 Makeability Lab student", bio)

    def test_mentee_count_three_uses_colon(self):
        mentees = [
            _make_link_person("Mia", "X", "miax"),
            _make_link_person("Noah", "Y", "noahy"),
            _make_link_person("Olivia", "Z", "oliviaz"),
        ]
        person = _make_person(
            is_current_member=True,
            is_active=True,
            current_title="PhD Student",
            mentees=mentees,
        )
        bio = auto_generate_bio(person)
        self.assertIn("mentored 3 Makeability Lab students:", bio)

    def test_mentee_count_more_than_three_uses_including(self):
        mentees = [
            _make_link_person(f"M{i}", "X", f"m{i}x") for i in range(10)
        ]
        person = _make_person(
            is_current_member=True,
            is_active=True,
            current_title="PhD Student",
            mentees=mentees,
        )
        bio = auto_generate_bio(person)
        self.assertIn("mentored 10 Makeability Lab students, including", bio)


# --- HTML escaping ---------------------------------------------------------


class HtmlEscapingTests(SimpleTestCase):
    """Defensive: free-text spliced into anchor tags must be escaped."""

    def test_person_name_with_angle_brackets_is_escaped(self):
        person = _make_person(
            first_name="<script>",
            last_name="Doe",
            is_current_member=True,
            is_active=True,
            current_title="PhD Student",
        )
        bio = auto_generate_bio(person)
        self.assertNotIn("<script>", bio)
        self.assertIn("&lt;script&gt;", bio)

    def test_project_name_with_html_is_escaped(self):
        person = _make_person(
            is_current_member=True,
            is_active=True,
            current_title="PhD Student",
            projects=[_make_project("Bad <Project>", "badproject")],
        )
        bio = auto_generate_bio(person)
        self.assertNotIn("<Project>", bio)
        self.assertIn("Bad &lt;Project&gt;", bio)


# --- Helpers ---------------------------------------------------------------


class JoinWithOxfordCommaTests(SimpleTestCase):
    def test_empty(self):
        self.assertEqual(_join_with_oxford_comma([]), "")

    def test_one(self):
        self.assertEqual(_join_with_oxford_comma(["A"]), "A")

    def test_two(self):
        self.assertEqual(_join_with_oxford_comma(["A", "B"]), "A and B")

    def test_three_uses_oxford_comma(self):
        self.assertEqual(
            _join_with_oxford_comma(["A", "B", "C"]), "A, B, and C"
        )

    def test_four_uses_oxford_comma(self):
        self.assertEqual(
            _join_with_oxford_comma(["A", "B", "C", "D"]), "A, B, C, and D"
        )


class HumanizeDurationTests(SimpleTestCase):
    def test_under_a_month(self):
        self.assertEqual(
            humanize_duration(timedelta(days=10)), "less than a month"
        )

    def test_one_month(self):
        self.assertEqual(humanize_duration(timedelta(days=30)), "1 month")

    def test_six_months(self):
        self.assertEqual(humanize_duration(timedelta(days=180)), "6 months")

    def test_one_and_a_half_years(self):
        self.assertEqual(
            humanize_duration(timedelta(days=int(365 * 1.5))), "1.5 years"
        )

    def test_returns_years_string_for_long_durations(self):
        # Exact float value depends on 30-day-month approximation; we only
        # assert the format here.
        result = humanize_duration(timedelta(days=365 * 5))
        self.assertTrue(
            result.endswith(" years"),
            msg=f"Expected a years string, got {result!r}",
        )


class MemberBioVisibilityTests(DatabaseTestCase):
    """DB-backed regression: the rendered member page never names a hidden project.

    Exercises the real Person.get_projects and the member view, which the
    mock-based tests above cannot. Covers the bio, the meta description built
    from it, and the projects grid.
    """

    def test_member_page_does_not_name_hidden_projects(self):
        person = self.make_person(first_name="Probe", last_name="Person")
        Position.objects.create(
            person=person, start_date=date(2020, 1, 1), title=Title.PHD_STUDENT
        )
        shown = self.make_project(name="Zq Shown", is_visible=True)
        hidden = self.make_project(name="Zq Hidden", is_visible=False)
        unset = self.make_project(name="Zq Unset", is_visible=True)
        # Legacy NULL row: update() bypasses Project.save()'s normalization.
        Project.objects.filter(pk=unset.pk).update(is_visible=None)
        for proj in (shown, hidden, unset):
            ProjectRole.objects.create(
                person=person, project=proj, start_date=date(2021, 1, 1)
            )
        person.refresh_from_db()

        response = self.client.get(
            reverse(
                "website:member_by_name",
                kwargs={"member_name": person.url_name},
            )
        )
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("a project called", html)
        self.assertIn("Zq Shown", html)
        self.assertNotIn("Zq Hidden", html)
        self.assertNotIn("Zq Unset", html)
