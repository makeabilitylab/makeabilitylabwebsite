"""
Tests for editor-entered text that the site renders as HTML.

Several fields are documented as "HTML is allowed" and are output without
escaping (bios, project descriptions, award descriptions, banner titles and
captions), and citations are assembled into HTML from stored values. These
tests pin that markup which can run script never reaches the page from any of
them, while ordinary formatting survives.

Where a value travels through an attribute that JavaScript later assigns to
``innerHTML`` (the "Cite" popover), the assertions are made on the *decoded*
attribute value: checking the raw response text would pass even when the
browser would decode the value back into live markup.
"""

import re
from html.parser import HTMLParser
from datetime import date
from io import StringIO
from unittest import mock
from unittest.mock import MagicMock

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db.models.query import QuerySet
from django.test import SimpleTestCase
from django.urls import reverse

from website.models import Award, Banner, Person, Project
from website.models.photo import Photo
from website.models.publication import Publication, PubType
from website.tests.base import DatabaseTestCase
from website.tests.factories import AwardFactory
from website.utils.html_sanitize import (
    is_http_url, is_safe_link, sanitize_inline, sanitize_rich_text,
)

IMG_PAYLOAD = '<img src=x onerror=alert(1)>'


class _Collector(HTMLParser):
    """Collects every start tag (name, attrs dict) and all text of a fragment."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags = []
        self.end_tags = []
        self.text = ""

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    def handle_endtag(self, tag):
        self.end_tags.append(tag)

    def handle_data(self, data):
        self.text += data


def parse(html):
    """Parse ``html`` the way a browser would decode it; returns a _Collector."""
    collector = _Collector()
    collector.feed(html)
    collector.close()
    return collector


def tag_names(html):
    return [name for name, _ in parse(html).tags]


# --- the sanitizer itself ---------------------------------------------------


class SanitizeRichTextTests(SimpleTestCase):

    def test_script_and_its_contents_are_removed(self):
        self.assertEqual(sanitize_rich_text("<p>Hi<script>evil()</script></p>"), "<p>Hi</p>")

    def test_event_handler_attributes_are_removed(self):
        cleaned = sanitize_rich_text('<p onclick="x()">Hi</p>' + IMG_PAYLOAD)
        self.assertNotIn("onclick", cleaned)
        self.assertNotIn("onerror", cleaned)

    def test_javascript_links_lose_their_href(self):
        cleaned = sanitize_rich_text('<a href="javascript:alert(1)">x</a>')
        self.assertNotIn("javascript", cleaned)

    def test_iframe_style_and_form_are_removed(self):
        cleaned = sanitize_rich_text(
            '<iframe src="https://x"></iframe><style>a{}</style><form><input></form>ok')
        self.assertEqual(tag_names(cleaned), [])
        self.assertIn("ok", cleaned)

    def test_ordinary_formatting_and_links_survive(self):
        html = ('<p>Jane is a <b>PhD</b> <i>student</i> at '
                '<a href="https://www.washington.edu/">UW</a>.</p><ul><li>one</li></ul>')
        cleaned = sanitize_rich_text(html)
        self.assertEqual(tag_names(cleaned), ["p", "b", "i", "a", "ul", "li"])
        self.assertIn('href="https://www.washington.edu/"', cleaned)
        self.assertIn('rel="noopener noreferrer"', cleaned)

    def test_relative_and_mailto_links_survive(self):
        cleaned = sanitize_rich_text('<a href="/project/sidewalk/">a</a><a href="mailto:x@example.org">b</a>')
        self.assertIn('href="/project/sidewalk/"', cleaned)
        self.assertIn('href="mailto:x@example.org"', cleaned)

    def test_is_idempotent(self):
        once = sanitize_rich_text('<p>A & B <a href="https://e.org">l</a>' + IMG_PAYLOAD + "</p>")
        self.assertEqual(sanitize_rich_text(once), once)

    def test_misnested_input_cleans_to_a_fixpoint(self):
        """nh3 can need more than one pass for mis-nested input; a single
        pass gave '<h4>Title<h2>Sub</h2></h4>', which cleans differently again."""
        for raw in ("<h4>Title<pre><h2>Sub", "<h4><option><h2></pre>", "<option><s>"):
            with self.subTest(raw=raw):
                once = sanitize_rich_text(raw)
                self.assertEqual(sanitize_rich_text(once), once)
        self.assertEqual(sanitize_rich_text("<h4>Title<pre><h2>Sub"), "<h4>Title</h4><h2>Sub</h2>")

    def test_clean_input_takes_one_pass_and_dirty_input_one_more_to_confirm(self):
        """A stored, already-clean value (every row on every container start)
        costs one nh3 call; a changed value needs a second to show it is stable."""
        import nh3
        cases = (("<p>Hello <b>there</b></p>", 1), ("<p onclick='x()'>Hi</p>", 2),
                 ("<h4>Title<pre><h2>Sub", 3))
        for raw, calls in cases:
            with self.subTest(raw=raw):
                with mock.patch("nh3.clean", wraps=nh3.clean) as clean:
                    sanitize_rich_text(raw)
                self.assertEqual(clean.call_count, calls)

    def test_style_class_id_and_target_attributes_are_removed(self):
        cleaned = sanitize_rich_text(
            '<div style="color:red" class="c" id="i"><a href="https://e.org" target="_blank" '
            'class="c">l</a><span style="x">s</span></div>')
        for name, attrs in parse(cleaned).tags:
            with self.subTest(tag=name):
                self.assertFalse({"style", "class", "id", "target"} & set(attrs), attrs)
        self.assertEqual(tag_names(cleaned), ["div", "a", "span"])

    def test_none_and_empty_are_returned_unchanged(self):
        self.assertIsNone(sanitize_rich_text(None))
        self.assertEqual(sanitize_rich_text(""), "")


class SanitizeInlineTests(SimpleTestCase):

    def test_keeps_emphasis_only(self):
        self.assertEqual(sanitize_inline("Sidewalk <i>AI</i>" + IMG_PAYLOAD), "Sidewalk <i>AI</i>")

    def test_links_and_attributes_are_removed(self):
        cleaned = sanitize_inline('<a href="https://e.org">x</a><b class="c" onclick="x()">y</b>')
        self.assertEqual(cleaned, "x<b>y</b>")


class LinkCheckTests(SimpleTestCase):

    def test_accepted_links(self):
        for url in ("https://example.org/a", "http://example.org", "HTTPS://EXAMPLE.ORG",
                    "/projects/", "/project/sidewalk/?a=1#b"):
            with self.subTest(url=url):
                self.assertTrue(is_safe_link(url))

    def test_rejected_links(self):
        for url in ("javascript:alert(1)", "JaVaScRiPt:alert(1)", " javascript:alert(1)",
                    "java\tscript:alert(1)", "data:text/html,<script>1</script>",
                    "vbscript:x", "//evil.example", "/\\evil.example", "\\\\evil.example",
                    "example.org", "", None, 5,
                    # Browsers drop tabs/newlines inside a URL, so "/\t/host" is "//host".
                    "/\t/evil.example", "/\n/evil.example", "https://x\n", "/path ", " /path"):
            with self.subTest(url=url):
                self.assertFalse(is_safe_link(url))

    def test_is_http_url_rejects_same_site_paths(self):
        self.assertTrue(is_http_url("https://doi.org/10.1145/1"))
        self.assertFalse(is_http_url("/projects/"))
        self.assertFalse(is_http_url("javascript:alert(1)"))


# --- models clean their HTML fields on save ---------------------------------


class ModelSaveSanitizingTests(DatabaseTestCase):

    def test_person_bio(self):
        person = self.make_person(bio="<p>Hello <b>there</b></p>" + IMG_PAYLOAD + "<script>x()</script>")
        person.refresh_from_db()
        self.assertEqual(person.bio, "<p>Hello <b>there</b></p><img src=\"x\">")

    OLD_STAMP = date(2001, 2, 3)

    def _person_with_backdated_stamp(self, bio):
        """A Person whose bio stamp is in the past, so a bump is visible.

        (The stamp is a date, so two saves on the same day would compare equal
        whether or not save() bumped it.)
        """
        person = self.make_person(bio=bio)
        Person.objects.filter(pk=person.pk).update(bio_datetime_modified=self.OLD_STAMP)
        return Person.objects.get(pk=person.pk)

    def test_person_bio_timestamp_not_bumped_when_only_the_sanitizer_differs(self):
        """Re-saving the same raw bio must not look like an edit."""
        raw = "<p onclick='x()'>Hello</p>\r\n<script>y()</script>"
        again = self._person_with_backdated_stamp(raw)
        again.bio = raw
        again.save()
        self.assertEqual(Person.objects.get(pk=again.pk).bio_datetime_modified, self.OLD_STAMP)

    def test_person_bio_timestamp_not_bumped_by_an_unrelated_edit_of_a_misnested_bio(self):
        again = self._person_with_backdated_stamp("<h4>Title<pre><h2>Sub")
        stored = again.bio
        again.first_name = "Renamed"
        again.save()
        fresh = Person.objects.get(pk=again.pk)
        self.assertEqual(fresh.bio, stored)
        self.assertEqual(fresh.bio_datetime_modified, self.OLD_STAMP)

    def test_person_bio_timestamp_is_bumped_by_a_real_edit(self):
        """Control for the two tests above: the stamp does move on an edit."""
        again = self._person_with_backdated_stamp("<p>Hello</p>")
        again.bio = "<p>Hello again</p>"
        again.save()
        self.assertNotEqual(Person.objects.get(pk=again.pk).bio_datetime_modified, self.OLD_STAMP)

    def test_project_about_and_summary(self):
        project = self.make_project(about="<p>About</p><script>x()</script>",
                                    summary='Sum <a href="javascript:x()">l</a>')
        project.refresh_from_db()
        self.assertEqual(project.about, "<p>About</p>")
        self.assertNotIn("javascript", project.summary)

    def test_award_description(self):
        award = AwardFactory(description="Won <i>big</i>" + IMG_PAYLOAD.replace("src=x ", "src=x onload=y() "))
        award.refresh_from_db()
        self.assertNotIn("onerror", award.description)
        self.assertNotIn("onload", award.description)
        self.assertIn("<i>big</i>", award.description)

    def test_photo_admin_thumbnail_escapes_the_url(self):
        photo = Photo()
        self.assertEqual(photo.admin_thumbnail(), "")
        photo.picture = MagicMock()
        photo.picture.__bool__ = lambda self: True
        for url in ("/media/x' onerror='alert(1).jpg", '/media/x" onerror="alert(1).jpg'):
            with self.subTest(url=url):
                photo.picture.url = url
                html = str(photo.admin_thumbnail())
                tags = parse(html).tags
                self.assertEqual(len(tags), 1)
                self.assertEqual(set(tags[0][1]), {"src", "height"})
                self.assertEqual(tags[0][1]["src"], url)


class SanitizeCommandTests(DatabaseTestCase):
    """sanitize_rich_text_fields cleans rows that were stored before the rule."""

    def setUp(self):
        super().setUp()
        self.person = self.make_person()
        self.project = self.make_project()
        self.award = AwardFactory()
        # .update() bypasses save(), like a row written before the rule existed.
        Person.objects.filter(pk=self.person.pk).update(bio="<p>Bio</p><script>x()</script>")
        Project.objects.filter(pk=self.project.pk).update(about="<b>ok</b>", summary=IMG_PAYLOAD)
        Award.objects.filter(pk=self.award.pk).update(description="<p onclick='x()'>d</p>")

    def _run(self, *args):
        out = StringIO()
        call_command("sanitize_rich_text_fields", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_reports_and_changes_nothing(self):
        out = self._run("--dry-run")
        self.assertIn("Person: 1 row(s) would change", out)
        self.assertIn("Project: 1 row(s) would change", out)
        self.assertIn("Award: 1 row(s) would change", out)
        self.assertIn("<script>", Person.objects.get(pk=self.person.pk).bio)

    def test_summary_is_logged_even_when_nothing_changes(self):
        """debug.log must show the command ran, including a run with no changes."""
        self._run()  # clean everything first
        with self.assertLogs(self.LOGGER, level="INFO") as logs:
            self._run("--dry-run")
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertIn("[dry run] sanitize_rich_text_fields: finished; 0 row(s) would change "
                      "(Person: 0, Project: 0, Award: 0)", logs.output[0])

    def test_summary_log_counts_changed_rows_per_model(self):
        with self.assertLogs(self.LOGGER, level="INFO") as logs:
            self._run("--dry-run")
        self.assertIn("finished; 3 row(s) would change (Person: 1, Project: 1, Award: 1)",
                      logs.output[-1])

    def test_run_cleans_rows_and_second_run_is_a_no_op(self):
        self._run()
        self.assertEqual(Person.objects.get(pk=self.person.pk).bio, "<p>Bio</p>")
        project = Project.objects.get(pk=self.project.pk)
        self.assertEqual(project.about, "<b>ok</b>")
        self.assertNotIn("onerror", project.summary)
        self.assertEqual(Award.objects.get(pk=self.award.pk).description, "<p>d</p>")
        self.assertIn("0 row(s) in total", self._run())

    LOGGER = "website.management.commands.sanitize_rich_text_fields"

    def test_entrypoint_runs_it_as_a_dry_run_for_now(self):
        """Writes stay off until the dry-run log has been reviewed on both servers."""
        from pathlib import Path
        entrypoint = (Path(__file__).resolve().parents[2] / "docker-entrypoint.sh").read_text(
            encoding="utf-8")
        runs = [line.strip() for line in entrypoint.splitlines()
                if line.strip().startswith("python manage.py sanitize_rich_text_fields")]
        self.assertEqual(len(runs), 1, runs)
        self.assertIn("--dry-run", runs[0])
        self.assertIn("||", runs[0])  # a failure never aborts startup

    def test_log_names_the_row_and_what_is_removed_but_never_content(self):
        # Text that survives cleaning, so logging the cleaned value would show it.
        Person.objects.filter(pk=self.person.pk).update(
            bio='<p onclick="ATTRVALUE()">BIOTEXT stays</p><iframe src="https://IFRAMESRC"></iframe>')
        for args in (("--dry-run",), ()):
            with self.subTest(args=args):
                with self.assertLogs(self.LOGGER, level="INFO") as logs:
                    self._run(*args)
                joined = "\n".join(logs.output)
                self.assertIn(f"Person pk={self.person.pk}", joined)
                # Names of what goes, so a dry run can be reviewed from debug.log...
                self.assertIn("iframe", joined)
                self.assertIn("p.onclick", joined)
                # ...but never the content or an attribute value.
                for secret in ("BIOTEXT", "ATTRVALUE", "IFRAMESRC", "x()"):
                    self.assertNotIn(secret, joined)

    def test_stored_text_that_parses_as_a_tag_never_reaches_the_log(self):
        Person.objects.filter(pk=self.person.pk).update(
            bio="Contact me <jane.doe@example.edu> today <TODO: private note>")
        for args in (("--dry-run",), ()):
            with self.subTest(args=args):
                with self.assertLogs(self.LOGGER, level="INFO") as logs:
                    self._run(*args)
                joined = "\n".join(logs.output)
                self.assertIn(f"Person pk={self.person.pk}", joined)
                for secret in ("jane", "example.edu", "todo", "private", "note"):
                    self.assertNotIn(secret, joined.lower())

    def test_a_row_whose_removed_markup_cannot_be_described_is_still_cleaned_once(self):
        """Describing what was removed is for the log only: if it fails the row
        is still written, and counted as changed, not also as failed."""
        target = "website.management.commands.sanitize_rich_text_fields.removed_markup"
        with mock.patch(target, side_effect=RuntimeError("boom")), \
                self.assertLogs(self.LOGGER, level="INFO") as logs:
            out = self._run()
        self.assertIn("Person: 1 row(s) changed\n", out)
        self.assertNotIn("failed", out)
        self.assertEqual(Person.objects.get(pk=self.person.pk).bio, "<p>Bio</p>")
        self.assertIn("removed: unavailable", "\n".join(logs.output))

    def test_removed_markup_lists_tag_and_attribute_names(self):
        from website.management.commands.sanitize_rich_text_fields import removed_markup
        raw = '<table><tr><td style="a">t</td></tr></table><p class="c" onclick="v">p</p><a href="/x" target="_blank">l</a>'
        self.assertEqual(
            removed_markup(raw, sanitize_rich_text(raw)),
            "tags=table,td,tr attributes=a.target,p.class,p.onclick,td.style")
        self.assertEqual(removed_markup("<p>same</p>", "<p>same</p>"), "tags= attributes=")

    def test_writes_with_update_not_save(self):
        """save() would run its side effects (bio timestamp, image handling)."""
        with mock.patch.object(Person, "save", side_effect=AssertionError("save() called")), \
                mock.patch.object(Project, "save", side_effect=AssertionError("save() called")), \
                mock.patch.object(Award, "save", side_effect=AssertionError("save() called")):
            out = self._run()
        self.assertIn("3 row(s) in total", out)
        self.assertEqual(Person.objects.get(pk=self.person.pk).bio, "<p>Bio</p>")

    def test_a_failing_row_is_logged_not_counted_and_the_run_continues(self):
        second = self.make_person(first_name="Second", last_name="Row")
        Person.objects.filter(pk=second.pk).update(bio="<p>Two</p><script>x()</script>")
        real_update = QuerySet.update
        calls = []

        def fail_first(qs, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise RuntimeError("simulated write failure")
            return real_update(qs, **kwargs)

        with mock.patch.object(QuerySet, "update", autospec=True, side_effect=fail_first), \
                self.assertLogs(self.LOGGER, level="INFO") as logs:
            out = self._run()
        self.assertIn("Person: 1 row(s) changed, 1 failed", out)
        # The later models still ran.
        self.assertIn("Project: 1 row(s) changed", out)
        self.assertIn("Award: 1 row(s) changed", out)
        bios = [Person.objects.get(pk=pk).bio for pk in (self.person.pk, second.pk)]
        self.assertEqual(sum("<script>" in bio for bio in bios), 1)
        errors = [line for line in logs.output if line.startswith("ERROR")]
        self.assertEqual(len(errors), 1)
        # The failed row has no "changed" line, only the error.
        infos = [line for line in logs.output if line.startswith("INFO") and "Person pk=" in line]
        self.assertEqual(len(infos), 1)


# --- banners ----------------------------------------------------------------


class BannerTests(DatabaseTestCase):

    def test_clean_rejects_unsafe_links(self):
        for link in ("javascript:alert(1)", "//evil.example", "data:text/html,x"):
            with self.subTest(link=link):
                with self.assertRaises(ValidationError) as ctx:
                    Banner(title="t", link=link).clean()
                self.assertIn("link", ctx.exception.message_dict)

    def test_clean_accepts_web_addresses_paths_and_blank(self):
        for link in ("https://example.org/", "/projects/", "", None):
            with self.subTest(link=link):
                Banner(title="t", link=link).clean()

    def _landing_page_with(self, **banner_fields):
        Banner.objects.create(landing_page=True, favorite=True, **banner_fields)
        response = self.client.get(reverse("website:index"))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_title_and_caption_keep_emphasis_but_not_script(self):
        html = self._landing_page_with(
            title="Big <i>news</i>" + IMG_PAYLOAD,
            caption="Cap <b>bold</b><script>alert(2)</script>")
        self.assertIn('<div class="carousel-caption-title">Big <i>news</i></div>', html)
        self.assertIn('<div class="carousel-caption-text">Cap <b>bold</b></div>', html)
        self.assertNotIn("onerror=alert(1)", html)
        # striptags leaves the script's text in the aria-label, as inert text.
        self.assertNotIn("<script>alert(2)", html)

    def test_unsafe_link_is_not_rendered(self):
        html = self._landing_page_with(title="T", link="javascript:alert(3)")
        self.assertNotIn("javascript:alert(3)", html)

    def assert_anchors_balanced(self, collector):
        opened = sum(1 for name, _ in collector.tags if name == "a")
        closed = collector.end_tags.count("a")
        self.assertEqual(opened, closed, "every <a> needs exactly one </a>")

    def test_safe_link_is_rendered_with_a_matching_close_tag(self):
        html = self._landing_page_with(title="T", link="https://example.org/banner")
        collector = parse(html)
        self.assertIn(("a", {"href": "https://example.org/banner"}), collector.tags)
        self.assert_anchors_balanced(collector)

    def test_unsafe_link_without_a_project_leaves_no_stray_close_tag(self):
        collector = parse(self._landing_page_with(title="T", link="javascript:alert(3)"))
        self.assert_anchors_balanced(collector)

    def test_unsafe_link_with_a_project_falls_back_to_the_project_link(self):
        project = self.make_project(name="Banner Proj", short_name="bannerproj", is_visible=True)
        collector = parse(self._landing_page_with(
            title="T", link="javascript:alert(3)", project=project))
        self.assertIn(("a", {"href": reverse("website:project", args=["bannerproj"])}),
                      collector.tags)
        self.assert_anchors_balanced(collector)


# --- citations --------------------------------------------------------------


def _mock_publication(**overrides):
    """Mock Publication exposing what the citation builders read."""
    pub = MagicMock()
    pub.pub_venue_type = PubType.CONFERENCE
    pub.get_bibtex_id.return_value = "Doe2020FooCHI20,"
    author = MagicMock()
    author.get_citation_name.return_value = "Doe, J."
    pub.authors.all.return_value = [author]
    pub.title = "A Test Title"
    pub.book_title = "Proceedings of Test"
    pub.get_formatted_forum_name.return_value = "CHI"
    pub.date.year = 2020
    for name in ("series", "isbn", "location", "doi", "official_url", "acmid", "publisher"):
        setattr(pub, name, "")
    pub.page_num_start = pub.page_num_end = pub.num_pages = None
    for name, value in overrides.items():
        setattr(pub, name, value)
    return pub


class CitationEscapingTests(SimpleTestCase):

    EVERY_TEXT_FIELD = ("title", "book_title", "series", "isbn", "location", "acmid", "publisher")

    def test_html_citation_escapes_title_authors_and_forum(self):
        pub = _mock_publication(title=IMG_PAYLOAD)
        pub.authors.all.return_value[0].get_citation_name.return_value = "<script>a()</script>"
        pub.get_formatted_forum_name.return_value = "<svg onload=b()>"
        html = Publication.get_citation_as_html(pub)
        self.assertEqual(tag_names(html), ["i"])
        self.assertIn(IMG_PAYLOAD, parse(html).text)

    def test_bibtex_html_mode_escapes_authors_and_forum_name(self):
        for field in ("author", "forum"):
            with self.subTest(field=field):
                pub = _mock_publication()
                if field == "author":
                    pub.authors.all.return_value[0].get_citation_name.return_value = IMG_PAYLOAD
                else:
                    pub.get_formatted_forum_name.return_value = IMG_PAYLOAD
                html = Publication.get_citation_as_bibtex(pub)
                self.assertEqual(set(tag_names(html)), {"br"})
                self.assertIn(IMG_PAYLOAD, parse(html).text)

    def test_html_citation_links_only_http_urls(self):
        linked = Publication.get_citation_as_html(_mock_publication(official_url="https://e.org/p?a=1&b=2"))
        self.assertIn(("a", {"href": "https://e.org/p?a=1&b=2"}), parse(linked).tags)
        unlinked = Publication.get_citation_as_html(_mock_publication(official_url="javascript:alert(1)"))
        self.assertEqual(tag_names(unlinked), ["i"])

    def test_html_citation_url_cannot_add_attributes(self):
        html = Publication.get_citation_as_html(
            _mock_publication(official_url='https://e.org/" onmouseover="alert(1)'))
        (name, attrs), = [t for t in parse(html).tags if t[0] == "a"]
        self.assertEqual(set(attrs), {"href"})

    def test_bibtex_html_mode_escapes_every_field(self):
        for field in self.EVERY_TEXT_FIELD:
            with self.subTest(field=field):
                html = Publication.get_citation_as_bibtex(_mock_publication(**{field: IMG_PAYLOAD}))
                self.assertEqual(set(tag_names(html)), {"br"})
                self.assertIn(IMG_PAYLOAD, parse(html).text)

    def test_bibtex_html_mode_does_not_link_a_javascript_doi(self):
        html = Publication.get_citation_as_bibtex(
            _mock_publication(doi="javascript:alert(1)", official_url="javascript:alert(2)"))
        self.assertEqual(set(tag_names(html)), {"br"})

    def test_bibtex_html_mode_escapes_doi_taken_from_the_url(self):
        html = Publication.get_citation_as_bibtex(
            _mock_publication(official_url="https://doi.org/10.1/" + IMG_PAYLOAD))
        self.assertNotIn("img", tag_names(html))

    def test_bibtex_plain_mode_is_untouched(self):
        """The .bib export and the API must get the stored text, not HTML entities."""
        pub = _mock_publication(title="Q&A <for> \"all\"", publisher="A & B",
                                doi="10.1145/1&2", official_url="https://e.org/?a=1&b=2")
        bibtex = Publication.get_citation_as_bibtex(pub, newline="\n", use_hyperlinks=False)
        self.assertEqual(bibtex, (
            "@inproceedings{Doe2020FooCHI20,\n"
            " author={Doe, J.},\n"
            ' title={Q&A <for> "all"},\n'
            " booktitle={Proceedings of Test},\n"
            " booktitleshort={CHI},\n"
            " year={2020},\n"
            " doi={10.1145/1&2},\n"
            " url={https://e.org/?a=1&b=2},\n"
            " publisher={A & B},\n"
            "}"))
        self.assertNotIn("&amp;", bibtex)


class CitationPopoverTests(DatabaseTestCase):
    """The popover JS assigns the link's data-content to innerHTML."""

    def _popover_html(self, **pub_fields):
        """Render the publications page; return the decoded data-content."""
        person = self.make_person(first_name="Ann", last_name="Author")
        pub = self.make_publication(authors=[person], **pub_fields)
        Publication.objects.filter(pk=pub.pk).update(
            **{k: v for k, v in pub_fields.items() if k != "title"})
        response = self.client.get(reverse("website:publications"))
        self.assertEqual(response.status_code, 200)
        contents = [attrs["data-content"] for _, attrs in parse(response.content.decode()).tags
                    if "data-content" in attrs]
        self.assertEqual(len(contents), 1)
        return contents[0]

    def test_markup_in_stored_fields_is_inert_after_decoding(self):
        popover = self._popover_html(
            title="Paper " + IMG_PAYLOAD,
            publisher="<script>alert(1)</script>",
            doi="javascript:alert(1)",
            official_url="javascript:alert(2)")
        collector = parse(popover)
        names = {name for name, _ in collector.tags}
        self.assertTrue(names <= {"div", "button", "i", "span", "br"}, names)
        for _, attrs in collector.tags:
            self.assertFalse([a for a in attrs if a.startswith("on")], attrs)
        self.assertIn(IMG_PAYLOAD, collector.text)

    def test_quotes_in_stored_fields_do_not_break_the_attribute(self):
        popover = self._popover_html(
            title="It's a \"quoted\" title",
            official_url="https://example.org/paper?a=1&b=2")
        collector = parse(popover)
        self.assertIn("It's a \"quoted\" title", collector.text)
        self.assertIn(("a", {"href": "https://example.org/paper?a=1&b=2"}), collector.tags)
        # The action buttons after the citation are still there, i.e. the
        # attribute was not cut short.
        self.assertIn("Copy", collector.text)


class RemovedMarkupTests(SimpleTestCase):
    """removed_markup() is logged to debug.log, which is not private, so it may
    name only tags and attributes from a fixed list of HTML names. Anything
    else the parser reads as a name (stored prose, addresses, URLs, control
    characters) is only counted."""

    SHAPE = re.compile(
        r"^tags=[a-z0-9,]*( \(other: \d+\))? attributes=[a-z0-9.,*:-]*( \(other: \d+\))?$")

    def removed(self, raw):
        from website.management.commands.sanitize_rich_text_fields import removed_markup
        return removed_markup(raw, sanitize_rich_text(raw))

    def test_names_that_are_not_html_are_counted_not_logged(self):
        cases = {
            "Contact me <jane.doe@example.edu> today": "tags= (other: 1) attributes=",
            "see <https://example.org/secret?token=abc> ok":
                "tags= (other: 1) attributes= (other: 2)",
            "if a<b and c>d then": "tags= attributes= (other: 2)",
            "<TODO: private note>": "tags= (other: 1) attributes= (other: 2)",
            "<img alt=Private Draft src=x>": "tags= attributes= (other: 1)",
            "<p secretword>x</p>": "tags= attributes= (other: 1)",
            "<my-password-is-hunter2>x": "tags= (other: 1) attributes=",
            "<secretword>x</secretword>": "tags= (other: 1) attributes=",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(self.removed(raw), expected)

    def test_control_characters_never_reach_the_log(self):
        for raw in ("<a\x1b[2J\x1b[31mFAKE>x</a>", "<p\x0bvt>x</p>", "<p\u2028ls>x</p>",
                    "<p x\x1b[31m=1>y</p>"):
            with self.subTest(raw=repr(raw)):
                out = self.removed(raw)
                self.assertRegex(out, self.SHAPE)
                self.assertFalse([ch for ch in out if ord(ch) < 0x20 or ord(ch) > 0x7E], out)
                self.assertNotIn("fake", out.lower())

    def test_output_length_is_bounded_whatever_the_name_length(self):
        out = self.removed("<" + "a" * 4000 + " " + "b" * 4000 + "=1>x")
        self.assertEqual(out, "tags= (other: 1) attributes= (other: 1)")

    def test_data_and_aria_attributes_are_named_by_family_only(self):
        self.assertEqual(self.removed('<p data-secret-thing="1" aria-label="x">t</p>'),
                         "tags= attributes=p.aria-*,p.data-*")

    def test_known_names_are_listed(self):
        self.assertEqual(
            self.removed('<div style="x"><script>a()</script><iframe src="https://e.org">'
                         '</iframe><p onclick="v" onmouseover="w">t</p></div>'),
            "tags=iframe,script attributes=div.style,iframe.src,p.onclick,p.onmouseover")

    def test_markup_inside_raw_text_elements_is_not_reported_as_removed_tags(self):
        """nh3 keeps it as escaped text; listing p or a as removed would suggest
        allowlisted tags are being stripped."""
        cases = {
            '<iframe src="https://x"><p><a href="/y">fallback</a></p></iframe>':
                "tags=iframe attributes=iframe.src",
            "<textarea><p>example</p></textarea>": "tags=textarea attributes=",
            "<title><b>t</b></title>ok": "tags=title attributes=",
            "<noscript><p>n</p></noscript>ok": "tags=noscript attributes=",
            "<xmp><p>x</p></xmp>ok": "tags=xmp attributes=",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(self.removed(raw), expected)
