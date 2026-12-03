"""
Tests that admin bulk actions and funding figures respect the account tiers.

Django offers a bulk action to anyone who can open the changelist unless the
action declares ``permissions=[...]``. Contributors can *view* publications but
not change them, so an undeclared action would let them edit rows in bulk.
These tests use the real Editors/Contributors groups built by
``setup_admin_groups`` (see docs/ADMIN_USERS_AND_GROUPS.md).
"""

from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.management import call_command
from django.urls import reverse

from website.models import Banner, Keyword, Publication, Sponsor
from website.tests.base import DatabaseTestCase


def _action_names(response):
    """Names offered in a changelist's action dropdown."""
    assert response.status_code == 200, response.status_code
    form = response.context["action_form"]
    if form is None:  # the admin hides the dropdown when no action is allowed
        return set()
    return {value for value, _ in form.fields["action"].choices if value}


class _GroupUsersMixin:

    def setUp(self):
        super().setUp()
        call_command("setup_admin_groups", verbosity=0)
        User = get_user_model()
        self.contributor = User.objects.create_user(username="contrib", password="pw", is_staff=True)
        self.contributor.groups.add(Group.objects.get(name="Contributors"))
        self.editor = User.objects.create_user(username="ed", password="pw", is_staff=True)
        self.editor.groups.add(Group.objects.get(name="Editors"))
        self.superuser = User.objects.create_superuser(username="root", password="pw")


class PublicationActionPermissionTests(_GroupUsersMixin, DatabaseTestCase):

    def setUp(self):
        super().setUp()
        self.pub = self.make_publication(peer_reviewed=False)
        self.url = reverse("admin:website_publication_changelist")

    def _post_action(self, action):
        return self.client.post(self.url, {"action": action, ACTION_CHECKBOX_NAME: [self.pub.pk]})

    def test_contributor_is_not_offered_the_editing_actions(self):
        self.client.force_login(self.contributor)
        names = _action_names(self.client.get(self.url))
        self.assertNotIn("mark_peer_reviewed", names)
        self.assertNotIn("unmark_peer_reviewed", names)
        # Exporting is read-only, so it stays available to anyone who can view.
        self.assertIn("export_as_bibtex", names)

    def test_contributor_cannot_run_an_editing_action_by_posting_it(self):
        self.client.force_login(self.contributor)
        self._post_action("mark_peer_reviewed")
        self.assertFalse(Publication.objects.get(pk=self.pub.pk).peer_reviewed)

    def test_editor_can_still_run_it(self):
        self.client.force_login(self.editor)
        self.assertIn("mark_peer_reviewed", _action_names(self.client.get(self.url)))
        self._post_action("mark_peer_reviewed")
        self.assertTrue(Publication.objects.get(pk=self.pub.pk).peer_reviewed)


class ViewOnlyActionTests(_GroupUsersMixin, DatabaseTestCase):
    """An account with only `view` on a model gets none of its editing actions."""

    def _viewer(self, model_name):
        user = get_user_model().objects.create_user(
            username=f"view_{model_name}", password="pw", is_staff=True)
        user.user_permissions.add(Permission.objects.get(
            codename=f"view_{model_name}", content_type__app_label="website"))
        return user

    def test_banner_actions(self):
        Banner.objects.create(title="b")
        self.client.force_login(self._viewer("banner"))
        names = _action_names(self.client.get(reverse("admin:website_banner_changelist")))
        self.assertEqual(
            names & {"add_to_landing_page", "remove_from_landing_page", "mark_favorite", "unmark_favorite"},
            set())

    def test_project_actions(self):
        self.make_project()
        self.client.force_login(self._viewer("project"))
        names = _action_names(self.client.get(reverse("admin:website_project_changelist")))
        self.assertEqual(names & {"make_public", "make_private"}, set())


class KeywordMergePermissionTests(_GroupUsersMixin, DatabaseTestCase):
    """Merging deletes keywords, so change permission alone must not be enough."""

    def setUp(self):
        super().setUp()
        Keyword.objects.create(keyword="a11y")
        self.url = reverse("admin:website_keyword_changelist")

    def _user_with(self, *codenames):
        user = get_user_model().objects.create_user(
            username="_".join(codenames), password="pw", is_staff=True)
        for codename in codenames:
            user.user_permissions.add(Permission.objects.get(
                codename=codename, content_type__app_label="website"))
        return user

    def test_change_without_delete_is_not_offered_merge(self):
        self.client.force_login(self._user_with("view_keyword", "change_keyword"))
        self.assertNotIn("merge_keywords", _action_names(self.client.get(self.url)))

    def test_editor_with_change_and_delete_is_offered_merge(self):
        self.client.force_login(self.editor)
        self.assertIn("merge_keywords", _action_names(self.client.get(self.url)))


class SponsorFundingColumnTests(_GroupUsersMixin, DatabaseTestCase):
    """Funding totals are superuser-only, as on the Grant admin."""

    def setUp(self):
        super().setUp()
        Sponsor.objects.create(name="Example Foundation", short_name="EF")
        self.url = reverse("admin:website_sponsor_changelist")

    def test_editor_does_not_see_total_funding(self):
        self.client.force_login(self.editor)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Total Funding")

    def test_superuser_sees_total_funding(self):
        self.client.force_login(self.superuser)
        self.assertContains(self.client.get(self.url), "Total Funding")
