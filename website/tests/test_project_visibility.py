"""
Tests for the Project ``is_visible`` flag (issue #1300).

Visibility used to be an implicit "has a thumbnail AND a publication" heuristic
duplicated across views and templates. It's now a single editor-controlled flag:
new projects start private, and a one-shot backfill preserves the visibility of
projects that predate the column. These tests pin:

  * new projects default to private (set in Project.save());
  * can_show_online() reflects is_visible;
  * the backfill resolves only legacy NULL rows and is idempotent;
  * the public gallery / landing page / individual page honor the flag, while
    logged-in staff can still preview a private project page.
"""

from datetime import date

from django.contrib.auth.models import User
from django.core.management import call_command
from django.urls import reverse

from website.models import Project
from website.models.project_role import ProjectRole
from website.tests.base import DatabaseTestCase


def _set_legacy_null(project):
    """
    Force a project's is_visible back to NULL to simulate a row that predates
    the column. Project.save() defaults new projects to False, so we write the
    NULL directly via the queryset (which bypasses save()).
    """
    Project.objects.filter(pk=project.pk).update(is_visible=None)
    project.refresh_from_db()


class ProjectVisibilityDefaultTests(DatabaseTestCase):
    """New projects are private by default; the default is set in save()."""

    def test_new_project_defaults_to_private(self):
        project = self.make_project(name="Fresh Project")
        self.assertFalse(project.is_visible)

    def test_explicit_visible_is_respected(self):
        project = self.make_project(name="Public Project", is_visible=True)
        self.assertTrue(project.is_visible)

    def test_save_does_not_override_existing_value(self):
        """Re-saving a project must not reset a manually-set visibility."""
        project = self.make_project(name="Toggled", is_visible=True)
        project.is_visible = False
        project.save()
        project.refresh_from_db()
        self.assertFalse(project.is_visible)

    def test_can_show_online_reflects_flag(self):
        visible = self.make_project(name="Shown", is_visible=True)
        hidden = self.make_project(name="Hidden", is_visible=False)
        self.assertTrue(visible.can_show_online())
        self.assertFalse(hidden.can_show_online())

    def test_can_show_online_treats_null_as_private(self):
        project = self.make_project(name="Legacy")
        _set_legacy_null(project)
        self.assertFalse(project.can_show_online())


class BackfillProjectVisibilityTests(DatabaseTestCase):
    """
    backfill_project_visibility resolves legacy NULL rows using the old
    thumbnail+publication criteria and leaves already-decided rows alone.
    """

    def _add_publication(self, project):
        pub = self.make_publication(title=f"Pub for {project.name}")
        pub.projects.add(project)
        return pub

    def test_null_with_thumbnail_and_pub_becomes_visible(self):
        project = self.make_project(name="Complete Legacy", with_thumbnail=True)
        self._add_publication(project)
        _set_legacy_null(project)

        call_command("backfill_project_visibility")
        project.refresh_from_db()
        self.assertTrue(project.is_visible)

    def test_null_missing_thumbnail_becomes_private(self):
        project = self.make_project(name="No Thumb Legacy")
        self._add_publication(project)
        _set_legacy_null(project)

        call_command("backfill_project_visibility")
        project.refresh_from_db()
        self.assertFalse(project.is_visible)

    def test_null_missing_publication_becomes_private(self):
        project = self.make_project(name="No Pub Legacy", with_thumbnail=True)
        _set_legacy_null(project)

        call_command("backfill_project_visibility")
        project.refresh_from_db()
        self.assertFalse(project.is_visible)

    def test_already_set_values_are_not_clobbered(self):
        """
        A complete project an admin deliberately hid (is_visible=False) must
        stay hidden across a backfill re-run — the command only touches NULLs.
        """
        project = self.make_project(
            name="Admin Hidden", with_thumbnail=True, is_visible=False
        )
        self._add_publication(project)

        call_command("backfill_project_visibility")
        project.refresh_from_db()
        self.assertFalse(project.is_visible)

    def test_dry_run_makes_no_changes(self):
        project = self.make_project(name="Dry Legacy", with_thumbnail=True)
        self._add_publication(project)
        _set_legacy_null(project)

        call_command("backfill_project_visibility", "--dry-run")
        project.refresh_from_db()
        self.assertIsNone(project.is_visible)


class ProjectListingVisibilityTests(DatabaseTestCase):
    """The public project gallery shows only is_visible=True projects."""

    def _make_listed_project(self, name, is_visible, end_date=None):
        project = self.make_project(
            name=name, with_thumbnail=True, is_visible=is_visible,
            start_date=date(2020, 1, 1), end_date=end_date,
        )
        pub = self.make_publication(title=f"Pub for {name}")
        pub.projects.add(project)
        return project

    def test_visible_active_project_appears(self):
        self._make_listed_project("Visible Active", is_visible=True)
        response = self.client.get(reverse("website:projects"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Visible Active")

    def test_private_project_hidden_even_with_thumbnail_and_pub(self):
        self._make_listed_project("Secret Active", is_visible=False)
        response = self.client.get(reverse("website:projects"))
        self.assertNotContains(response, "Secret Active")

    def test_visible_completed_project_appears(self):
        self._make_listed_project(
            "Visible Done", is_visible=True, end_date=date(2021, 1, 1)
        )
        response = self.client.get(reverse("website:projects"))
        self.assertContains(response, "Visible Done")

    def test_private_and_null_completed_projects_hidden(self):
        """The Past section is built by its own queryset (past_projects), so it
        needs its own check: a finished project that is private or a legacy
        NULL is not listed, while a visible finished one in the same response
        is."""
        self._make_listed_project(
            "Visible Done", is_visible=True, end_date=date(2021, 1, 1))
        for label, value in (("private", False), ("null", None)):
            with self.subTest(visibility=label):
                name = f"Zqxdone {label}"
                project = self._make_listed_project(
                    name, is_visible=True, end_date=date(2021, 1, 1))
                Project.objects.filter(pk=project.pk).update(is_visible=value)
                response = self.client.get(reverse("website:projects"))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "Visible Done")
                self.assertNotContains(response, name)
                self.assertNotContains(response, project.short_name)
                self.assertNotIn(project, response.context["past_projects"])


class LandingPageProjectVisibilityTests(DatabaseTestCase):
    """The landing page's "recent projects" grid shows only is_visible=True
    projects. It is queried in website/views/index.py, separately from the
    gallery, so the gallery tests above do not cover it."""

    def _make_active_project(self, name):
        return self.make_project(
            name=name, with_thumbnail=True, is_visible=True,
            start_date=date(2020, 1, 1),
        )

    def test_private_and_null_active_projects_hidden_from_landing_page(self):
        visible = self._make_active_project("Visible Landing")
        for label, value in (("private", False), ("null", None)):
            with self.subTest(visibility=label):
                name = f"Zqxlanding {label}"
                project = self._make_active_project(name)
                Project.objects.filter(pk=project.pk).update(is_visible=value)
                response = self.client.get(reverse("website:index"))
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "Visible Landing")
                self.assertIn(visible, response.context["projects"])
                self.assertNotContains(response, name)
                self.assertNotContains(response, project.short_name)
                self.assertNotIn(project, response.context["projects"])


class IndividualProjectPageVisibilityTests(DatabaseTestCase):
    """
    A private project's page 404s for the public but is previewable by staff.
    """

    def _make_project(self, is_visible):
        return self.make_project(
            name="Stealth Project", short_name="stealthproject",
            is_visible=is_visible, start_date=date(2020, 1, 1),
        )

    def test_private_project_404_for_anonymous(self):
        project = self._make_project(is_visible=False)
        response = self.client.get(
            reverse("website:project", kwargs={"project_name": project.short_name})
        )
        self.assertEqual(response.status_code, 404)

    def test_private_project_visible_to_staff(self):
        project = self._make_project(is_visible=False)
        staff = User.objects.create_user(
            username="admin", password="pw", is_staff=True
        )
        self.client.force_login(staff)
        response = self.client.get(
            reverse("website:project", kwargs={"project_name": project.short_name})
        )
        self.assertEqual(response.status_code, 200)
        # A preview of a private project is kept out of every cache.
        self.assertIn("no-store", response["Cache-Control"])

    def test_hidden_unknown_and_hidden_alias_raise_the_same_404(self):
        """Every not-found project page raises Http404 with the same message."""
        from django.contrib.auth.models import AnonymousUser
        from django.http import Http404
        from django.test import RequestFactory

        from website.models import ProjectAlias
        from website.views.project import project as project_view

        hidden = self._make_project(is_visible=False)
        ProjectAlias.objects.create(slug="stealtholdname", project=hidden)
        legacy = self.make_project(name="Legacy Message", short_name="legacymessage")
        _set_legacy_null(legacy)
        ProjectAlias.objects.create(slug="legacyoldname", project=legacy)

        messages = {}
        for label, slug in (("hidden", hidden.short_name),
                            ("unknown", "nosuchprojectanywhere"),
                            ("hidden alias", "stealtholdname"),
                            ("null", legacy.short_name),
                            ("null alias", "legacyoldname")):
            request = RequestFactory().get(f"/project/{slug}/")
            request.user = AnonymousUser()
            with self.assertRaises(Http404, msg=label) as ctx:
                project_view(request, slug)
            messages[label] = str(ctx.exception)

        self.assertEqual(len(set(messages.values())), 1, messages)

    def test_hidden_null_alias_and_unknown_404s_have_the_same_headers(self):
        """Through the full middleware stack, every not-found project page has
        the same status, headers and cookie names, under both URL prefixes."""
        from website.models import ProjectAlias

        hidden = self._make_project(is_visible=False)
        ProjectAlias.objects.create(slug="stealtholdname", project=hidden)
        legacy = self.make_project(name="Legacy Page", short_name="legacypage")
        _set_legacy_null(legacy)
        ProjectAlias.objects.create(slug="legacyoldpage", project=legacy)

        def status_and_headers(url):
            response = self.client.get(url)
            headers = {k: v for k, v in response.items() if k != "Content-Length"}
            # Cookies are not in items(); compare their names (values and
            # expiry differ between requests).
            return response.status_code, headers, sorted(response.cookies.keys())

        for prefix in ("project", "projects"):
            unknown = status_and_headers(f"/{prefix}/nosuchprojectanywhere/")
            self.assertEqual(unknown[0], 404)
            for label, slug in (("hidden", hidden.short_name),
                                ("null", legacy.short_name),
                                ("hidden alias", "stealtholdname"),
                                ("null alias", "legacyoldpage")):
                with self.subTest(prefix=prefix, case=label):
                    self.assertEqual(status_and_headers(f"/{prefix}/{slug}/"), unknown)

    def test_visible_project_200_for_anonymous(self):
        project = self._make_project(is_visible=True)
        response = self.client.get(
            reverse("website:project", kwargs={"project_name": project.short_name})
        )
        self.assertEqual(response.status_code, 200)
        # Never-cache is only for staff previews of private projects.
        self.assertNotIn("no-store", response.get("Cache-Control", ""))


# --- Secondary surfaces: nothing should mention a private project --------


class AwardVisibleProjectsTests(DatabaseTestCase):
    """Award.get_visible_projects (used by the public awards snippet) excludes private projects."""

    def test_only_visible_projects_returned(self):
        from website.models import Award
        visible = self.make_project(name="Award Visible", is_visible=True)
        private = self.make_project(name="Award Private", is_visible=False)
        award = Award.objects.create(title="Best Paper", date=date(2024, 1, 1))
        award.projects.add(visible, private)

        names = {p.name for p in award.get_visible_projects()}
        self.assertEqual(names, {"Award Visible"})


class PersonProjectsContribVisibilityTests(DatabaseTestCase):
    """get_projects_sorted_by_contrib (public People page) excludes private projects."""

    def _link(self, person, project):
        ProjectRole.objects.create(
            project=project, person=person, start_date=date(2024, 1, 1)
        )
        pub = self.make_publication(title=f"Pub {project.name}")
        pub.authors.add(person)
        pub.projects.add(project)

    def test_private_project_excluded(self):
        person = self.make_person(first_name="Grace", last_name="Hopper")
        visible = self.make_project(name="Contrib Visible", is_visible=True)
        private = self.make_project(name="Contrib Private", is_visible=False)
        self._link(person, visible)
        self._link(person, private)

        names = {p.name for p in person.get_projects_sorted_by_contrib()}
        self.assertEqual(names, {"Contrib Visible"})


class LandingBannerVisibilityTests(DatabaseTestCase):
    """get_landing_page_banners drops banners tied to a private project."""

    def test_private_project_banner_excluded_but_projectless_kept(self):
        from website.models import Banner
        from website.views.index import get_landing_page_banners

        private = self.make_project(name="Banner Private", is_visible=False)
        visible = self.make_project(name="Banner Visible", is_visible=True)
        private_banner = Banner.objects.create(
            title="Private Banner", landing_page=True, favorite=True, project=private
        )
        visible_banner = Banner.objects.create(
            title="Visible Banner", landing_page=True, favorite=True, project=visible
        )
        projectless_banner = Banner.objects.create(
            title="Projectless Banner", landing_page=True, favorite=True
        )

        returned = set(get_landing_page_banners(10))
        self.assertIn(visible_banner, returned)
        self.assertIn(projectless_banner, returned)
        self.assertNotIn(private_banner, returned)

    def test_null_visibility_project_banners_excluded(self):
        """A legacy NULL is not public: neither the favorite query nor the
        fill-up query may return a banner on such a project."""
        from website.models import Banner
        from website.views.index import get_landing_page_banners

        legacy = self.make_project(name="Banner Legacy Null")
        _set_legacy_null(legacy)
        favorite = Banner.objects.create(
            title="Legacy Favorite", landing_page=True, favorite=True, project=legacy)
        non_favorite = Banner.objects.create(
            title="Legacy Other", landing_page=True, favorite=False, project=legacy)

        returned = set(get_landing_page_banners(10))
        self.assertNotIn(favorite, returned)
        self.assertNotIn(non_favorite, returned)


class ProjectListingUmbrellaFilterVisibilityTests(DatabaseTestCase):
    """The umbrella filter counts/names only publicly-visible projects."""

    def test_private_project_excluded_from_umbrella_map(self):
        from website.models import ProjectUmbrella
        umbrella = ProjectUmbrella.objects.create(
            name="Accessibility", short_name="a11y"
        )
        for name, vis in [("U Visible", True), ("U Private", False)]:
            project = self.make_project(
                name=name, with_thumbnail=True, is_visible=vis,
                start_date=date(2020, 1, 1),
            )
            project.project_umbrellas.add(umbrella)
            pub = self.make_publication(title=f"Pub {name}")
            pub.projects.add(project)

        response = self.client.get(reverse("website:projects"))
        umbrella_map = response.context["map_project_umbrella_to_projects"]
        self.assertEqual(umbrella_map.get("a11y"), ["U Visible"])


class NewsItemRelatedProjectsVisibilityTests(DatabaseTestCase):
    """The news item page lists only publicly-visible related projects."""

    def test_private_related_project_hidden(self):
        visible = self.make_project(name="News Visible Proj", is_visible=True,
                                    start_date=date(2020, 1, 1))
        private = self.make_project(name="News Private Proj", is_visible=False,
                                    start_date=date(2020, 1, 1))
        news = self.make_news_item(title="A Discovery")
        news.project.add(visible, private)

        response = self.client.get(
            reverse("website:news_item_by_id", kwargs={"id": news.id})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "News Visible Proj")
        self.assertNotContains(response, "News Private Proj")


class RelatedProjectsVisibilityTests(DatabaseTestCase):
    """
    The related-project model methods return publicly visible projects only.

    The project page used to drop hidden candidates with a Python-side filter
    after the query; the filter now lives in the queryset, so a new caller of
    these methods can't leak a private or NULL project by forgetting it.
    """

    def setUp(self):
        self.main = self.make_project(name="Main Proj", is_visible=True,
                                      start_date=date(2020, 1, 1))
        self.visible = self.make_project(name="Rel Visible", is_visible=True,
                                         start_date=date(2020, 1, 1))
        self.private = self.make_project(name="Rel Private", is_visible=False,
                                         start_date=date(2020, 1, 1))
        self.null = self.make_project(name="Rel Null", is_visible=True,
                                      start_date=date(2020, 1, 1))
        _set_legacy_null(self.null)
        self.related = [self.visible, self.private, self.null]

    def _names(self, queryset):
        return sorted(p.name for p in queryset)

    def test_by_umbrella_any_and_all(self):
        from website.models import ProjectUmbrella
        umbrella = ProjectUmbrella.objects.create(name="Umb", short_name="umb")
        for project in [self.main, *self.related]:
            project.project_umbrellas.add(umbrella)
        for match_all in (True, False):
            with self.subTest(match_all_umbrellas=match_all):
                self.assertEqual(
                    self._names(self.main.get_related_projects_by_umbrella(
                        match_all_umbrellas=match_all)),
                    ["Rel Visible"])

    def test_by_publication(self):
        pub = self.make_publication(title="Shared Pub")
        pub.projects.add(self.main, *self.related)
        self.assertEqual(self._names(self.main.get_related_projects_by_pub()),
                         ["Rel Visible"])

    def test_by_grant(self):
        from website.models import Grant, Sponsor
        sponsor = Sponsor.objects.create(name="Sponsor", short_name="spon")
        grant = Grant.objects.create(title="Shared Grant", sponsor=sponsor,
                                     date=date(2020, 1, 1))
        grant.projects.add(self.main, *self.related)
        self.assertEqual(self._names(self.main.get_related_projects_by_grant()),
                         ["Rel Visible"])


class ProjectActivityCheckVisibilityTests(DatabaseTestCase):
    """
    The Data Health project-activity check lists publicly visible projects
    only: hidden projects don't show a public Active/Past status, so they
    need no end date or "Keep active" decision.
    """

    def test_private_and_null_projects_not_listed(self):
        from website.admin.data_health.checks.project_activity import (
            ProjectActivityCheck,
        )
        # No start date and no activity: each would be a "no activity signal"
        # row if the check looked at it.
        self.make_project(name="Check Visible", is_visible=True)
        self.make_project(name="Check Private", is_visible=False)
        null = self.make_project(name="Check Null", is_visible=True)
        _set_legacy_null(null)

        names = sorted(row["name"] for row in ProjectActivityCheck().get_rows())
        self.assertEqual(names, ["Check Visible"])


class RelatedProjectsDistinctTests(DatabaseTestCase):
    """A project sharing several publications or grants is listed once."""

    def setUp(self):
        self.main = self.make_project(name="Dup Main", is_visible=True)
        self.other = self.make_project(name="Dup Other", is_visible=True)

    def test_by_publication_lists_each_project_once(self):
        for title in ("Shared One", "Shared Two"):
            self.make_publication(title=title).projects.add(self.main, self.other)
        related = list(self.main.get_related_projects_by_pub())
        self.assertEqual(related, [self.other])

    def test_by_grant_lists_each_project_once(self):
        from website.models import Grant, Sponsor
        sponsor = Sponsor.objects.create(name="Dup Sponsor", short_name="dupspon")
        for title in ("Grant One", "Grant Two"):
            grant = Grant.objects.create(title=title, sponsor=sponsor,
                                         date=date(2020, 1, 1))
            grant.projects.add(self.main, self.other)
        related = list(self.main.get_related_projects_by_grant())
        self.assertEqual(related, [self.other])


class SitemapLastmodVisibilityTests(DatabaseTestCase):
    """
    The sitemap's ``<lastmod>`` for the project listing and the home page
    comes from publicly visible projects only, so editing a private project
    doesn't change a public date.
    """

    def test_private_and_null_project_edits_do_not_move_lastmod(self):
        from website.sitemaps import StaticViewSitemap
        visible = self.make_project(name="Map Visible", is_visible=True)
        private = self.make_project(name="Map Private", is_visible=False)
        null = self.make_project(name="Map Null", is_visible=True)
        _set_legacy_null(null)
        # `updated` is auto_now, so set the dates directly.
        Project.objects.filter(pk=visible.pk).update(updated=date(2020, 1, 1))
        Project.objects.filter(pk__in=[private.pk, null.pk]).update(
            updated=date(2025, 6, 1))

        sitemap = StaticViewSitemap()
        self.assertEqual(sitemap.lastmod("website:projects"), date(2020, 1, 1))
        self.assertEqual(sitemap.lastmod("website:index"), date(2020, 1, 1))


class NewsRelatedNewsVisibilityTests(DatabaseTestCase):
    """A private project doesn't link news items in the news page's sidebar."""

    def test_news_linked_only_by_private_project_not_suggested(self):
        private = self.make_project(name="Side Private", is_visible=False)
        visible = self.make_project(name="Side Visible", is_visible=True)
        news = self.make_news_item(title="Main Story")
        news.project.add(private, visible)
        # Fill the "recent lab news" slots so the sibling can only appear
        # through the related-project lookup.
        from website.views.news_item import MAX_RECENT_MAKEABILITY_LAB_NEWS
        for i in range(MAX_RECENT_MAKEABILITY_LAB_NEWS):
            self.make_news_item(title=f"Newer {i}", date=date(2026, 1, 1))
        sibling = self.make_news_item(title="Sibling Story", date=date(2019, 1, 1))
        sibling.project.add(private)
        # Positive control: news shared through a visible project is suggested.
        cousin = self.make_news_item(title="Cousin Story", date=date(2019, 1, 1))
        cousin.project.add(visible)

        response = self.client.get(
            reverse("website:news_item_by_id", kwargs={"id": news.id}))
        self.assertEqual(response.status_code, 200)
        suggested = list(response.context["recent_news_about_projects_mentioned"])
        self.assertIn(cousin, suggested)
        self.assertNotIn(sibling, suggested)
