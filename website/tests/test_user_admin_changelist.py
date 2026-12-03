"""
Tests for the Users changelist in the admin (/admin/auth/user/).

The list shows each account's access at a glance, so a deactivated account or
an unexpected superuser is visible without opening every row.
"""

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.urls import reverse

from website.admin.admin_site import MakeabilityLabUserAdmin
from website.tests.base import DatabaseTestCase


class UserChangelistColumnsTests(DatabaseTestCase):

    def setUp(self):
        super().setUp()
        User = get_user_model()
        self.superuser = User.objects.create_superuser(username="root", password="pw")
        self.inactive = User.objects.create_user(
            username="old-shared", password="pw", is_staff=True, is_active=False)
        self.editor = User.objects.create_user(username="ed", password="pw", is_staff=True)
        for name in ("Editors", "Reviewers"):
            self.editor.groups.add(Group.objects.create(name=name))
        self.client.force_login(self.superuser)

    def test_list_shows_access_columns(self):
        for column in ("is_active", "is_staff", "is_superuser", "group_names", "last_login"):
            self.assertIn(column, MakeabilityLabUserAdmin.list_display)

    def test_changelist_renders_active_and_group_columns(self):
        response = self.client.get(reverse("admin:auth_user_changelist"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "column-is_active")
        self.assertContains(response, "column-is_superuser")
        self.assertContains(response, "column-last_login")
        self.assertContains(response, "Editors, Reviewers")

    def test_group_names_are_sorted_and_empty_is_a_dash(self):
        user_admin = MakeabilityLabUserAdmin(get_user_model(), None)
        self.assertEqual(user_admin.group_names(self.editor), "Editors, Reviewers")
        self.assertEqual(user_admin.group_names(self.inactive), "-")

    def test_groups_are_prefetched_not_queried_per_row(self):
        User = get_user_model()
        url = reverse("admin:auth_user_changelist")
        baseline = self._count_queries(url)
        for i in range(5):
            User.objects.create_user(username=f"extra{i}", password="pw", is_staff=True)
        self.assertEqual(self._count_queries(url), baseline)

    def _count_queries(self, url):
        """Number of SQL queries one GET of ``url`` issues."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.client.get(url).status_code, 200)
        return len(queries)
