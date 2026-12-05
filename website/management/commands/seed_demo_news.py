"""
Local-dev / CI helper: seed a few demo news items so the news listing
(``/news/``) and a news detail page render with real content.

Run inside the website container (or in CI):

    python manage.py seed_demo_news

Idempotent — deletes any prior demo news (title starting with "Demo News")
and recreates from scratch, so it's safe to re-run. Pairs with
``seed_demo_projects``: together they populate enough content for the Pa11y
accessibility sweep (#1278 item 6) to scan real pages rather than empty ones.
If demo people exist (from ``seed_demo_projects``), the first one is set as the
author so the byline path renders too.

News.save() derives the slug from the title, so the detail URLs are stable:
"Demo News One" -> /news/demo-news-one/.

It also adds short, authorless filler items ("Demo News 004" onwards), 121 in
all at 12 per page, so the listing has 11 pages and the Pa11y sweep can scan the
pager (#1486): 11 is the smallest page count where a middle page (``?page=6``)
shows both ellipses. The fillers are dated before the three named items, so
those stay newest (first on /news/ and on the home page).

This file lives in management/commands/ so Django auto-discovers it, but it's
explicitly a dev/test tool — don't wire it into docker-entrypoint.sh.
"""

from datetime import date, timedelta

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Seed a few demo news items (for local visual testing and the Pa11y CI sweep)."

    _TITLES = ["Demo News One", "Demo News Two", "Demo News Three"]

    # Pages of demo news (#1486). .pa11yci.ci.json scans ?page=6 (both
    # ellipses) and ?page=11 (the last page); test_news_pagination checks them.
    _PAGES = 11

    def handle(self, *args, **opts):
        from website.models import News, Person

        wiped = News.objects.filter(title__startswith="Demo News").count()
        if wiped:
            self.stdout.write(self.style.WARNING(f"Removing {wiped} prior demo news item(s)."))
            News.objects.filter(title__startswith="Demo News").delete()

        # Reuse a demo author if seed_demo_projects has run; otherwise authorless
        # (News.author is nullable) — both paths should render.
        author = Person.objects.filter(first_name="Demo").order_by("last_name").first()

        self.stdout.write(self.style.NOTICE("Creating demo news items…"))
        for i, title in enumerate(self._TITLES):
            news = News.objects.create(
                title=title,
                content=(
                    f"<p>This is demo news item #{i + 1}, created for local visual "
                    f"testing and the automated accessibility (Pa11y) sweep.</p>"
                ),
                date=date(2024, 1, i + 1),
                author=author,
            )
            self.stdout.write(f"  ✓ /news/{news.slug}/")

        # Filler items for the pager, one day apart going back from the end
        # of 2023. Zero-padded titles keep the slugs and order deterministic.
        # One item on the last page, so the count is exactly _PAGES pages.
        from website.views.news_listing import NEWS_ITEMS_PER_PAGE
        total = NEWS_ITEMS_PER_PAGE * (self._PAGES - 1) + 1
        for n in range(len(self._TITLES) + 1, total + 1):
            News.objects.create(
                title=f"Demo News {n:03d}",
                content="<p>Demo filler news item for the paginated listing.</p>",
                date=date(2023, 12, 31) - timedelta(days=n),
                author=None,
            )
        self.stdout.write(
            f"  ✓ {total - len(self._TITLES)} filler items "
            f"({News.objects.filter(title__startswith='Demo News').count()} demo items in all)")

        self.stdout.write(self.style.SUCCESS("Done."))
