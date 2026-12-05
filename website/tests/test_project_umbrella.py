"""
Tests for ProjectUmbrella.short_name validation (issue #1488).

The Projects page joins each card's umbrella short names with "|" and the
client-side filter splits on it (see test_project_listing_filter.py). A short
name containing "|" would split into two bogus topics and never match its own
filter button, so the model rejects it at the only place one can be entered:
the admin form.
"""

from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase
from django.urls import reverse

from website.models import ProjectUmbrella
from website.tests.base import DatabaseTestCase


class ShortNameDelimiterValidationTests(SimpleTestCase):
    """full_clean() rejects the topic delimiter and nothing else."""

    def test_pipe_in_short_name_is_rejected_on_the_field(self):
        umbrella = ProjectUmbrella(name="AR and VR", short_name="AR|VR")
        with self.assertRaises(ValidationError) as ctx:
            umbrella.full_clean()
        self.assertIn("short_name", ctx.exception.message_dict)
        message = " ".join(ctx.exception.message_dict["short_name"])
        self.assertIn('"|"', message)
        self.assertIn("AR/VR", message)  # suggests the safe alternative

    def test_delimiter_error_is_merged_with_other_field_errors(self):
        # The delimiter error is added to, not substituted for, the errors
        # from the stock field validation (#1488 review 2).
        umbrella = ProjectUmbrella(name="x" * 300, short_name="A|B")
        with self.assertRaises(ValidationError) as ctx:
            umbrella.full_clean()
        self.assertIn("name", ctx.exception.message_dict)
        self.assertIn("short_name", ctx.exception.message_dict)

    def test_direct_clean_fields_call_honours_exclude(self):
        # Called directly, exclude may be None or a list (full_clean() always
        # passes a set), and it must reach the stock field validation too.
        with self.assertRaises(ValidationError) as ctx:
            ProjectUmbrella(name="n", short_name="A|B").clean_fields()
        self.assertIn("short_name", ctx.exception.message_dict)
        ProjectUmbrella(name="n", short_name="A|B").clean_fields(exclude=["short_name"])
        ProjectUmbrella(name="x" * 300, short_name="A/B").clean_fields(exclude=["name"])

    def test_missing_short_name_gives_only_the_field_error(self):
        # None and "" fail the field's own validation; the delimiter check
        # must not crash on them or pile its message on top.
        for short_name in (None, ""):
            with self.subTest(short_name=short_name):
                umbrella = ProjectUmbrella(name="n", short_name=short_name)
                with self.assertRaises(ValidationError) as ctx:
                    umbrella.full_clean()
                self.assertEqual(len(ctx.exception.message_dict["short_name"]), 1)
                self.assertNotIn('"|"', ctx.exception.message_dict["short_name"][0])

    def test_ordinary_short_names_are_accepted(self):
        # Pin against over-rejecting: slashes, spaces and hyphens all occur in
        # real topic names and are safe in the joined attribute.
        for short_name in ("Maker/Design Tools", "Augmented Reality", "E-Textiles", "AR/VR"):
            with self.subTest(short_name=short_name):
                ProjectUmbrella(name=short_name, short_name=short_name).full_clean()


class ShortNameDelimiterAdminTests(DatabaseTestCase):
    """The umbrella add view shows the error on the field and saves nothing."""

    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("admin", "", "pw"))

    def test_admin_add_with_pipe_shows_field_error_and_creates_nothing(self):
        prefix = "Project_project_umbrellas"  # ProjectInline's formset prefix
        response = self.client.post(reverse("admin:website_projectumbrella_add"), {
            "name": "AR and VR",
            "short_name": "AR|VR",
            f"{prefix}-TOTAL_FORMS": "0",
            f"{prefix}-INITIAL_FORMS": "0",
            f"{prefix}-MIN_NUM_FORMS": "0",
            f"{prefix}-MAX_NUM_FORMS": "1000",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("short_name", response.context["adminform"].form.errors)
        self.assertFalse(ProjectUmbrella.objects.exists())

    def test_admin_popup_add_with_pipe_shows_field_error_and_creates_nothing(self):
        # The "+" next to the umbrellas field on Project, Publication, Talk,
        # Poster and Grant opens this same add view as a popup.
        data = dict(self._add_data("AR|VR"), _popup="1", _to_field="id")
        response = self.client.post(reverse("admin:website_projectumbrella_add"), data)
        self.assertEqual(response.status_code, 200)
        self.assertIn("short_name", response.context["adminform"].form.errors)
        self.assertFalse(ProjectUmbrella.objects.exists())

    def test_stored_pipe_is_not_reported_when_submitted_value_is_invalid(self):
        # A row saved with "|" before this check existed, edited with a blank
        # short name: the form should report only the blank field, not the
        # stored value's "|".
        umbrella = ProjectUmbrella.objects.create(name="Old", short_name="A|B")
        response = self.client.post(
            reverse("admin:website_projectumbrella_change", args=[umbrella.pk]),
            self._add_data(""))
        self.assertEqual(response.status_code, 200)
        errors = response.context["adminform"].form.errors["short_name"]
        self.assertEqual(len(errors), 1)
        self.assertNotIn('"|"', errors[0])

    @staticmethod
    def _add_data(short_name):
        prefix = "Project_project_umbrellas"  # ProjectInline's formset prefix
        return {
            "name": "AR and VR",
            "short_name": short_name,
            f"{prefix}-TOTAL_FORMS": "0",
            f"{prefix}-INITIAL_FORMS": "0",
            f"{prefix}-MIN_NUM_FORMS": "0",
            f"{prefix}-MAX_NUM_FORMS": "1000",
        }


class ShortNameExcludedFormTests(DatabaseTestCase):
    """A form that leaves short_name out does not validate it (#1488 review)."""

    def test_form_without_short_name_can_edit_a_row_with_a_stored_pipe(self):
        class NameOnlyForm(forms.ModelForm):
            class Meta:
                model = ProjectUmbrella
                fields = ["name"]

        umbrella = ProjectUmbrella.objects.create(name="Old", short_name="A|B")
        form = NameOnlyForm(data={"name": "New"}, instance=umbrella)
        self.assertTrue(form.is_valid(), form.errors)
