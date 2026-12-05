"""
Tests for ProjectUmbrella.short_name validation (issue #1488).

The Projects page joins each card's umbrella short names with "|" and the
client-side filter splits on it (see test_project_listing_filter.py). A short
name containing "|" would split into two bogus topics and never match its own
filter button, so the model rejects it at the only place one can be entered:
the admin form.
"""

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
