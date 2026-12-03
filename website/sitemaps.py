"""
Sitemap classes that power the dynamic ``/sitemap.xml`` (issue #1252).

Django's ``django.contrib.sitemaps`` framework builds the XML on every request
straight from our querysets, so the sitemap is always current — no static file
to regenerate when content changes.

Domain handling: we do NOT use ``django.contrib.sites``. When it isn't
installed, the framework falls back to ``RequestSite``, which takes the domain
from the incoming request host. That means the same code emits
``makeabilitylab.cs.washington.edu`` in prod, ``makeabilitylab-test...`` on the
test server, and ``localhost`` in dev — no per-environment configuration.

Scheme handling: the ``<loc>`` protocol comes from ``request.scheme``. Behind
UW CSE's TLS-terminating Apache proxy that is now ``https`` because
``SECURE_PROXY_SSL_HEADER`` trusts the proxy's ``X-Forwarded-Proto`` header
(#1329); in local dev it is ``http``. We previously pinned ``protocol="https"``
to paper over Django seeing ``http`` behind the proxy — that workaround is gone
now that the scheme is correct at the framework level.

We map only the pages that have real, indexable URLs:
  - static listing pages (home, people, publications, projects, awards, news)
  - one entry per visible Project        -> /project/<short_name>/
  - one entry per public Person          -> /member/<url_name>/
  - one entry per News item              -> /news/<slug>/

Publications have no per-publication detail page (only the ``/publications/``
listing), so they are covered by the static sitemap and not enumerated here.
"""

from django.contrib.sitemaps import Sitemap
from django.urls import reverse

from website.models import Project, Person, News, Publication, Award


def _latest(model, field, queryset=None):
    """
    Return the most recent non-null value of ``field`` across ``model`` (or
    across ``queryset`` when given), or None.

    Example: ``_latest(Project, "updated", Project.objects.filter(is_visible=True))``
    """
    if queryset is None:
        queryset = model.objects.all()
    return (
        queryset.filter(**{f"{field}__isnull": False})
        .order_by(f"-{field}")
        .values_list(field, flat=True)
        .first()
    )


def _visible_projects():
    """
    Publicly visible projects. The sitemap's dates come from these only, so
    editing a private project never moves a public ``<lastmod>``.
    """
    return Project.objects.filter(is_visible=True)


class StaticViewSitemap(Sitemap):
    """Top-level listing pages that aren't tied to a single model instance."""

    changefreq = "weekly"
    priority = 0.8

    def items(self):
        # URL names (in the ``website`` namespace) for the public landing pages.
        return [
            "website:index",
            "website:people",
            "website:publications",
            "website:projects",
            "website:awards",
            "website:news_listing",
        ]

    def location(self, item):
        return reverse(item)

    def lastmod(self, item):
        """
        Most-recent content date for each listing page, so the sitemap signals
        when a section last changed (helps crawlers prioritize re-crawls).

        Returns ``None`` for an empty section; the framework then simply omits
        ``<lastmod>`` for that URL. Some sections expose a ``date`` (plain date)
        and people a datetime — Django's ``get_latest_lastmod`` catches the
        resulting mixed-type ``max()`` and just drops the sitemap-level lastmod,
        so this is safe.
        """
        if item == "website:people":
            return _latest(Person, "bio_datetime_modified")
        if item == "website:publications":
            return _latest(Publication, "date")
        if item == "website:projects":
            return _latest(Project, "updated", _visible_projects())
        if item == "website:awards":
            return _latest(Award, "date")
        if item == "website:news_listing":
            return _latest(News, "date")
        if item == "website:index":
            # Home page surfaces recent content across sections; use the most
            # recent of news, publications, and project updates.
            candidates = [
                _latest(News, "date"),
                _latest(Publication, "date"),
                _latest(Project, "updated", _visible_projects()),
            ]
            candidates = [c for c in candidates if c is not None]
            return max(candidates) if candidates else None
        return None


class ProjectSitemap(Sitemap):
    """Public project pages: /project/<short_name>/."""

    changefreq = "weekly"
    priority = 0.7

    def items(self):
        # Mirror the project view's visibility rule: only is_visible projects
        # are reachable by the public. Explicit ordering keeps sitemap
        # pagination stable (avoids UnorderedObjectListWarning).
        return Project.objects.filter(is_visible=True).order_by("short_name")

    def location(self, obj):
        # The project view resolves short_name (see website/views/project.py).
        return reverse("website:project", args=[obj.short_name])

    def lastmod(self, obj):
        # auto_now DateField, updated on every save.
        return obj.updated


class PersonSitemap(Sitemap):
    """Public people pages: /member/<url_name>/."""

    changefreq = "monthly"
    priority = 0.6

    def items(self):
        # Anyone who has held a position appears on the /people/ page and has a
        # public member page. Exclude the 'placeholder' default url_name (people
        # whose url_name was never generated) since those won't resolve.
        return (
            Person.objects.filter(position__isnull=False)
            .exclude(url_name="placeholder")
            .order_by("url_name")
            .distinct()
        )

    def location(self, obj):
        return reverse("website:member_by_name", args=[obj.url_name])

    def lastmod(self, obj):
        # May be None for people whose bio was never edited; the framework
        # simply omits <lastmod> in that case.
        return obj.bio_datetime_modified


class NewsSitemap(Sitemap):
    """News item pages: /news/<slug>/."""

    changefreq = "monthly"
    priority = 0.5

    def items(self):
        return News.objects.exclude(slug__isnull=True)

    def location(self, obj):
        return reverse("website:news_item_by_slug", args=[obj.slug])

    def lastmod(self, obj):
        return obj.date


# Registry passed to django.contrib.sitemaps.views.sitemap in the root URLconf.
sitemaps = {
    "static": StaticViewSitemap,
    "projects": ProjectSitemap,
    "people": PersonSitemap,
    "news": NewsSitemap,
}
