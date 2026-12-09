"""
Guard test: no public response names a project that is not public.

``Project.is_visible`` (#1300) is checked by many views, serializers and
templates, each on its own. This module checks the *result* instead: it attaches
one non-public project to everything that can reference a ``Project``, requests
every public URL as an anonymous visitor and as a logged-in non-staff user, and
fails if any response body or ``Location`` header contains one of that
project's distinctive strings.

Three tests work together:

* ``test_no_anonymous_response_mentions_a_hidden_project`` -- the sweep itself,
  for ``is_visible=False`` and for a legacy ``NULL``. Every URL also has an
  expected status, so a URL that quietly 404s cannot pass for a swept page, and
  each ``?project=`` request must equal the same request for a slug that does not
  exist.
* ``test_sweep_surfaces_do_show_a_visible_project`` -- the positive control: with
  the same fixture made public, the project *does* appear, once per relation, at
  a URL where only that relation can put it there. Without it the sweep would
  pass vacuously if the fixture stopped attaching the project to something, or a
  page stopped rendering it.
* ``test_every_public_route_is_swept_or_exempt`` -- walks the root URLconf and
  fails for any route, named or not, that the sweep does not request and that
  has no recorded exemption. The swept set is derived from the URLs actually
  requested, so a new public route fails here until someone sweeps it or exempts
  it on purpose.

Canaries are invented, purely alphabetic tokens (project slugs only allow
letters, hyphens and spaces), so no template filter needs to escape them, and
matching is case-insensitive. To add a surface: add its URL (and expected
status) to ``_sweep_urls``.
"""

import re
import shutil
import tempfile
from datetime import date
from urllib.parse import unquote, urlsplit

from django.contrib.auth import get_user_model
from django.test import Client, override_settings
from django.urls import URLPattern, URLResolver, get_resolver, resolve

from website.models import (Award, Banner, Grant, Keyword, Photo, Position,
                            Project, ProjectAlias, ProjectRole, ProjectUmbrella,
                            Publication, Sponsor)
from website.models.award import AwardType
from website.models.position import Title
from website.models.project_role import LeadProjectRoleTypes
from website.tests.base import DatabaseTestCase
from website.tests.factories import PosterFactory, image_upload

_TEST_MEDIA_ROOT = tempfile.mkdtemp(prefix="ml_visibility_sweep_")

# One distinct token per place a project's identity can surface. Each is a
# plain lowercase word so it survives HTML escaping, JSON encoding and URL
# quoting unchanged.
CANARY = {
    "name": "zqxcanaryname",
    "short_name": "zqxcanaryslug",
    "display_short_name": "zqxcanarydisp",
    "summary": "zqxcanarysummary",
    "about": "zqxcanaryabout",
    "alias": "zqxcanaryalias",
    "keyword": "zqxcanarykeyword",
    "umbrella": "zqxcanaryumbrella",
    "banner_title": "zqxcanarybannertitle",
    "banner_caption": "zqxcanarybannercaption",
    "image_stem": "zqxcanaryimage",
    "photo_caption": "zqxcanaryphotocaption",
}

VISIBLE_SLUG = "sweepvisible"
UNKNOWN_SLUG = "sweepnosuchproject"

# Routes the sweep deliberately does not request, each with its reason. Keyed by
# namespaced view name; a namespace prefix ending in ":" exempts the namespace
# (unnamed routes inside it included).
EXEMPT_NAMESPACES = {
    "admin:": "Django admin: login-gated; staff see every project by design (#1300).",
    "djdt:": "Debug toolbar: mounted only when DEBUG_TOOLBAR_ENABLED (local dev with DEBUG on).",
}
EXEMPT_VIEW_NAMES = {
    "website:serve_pdf": "Media serving (publication PDFs); no project data in the response.",
    "website:serve_publication_image": "Media serving (publication thumbnails); image bytes only.",
    "website:news_image_upload": "Staff-only upload popup for the news editor.",
    "website:custom_404_preview": "DEBUG-only preview of the 404 page.",
    "website:custom_500_preview": "DEBUG-only preview of the 500 page.",
}
# Unnamed routes outside any namespace are exempt only by their exact route
# string. Any other unnamed route is reported like a named one.
EXEMPT_UNNAMED_ROUTES = {
    "^media/(?P<path>.*)$": "Media file serving (DEBUG-only serve() and static()); file bytes only.",
}

# A route with a DRF format-suffix group. Only the API router adds these (the
# website's page routes have none). It is covered when its view's unsuffixed
# route is swept: the twin runs the same view with a ``format`` argument, which
# only selects a renderer, so it cannot show anything the unsuffixed route does
# not.
_FORMAT_GROUP = re.compile(r"\(\?P<format>|<drf_format_suffix:format>")


def _join_route(route1, route2):
    """Join two route strings the way ``django.urls.resolvers`` builds
    ``ResolverMatch.route``: drop the second part's leading ``^`` unless the
    first part is empty."""
    if not route1:
        return route2
    return route1 + route2.removeprefix("^")


def _all_routes(patterns=None, prefix="", namespace=""):
    """Yield ``(namespaced view name, full route string)`` for every URL pattern
    reachable from the root URLconf. An unnamed pattern's view name is its
    namespace followed by ``<unnamed>``."""
    if patterns is None:
        patterns = get_resolver().url_patterns
    for p in patterns:
        route = _join_route(prefix, str(p.pattern))
        if isinstance(p, URLResolver):
            ns = namespace + (f"{p.namespace}:" if p.namespace else "")
            yield from _all_routes(p.url_patterns, route, ns)
        elif isinstance(p, URLPattern):
            yield f"{namespace}{p.name or '<unnamed>'}", route


@override_settings(MEDIA_ROOT=_TEST_MEDIA_ROOT)
class ProjectVisibilitySweepTests(DatabaseTestCase):
    """Every public surface, checked for a non-public project's strings."""

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(_TEST_MEDIA_ROOT, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        self.person = self.make_person(first_name="Sweep", last_name="Member")
        Position.objects.create(person=self.person, start_date=date(2019, 1, 1),
                                title=Title.PHD_STUDENT)
        self.sponsor = Sponsor.objects.create(name="Sweep Sponsor", short_name="SWS")

        # A public project that shares artifacts with the canary project, so
        # those artifacts render on public pages with the canary as co-project.
        self.shared_umbrella = ProjectUmbrella.objects.create(
            name="Shared Umbrella", short_name="sharedumbrella")
        self.visible = self.make_project(
            name="Sweep Visible", short_name=VISIBLE_SLUG, is_visible=True,
            with_thumbnail=True, start_date=date(2020, 1, 1))
        self.visible.project_umbrellas.add(self.shared_umbrella)
        ProjectRole.objects.create(person=self.person, project=self.visible,
                                   start_date=date(2020, 1, 1))

        self.canary = self.make_project(
            name=f"{CANARY['name']} Project",
            short_name=CANARY["short_name"],
            display_short_name=CANARY["display_short_name"],
            summary=f"Summary {CANARY['summary']}.",
            about=f"About {CANARY['about']}.",
            gallery_image=image_upload(f"{CANARY['image_stem']}.gif"),
            is_visible=False,
            start_date=date(2020, 1, 1),
        )
        self._attach_everything(self.canary)

        # The other audience that must not see non-public projects.
        self.non_staff = Client()
        self.non_staff.force_login(get_user_model().objects.create_user(
            username="sweepvisitor", password="pw", is_staff=False))

    def _attach_everything(self, project):
        """Attach ``project`` to every relation that can reference a Project."""
        ProjectRole.objects.create(person=self.person, project=project,
                                   start_date=date(2020, 1, 1),
                                   lead_project_role=LeadProjectRoleTypes.PI)
        own_umbrella = ProjectUmbrella.objects.create(
            name=CANARY["umbrella"], short_name=CANARY["umbrella"])
        project.project_umbrellas.add(self.shared_umbrella, own_umbrella)
        project.keywords.add(Keyword.objects.create(keyword=CANARY["keyword"]))

        self.pub = self.make_publication(title="Sweep Paper", authors=[self.person])
        self.pub.projects.add(project, self.visible)
        talk = self.make_talk(title="Sweep Talk", authors=[self.person])
        talk.projects.add(project, self.visible)
        video = self.make_video(title="Sweep Video")
        video.projects.add(project, self.visible)
        # Publication.video is the forward side of this link (Video.publication
        # is only its reverse accessor). update() skips the PDF thumbnail
        # regeneration that Publication.save() runs.
        Publication.objects.filter(pk=self.pub.pk).update(video=video)
        self.grant = Grant.objects.create(title="Sweep Grant", sponsor=self.sponsor,
                                          date=date(2021, 1, 1), grant_id="1")
        self.grant.projects.add(project, self.visible)
        self.news = self.make_news_item(title="Sweep News", author=self.person)
        self.news.project.add(project, self.visible)
        self.news.people.add(self.person)
        award = Award.objects.create(title="Sweep Award", date=date(2024, 1, 1),
                                     award_type=AwardType.PROJECT_AWARD)
        award.recipients.set([self.person])
        award.projects.set([project])
        Banner.objects.create(title=CANARY["banner_title"],
                              caption=CANARY["banner_caption"],
                              landing_page=True, favorite=True, project=project)
        ProjectAlias.objects.create(slug=CANARY["alias"], project=project)
        # No public page renders a photo's caption or a poster's projects yet,
        # so these two are attached for completeness and checked by nothing
        # today; the positive control below cannot cover them.
        Photo.objects.create(picture=image_upload("sweep_photo.gif"),
                             caption=CANARY["photo_caption"], project=project)
        poster = PosterFactory(title="Sweep Poster", authors=[self.person])
        poster.projects.add(project, self.visible)

    def _set_visibility(self, value):
        # update() bypasses Project.save(), which would turn None into False.
        Project.objects.filter(pk=self.canary.pk).update(is_visible=value)

    def _sweep_urls(self):
        """Every URL the sweep requests, with the status an anonymous or
        non-staff visitor must get. Route coverage is derived from this list.

        200 unless listed otherwise; 404 for every URL that has a canary typed
        into its path (it must look like an unknown slug); 302 to the login for
        the staff-only page.
        """
        p, slug, alias = self.person, CANARY["short_name"], CANARY["alias"]
        ok = [
            "/", "/people/", "/publications/", "/awards/", "/projects/", "/news/",
            f"/news/{self.news.id}/", f"/news/{self.news.slug}/",
            f"/member/{p.id}/", f"/member/{p.url_name}/",
            f"/project/{VISIBLE_SLUG}/", f"/projects/{VISIBLE_SLUG}/",
            "/sitemap.xml", "/version/", "/version.json",
            "/api/v1/",
            "/api/v1/publications/", f"/api/v1/publications/{self.pub.id}/",
            "/api/v1/people/", f"/api/v1/people/{p.url_name}/",
            "/api/v1/projects/", f"/api/v1/projects/{VISIBLE_SLUG}/",
            "/api/v1/grants/", f"/api/v1/grants/{self.grant.id}/",
        ]
        # ?project= with the slug as stored and in another case (the lookups
        # are case-insensitive); each is also compared with an unknown slug.
        for resource in ("publications", "grants"):
            ok += [f"/api/v1/{resource}/?project={slug}",
                   f"/api/v1/{resource}/?project={slug.upper()}"]
        not_found = [
            f"/project/{slug}/", f"/projects/{slug}/", f"/project/{slug.upper()}/",
            f"/project/{alias}/", f"/projects/{alias}/", f"/project/{alias.upper()}/",
            f"/api/v1/projects/{slug}/",
        ]
        for sub in ("publications", "grants", "people", "leadership"):
            ok.append(f"/api/v1/projects/{VISIBLE_SLUG}/{sub}/")
            not_found.append(f"/api/v1/projects/{slug}/{sub}/")
        for artifact_type in ("projects", "publications", "videos", "talks"):
            ok.append(f"/member/{p.id}/artifacts/{artifact_type}/")
        # Staff-only (see test_view_project_people.py): everyone else is sent
        # to the admin login.
        login = ["/view-project-people/"]
        return ([(u, 200) for u in ok] + [(u, 404) for u in not_found]
                + [(u, 302) for u in login])

    def _hits(self, response, ignore=()):
        """Canary tokens present in the body or Location header."""
        text = response.content.decode(errors="replace").lower()
        text += "\n" + unquote(response.get("Location", "")).lower()
        return sorted(t for t in CANARY.values() if t in text and t not in ignore)

    def test_no_anonymous_response_mentions_a_hidden_project(self):
        """Anonymous and logged-in non-staff visitors alike (the name predates
        the second audience)."""
        audiences = (("anonymous", self.client), ("non-staff", self.non_staff))
        for visibility in (False, None):
            self._set_visibility(visibility)
            for audience, client in audiences:
                for url, status in self._sweep_urls():
                    with self.subTest(is_visible=visibility, audience=audience, url=url):
                        response = client.get(url)
                        self.assertEqual(response.status_code, status, url)
                        # The 404 page echoes the requested path, which is the
                        # visitor's own input; a canary typed into the path is
                        # therefore excluded.
                        path = urlsplit(url).path.lower()
                        typed = [t for t in CANARY.values() if t in path]
                        self.assertEqual(self._hits(response, ignore=typed), [],
                                         f"{url} names a non-public project")
                        # A filter must also answer exactly as it does for a
                        # slug that does not exist.
                        if "project=" in urlsplit(url).query:
                            unknown = client.get(url.split("?")[0]
                                                 + f"?project={UNKNOWN_SLUG}")
                            self.assertEqual(response.json(), unknown.json(),
                                             f"{url} differs from an unknown slug")

    def test_sweep_surfaces_do_show_a_visible_project(self):
        """Positive control: made public, the same project is found, once per
        relation the fixture attaches (except the photo and the poster, which
        no public page renders yet), at a URL where only that relation can
        put it.

        The people page is swept but not listed here: its person cards no
        longer render project names, public or not.
        """
        self._set_visibility(True)
        p = self.person
        identity = (CANARY["name"], CANARY["short_name"], CANARY["display_short_name"])
        checks = [
            # (relation, URL, tokens of which at least one must appear)
            ("publication", "/publications/", identity),
            ("publication (API)", "/api/v1/publications/", identity),
            ("grant (API)", "/api/v1/grants/", identity),
            ("award", "/awards/", identity),
            ("news item", f"/news/{self.news.id}/", identity),
            ("role", f"/member/{p.id}/artifacts/projects/", identity),
            ("talk", f"/member/{p.id}/artifacts/talks/", identity),
            ("video", f"/member/{p.id}/artifacts/videos/", identity),
            ("banner", "/", (CANARY["banner_title"],)),
            ("umbrella", "/projects/", (CANARY["umbrella"],)),
            ("keyword", "/api/v1/projects/", (CANARY["keyword"],)),
            ("project page", f"/project/{CANARY['short_name']}/", identity),
            ("sitemap", "/sitemap.xml", identity),
        ]
        for relation, url, tokens in checks:
            with self.subTest(relation=relation, url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                hits = self._hits(response)
                self.assertTrue(any(t in hits for t in tokens),
                                f"{url} does not show the visible project's "
                                f"{relation}: the sweep fixture or the page has "
                                f"stopped linking it")

        # The alias shows itself as a redirect to the current slug.
        response = self.client.get(f"/project/{CANARY['alias']}/")
        self.assertEqual(response.status_code, 301)
        self.assertIn(CANARY["short_name"], unquote(response["Location"]).lower())

    def test_every_public_route_is_swept_or_exempt(self):
        swept = set()
        for url, _status in self._sweep_urls():
            match = resolve(urlsplit(url).path)
            swept.add((match.view_name, match.route))

        routes = set(_all_routes())
        swept_plain_names = {n for n, r in swept if not _FORMAT_GROUP.search(r)}
        missing = []
        for name, route in sorted(routes):
            if (name, route) in swept:
                continue
            if name.startswith(tuple(EXEMPT_NAMESPACES)):
                continue
            if name in EXEMPT_VIEW_NAMES:
                continue
            if name == "<unnamed>" and route in EXEMPT_UNNAMED_ROUTES:
                continue
            # A format-suffix twin is covered when its view's unsuffixed
            # route is swept (see _FORMAT_GROUP).
            if _FORMAT_GROUP.search(route) and name in swept_plain_names:
                continue
            missing.append(f"{name}  {route}")

        self.assertEqual(
            missing, [],
            "Public routes the visibility sweep neither requests nor exempts. "
            "Add a URL for each to _sweep_urls(), or an exemption with a reason. "
            "An unnamed route cannot count as swept (resolve() reports its view's "
            "dotted path), so name the route first.")
