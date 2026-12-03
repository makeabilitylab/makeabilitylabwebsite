"""
The two "automatically closing ProjectRole" log lines record ids, not names.

``debug.log`` lives in the web-served media tree, so its contents should be
the minimum needed to debug: database ids identify the rows exactly and can be
looked up in /admin. ``ProjectRole.__str__`` starts with the project's name and
the person's full name, so interpolating the role (or the person) would put
both into the log. ``Position.save()`` already logs ids; these pin the other
two places that close roles.
"""

from datetime import date

from django.core.management import call_command

from website.models import Position, ProjectRole
from website.models.position import Title
from website.tests.base import DatabaseTestCase

PROJECT_NAME = "Zorvantle Quillspar"
FIRST, LAST = "Ombrelyn", "Vashquade"

# Explicit primary keys for the project and the role. Left to the sequences, a
# role, a project and a person created first in a fresh test DB all get pk 1,
# and a line that printed one id in another's slot would still pass. The person
# keeps its sequence pk (Person.save() looks up an existing row whenever pk is
# set); _open_role asserts the three differ.
PROJECT_PK, ROLE_PK = 7301, 7503


class AutoCloseLogRedactionTests(DatabaseTestCase):

    def setUp(self):
        self.project = self.make_project(name=PROJECT_NAME, short_name="zorvantle",
                                         pk=PROJECT_PK)
        self.person = self.make_person(first_name=FIRST, last_name=LAST)

    def _open_role(self):
        role = ProjectRole.objects.create(
            pk=ROLE_PK, person=self.person, project=self.project,
            start_date=date(2019, 1, 1),
        )
        self.assertEqual(len({role.pk, self.project.pk, self.person.pk}), 3,
                         "fixture ids must differ for the id checks to mean anything")
        return role

    def _ids_phrase(self, role):
        """The exact ids a reader needs to find the rows in /admin."""
        return (f"ProjectRole: {role.pk} (Project: {self.project.pk}) "
                f"for Person: {self.person.pk} ")

    def _assert_no_names(self, records):
        text = "\n".join(r.getMessage() for r in records)
        for name in (PROJECT_NAME, FIRST, LAST, self.project.short_name):
            self.assertNotIn(name.lower(), text.lower())

    def test_auto_close_command_logs_no_project_or_person_names(self):
        # The position ends first, so Position.save() finds no open role yet and
        # the command is the one that closes it.
        Position.objects.create(
            person=self.person, title=Title.UGRAD, school="University of Washington",
            start_date=date(2018, 1, 1), end_date=date(2020, 6, 1),
        )
        role = self._open_role()

        with self.assertLogs(
            "website.management.commands.auto_close_project_roles", "INFO"
        ) as logs:
            call_command("auto_close_project_roles")

        role.refresh_from_db()
        self.assertEqual(role.end_date, date(2020, 6, 1))
        closing = [r for r in logs.records if "closing" in r.getMessage().lower()]
        self.assertEqual(len(closing), 1)
        self.assertIn(self._ids_phrase(role), closing[0].getMessage())
        self._assert_no_names(logs.records)

    def test_project_save_auto_close_logs_no_project_or_person_names(self):
        role = self._open_role()
        self.project.end_date = date(2021, 3, 1)

        with self.assertLogs("website.models.project", "INFO") as logs:
            self.project.save()

        role.refresh_from_db()
        self.assertEqual(role.end_date, date(2021, 3, 1))
        closing = [r for r in logs.records if "closing" in r.getMessage().lower()]
        self.assertEqual(len(closing), 1)
        self.assertIn(self._ids_phrase(role), closing[0].getMessage())
        self._assert_no_names(logs.records)
