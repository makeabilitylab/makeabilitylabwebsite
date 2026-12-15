"""
Regression tests for the django-ckeditor -> django-prose-editor migration (#1269):

- `News.content` (ProseEditorField, sanitize=True) preserves our real markup and
  drops only `style` on `<img>` when it sanitizes.
- the staff-only image upload picker view (auth gate, CKEditor-protocol callback,
  rejection of non-image payloads), and
- the `normalize_news_image_styles` command that makes legacy images responsive.

The allowlist snapshot, the negative sanitizer cases and the import-map check
guard dependency bumps of django-prose-editor / django-js-asset (#1497): the
positive markup tests above stay green when upstream widens the allowlist or
drops the editor's import map, so these fail loudly instead.
"""

import json
import pprint
import re
import shutil
import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.templatetags.static import static
from django.test import SimpleTestCase, override_settings
from django.urls import reverse

from website.models import News
from website.management.commands.normalize_news_image_styles import (
    normalize_image_dimensions,
)
from website.tests.base import DatabaseTestCase
from website.tests.factories import _GIF_1PX

# Representative legacy News body covering every tag our 51-post production audit
# found, plus an image carrying the CKEditor-style inline dimensions we want gone.
LEGACY_HTML = (
    "<h2>Big news</h2>"
    "<p>Congrats to <strong>Chu</strong> and <em>Jared</em>! "
    '<a href="https://example.com/x" target="_blank" rel="noopener">Read more</a>.</p>'
    "<ul><li>One</li><li>Two</li></ul>"
    "<blockquote>A quote.</blockquote>"
    "<p><code>pip install x</code></p>"
    '<img alt="Chu presenting" src="/media/uploads/2024/01/01/CHU.JPG" '
    'style="width:100%;height:300px" width="600" height="300" />'
)

_TMP_MEDIA = tempfile.mkdtemp()


def tearDownModule():
    shutil.rmtree(_TMP_MEDIA, ignore_errors=True)


class NewsContentSanitizeTests(DatabaseTestCase):
    """The ProseEditorField sanitizer (extension-derived nh3 allowlist)."""

    def _sanitize(self, html):
        news = self.make_news_item()
        return News._meta.get_field("content").clean(html, news)

    def test_preserves_rich_markup(self):
        out = self._sanitize(LEGACY_HTML)
        # Structure and text survive.
        self.assertIn("<h2>Big news</h2>", out)
        self.assertIn("<strong>Chu</strong>", out)
        self.assertIn("<em>Jared</em>", out)
        self.assertIn("<li>One</li>", out)
        self.assertIn("<blockquote>", out)
        self.assertIn("<code>pip install x</code>", out)
        # Links keep href and target.
        self.assertIn('href="https://example.com/x"', out)
        self.assertIn('target="_blank"', out)
        # The image itself (src/alt) survives.
        self.assertIn('src="/media/uploads/2024/01/01/CHU.JPG"', out)
        self.assertIn('alt="Chu presenting"', out)

    def test_drops_inline_style_on_images(self):
        out = self._sanitize(LEGACY_HTML)
        # The Image extension allows src/alt/width/height but NOT style, so the
        # inline style="width:100%;height:300px" is removed.
        self.assertNotIn("style=", out)


# The keyword arguments django-prose-editor passes to nh3.Cleaner for
# News.content, as of django-prose-editor 0.30.0. A dependency bump that changes
# them fails test_cleaner_kwargs_match_snapshot. To update deliberately: run that
# test. In its diff, "-" lines are this pinned value and "+" lines are what the
# new version passes, and the full new value is printed after the diff. Confirm
# every added tag, attribute or option is safe for public News pages (no event
# handlers, no srcset, no new URL-bearing attributes or URL schemes), then paste
# the printed value here and say why in the PR.
EXPECTED_NEWS_ALLOWLIST = {
    "tags": [
        "a", "blockquote", "code", "em", "figcaption", "figure", "h2", "h3",
        "h4", "hr", "img", "li", "ol", "p", "s", "span", "strong", "sub", "sup",
        "u", "ul",
    ],
    "attributes": {
        "a": ["href", "rel", "target", "title"],
        "blockquote": ["class", "style"],
        "figure": ["class"],
        "h1": ["class", "style"],
        "h2": ["class", "style"],
        "h3": ["class", "style"],
        "h4": ["class", "style"],
        "h5": ["class", "style"],
        "h6": ["class", "style"],
        "img": ["alt", "data-file", "height", "src", "width"],
        "ol": ["data-type", "start", "type"],
        "p": ["class", "style"],
        "span": ["class", "style"],
    },
    "link_rel": None,
}


def _news_cleaner_kwargs():
    """Return the kwargs News.content's sanitizer passes to ``nh3.Cleaner``.

    Builds a fresh sanitizer through upstream's ``create_sanitizer`` (what
    ``ProseEditorField(sanitize=True)`` calls) with ``nh3.Cleaner`` patched, so
    the snapshot sees exactly what reaches nh3, sets turned into sorted lists.
    Imported here, not at module level, so an upstream rename fails only the
    snapshot test, not the whole module.
    """
    from django_prose_editor.fields import create_sanitizer

    field = News._meta.get_field("content")
    with mock.patch("nh3.Cleaner") as cleaner:
        create_sanitizer(field.config["extensions"])
    cleaner.assert_called_once()
    out = {}
    for key, value in cleaner.call_args.kwargs.items():
        if isinstance(value, set):
            out[key] = sorted(value)
        elif isinstance(value, dict):
            out[key] = {
                tag: sorted(attrs) if isinstance(attrs, set) else attrs
                for tag, attrs in sorted(value.items())
            }
        else:
            out[key] = value
    return out


class NewsContentSanitizerGuardTests(SimpleTestCase):
    """What the News sanitizer must remove, and a snapshot of what it allows.

    Pure logic: ``ProseEditorField.clean()`` runs nh3 and never touches the DB.
    """

    def _sanitize(self, html):
        return News._meta.get_field("content").clean(html, None)

    def test_cleaner_kwargs_match_snapshot(self):
        self.maxDiff = None
        actual = _news_cleaner_kwargs()
        self.assertEqual(
            EXPECTED_NEWS_ALLOWLIST, actual,
            "\nNew value to paste into EXPECTED_NEWS_ALLOWLIST after review:\n"
            + pprint.pformat(actual, width=88),
        )

    def test_strips_script_elements(self):
        out = self._sanitize("<p>Hi</p><script>alert(1)</script>")
        self.assertIn("<p>Hi</p>", out)
        self.assertNotIn("<script", out)
        self.assertNotIn("alert(1)", out)

    def test_strips_event_handler_attributes(self):
        # (input, a fragment that must survive)
        cases = [
            ('<p><img src="/media/x.png" alt="x" onerror="alert(1)"></p>',
             'src="/media/x.png"'),
            ('<p onclick="alert(1)">Hi</p>', "Hi</p>"),
            ('<p><a href="https://example.com" onmouseover="alert(1)">x</a></p>',
             'href="https://example.com"'),
            ('<h2 onfocus="alert(1)">Title</h2>', "Title</h2>"),
            ('<p><span onload="alert(1)">x</span></p>', "x</span>"),
        ]
        for html, kept in cases:
            with self.subTest(html=html):
                out = self._sanitize(html)
                self.assertIn(kept, out)
                self.assertNotRegex(out, r"(?i)\son[a-z]+\s*=")
                self.assertNotIn("alert(1)", out)

    def test_strips_javascript_urls(self):
        # (input, a fragment that must survive)
        cases = [
            ('<p><a href="javascript:alert(1)">x</a></p>', "x</a>"),
            ('<p><a href=" JavaScript:alert(1)">x</a></p>', "x</a>"),
            ('<p><img src="javascript:alert(1)" alt="x"></p>', 'alt="x"'),
        ]
        for html, kept in cases:
            with self.subTest(html=html):
                out = self._sanitize(html)
                self.assertIn(kept, out)
                self.assertNotIn("javascript:", out.lower())

    def test_img_keeps_only_safe_attributes(self):
        out = self._sanitize(
            '<p><img src="/media/x.png" alt="x" srcset="javascript:alert(1) 1x" '
            'class="evil" onerror="alert(1)"></p>'
        )
        self.assertIn('src="/media/x.png"', out)
        self.assertIn('alt="x"', out)
        for attr in ("srcset=", "class=", "onerror="):
            with self.subTest(attr=attr):
                self.assertNotIn(attr, out)


class NewsImageUploadViewTests(DatabaseTestCase):
    """The staff-only picker view wired to prose-editor's Figure pickerUrl."""

    def setUp(self):
        self.url = reverse("website:news_image_upload")
        User = get_user_model()
        self.staff = User.objects.create_user(
            username="editor", password="pw", is_staff=True
        )
        # The picker is limited to accounts that can edit News.
        self.staff.user_permissions.add(
            Permission.objects.get(codename="add_news", content_type__app_label="website"))
        self.staff_without_news = User.objects.create_user(
            username="contributor", password="pw", is_staff=True
        )

    def test_staff_without_news_permission_is_refused(self):
        self.client.force_login(self.staff_without_news)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        resp = self.client.post(self.url, {"CKEditorFuncNum": "1"})
        self.assertEqual(resp.status_code, 403)

    @override_settings(MEDIA_ROOT=_TMP_MEDIA)
    def test_negative_func_num_survives_the_upload(self):
        """The editor numbers its callbacks -1, -2, ... (``--_ckFuncNum`` in
        django-prose-editor's figure.js). Dropping the minus-signed number saved
        the file but never inserted the image, with no error shown."""
        self.client.force_login(self.staff)
        resp = self.client.get(self.url, {"CKEditorFuncNum": "-1"})
        self.assertIn('name="CKEditorFuncNum" value="-1"', resp.content.decode())

        upload = SimpleUploadedFile("negative.gif", _GIF_1PX, content_type="image/gif")
        resp = self.client.post(self.url, {"CKEditorFuncNum": "-1", "upload": upload})
        self.assertIn("/uploads/", resp.context["uploaded_url"])
        # The script the popup runs, not just the context. |escapejs writes "-"
        # as \u002D, which JavaScript reads back as "-1".
        body = resp.content.decode()
        self.assertIn('var n = "\\u002D1";', body)
        self.assertIn("callFunction(n, url", body)

    def test_malformed_negative_func_num_is_dropped(self):
        self.client.force_login(self.staff)
        for value in ("-", "--1", "1-1", "-1\n", "-1;alert(1)", "-\u0663"):
            with self.subTest(value=value):
                resp = self.client.get(self.url, {"CKEditorFuncNum": value})
                self.assertEqual(resp.context["func_num"], "")

    def test_non_numeric_func_num_is_dropped(self):
        self.client.force_login(self.staff)
        resp = self.client.get(self.url, {"CKEditorFuncNum": "1);alert(1"})
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("alert(1", resp.content.decode())

    def test_non_ascii_digit_func_num_is_dropped(self):
        """str.isdigit() accepts "\u00b2" and Arabic-Indic digits; the editor only sends 0-9."""
        self.client.force_login(self.staff)
        for value in ("\u00b2", "\u0663"):
            with self.subTest(value=value):
                resp = self.client.get(self.url, {"CKEditorFuncNum": value})
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.context["func_num"], "")

    def test_requires_staff(self):
        # Anonymous users are redirected to the admin login, not served the form.
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/admin/login", resp["Location"])

    def test_get_renders_form_with_func_num(self):
        self.client.force_login(self.staff)
        resp = self.client.get(self.url, {"CKEditorFuncNum": "7"})
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn('name="upload"', body)
        self.assertIn('name="alt_text"', body)
        self.assertIn('value="7"', body)  # round-tripped func num

    @override_settings(MEDIA_ROOT=_TMP_MEDIA)
    def test_post_saves_and_calls_back(self):
        self.client.force_login(self.staff)
        upload = SimpleUploadedFile("photo.gif", _GIF_1PX, content_type="image/gif")
        resp = self.client.post(
            self.url,
            {"CKEditorFuncNum": "7", "alt_text": "A description", "upload": upload},
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        # Calls the CKEditor-protocol callback with the func num + saved URL.
        self.assertIn("callFunction", body)
        self.assertIn("/uploads/", body)
        self.assertIn("PHOTO.GIF", body)  # get_ckeditor_image_filename uppercases
        self.assertIn("A description", body)

    @override_settings(MEDIA_ROOT=_TMP_MEDIA)
    def test_rejects_non_image_payload(self):
        self.client.force_login(self.staff)
        evil = SimpleUploadedFile(
            "evil.svg", b"<svg onload=alert(1)></svg>", content_type="image/svg+xml"
        )
        resp = self.client.post(
            self.url, {"CKEditorFuncNum": "7", "upload": evil}
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertNotIn("callFunction", body)  # no insertion happened
        self.assertIn("upload", body)  # re-rendered the form


class NewsAdminWidgetTests(DatabaseTestCase):
    """The News admin renders the prose-editor widget wired to our upload view."""

    def test_admin_add_page_renders_prose_editor(self):
        User = get_user_model()
        boss = User.objects.create_superuser("boss", "boss@example.com", "pw")
        self.client.force_login(boss)
        resp = self.client.get(reverse("admin:website_news_add"))
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        # The ProseEditorField widget injects its static assets via Media...
        self.assertIn("django_prose_editor", body)
        # ...and the Figure pickerUrl points at our staff-only upload view.
        self.assertIn(reverse("website:news_image_upload"), body)

    def test_admin_add_page_has_import_map_before_module_scripts(self):
        """The editor's ES modules import bare specifiers ("django-prose-editor/
        editor"), so without the import map, or with it after the module scripts,
        the editor never boots in a browser. Server-side tests can't see that, so
        pin the rendered markup."""
        User = get_user_model()
        boss = User.objects.create_superuser("boss", "boss@example.com", "pw")
        self.client.force_login(boss)
        body = self.client.get(reverse("admin:website_news_add")).content.decode()
        # A commented-out script never runs, so ignore HTML comments.
        body = re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL)

        # Tolerate extra attributes (a CSP nonce, say) on every script tag.
        maps = list(re.finditer(
            r'<script\b[^>]*\stype="importmap"[^>]*>(.*?)</script>', body, re.DOTALL))
        self.assertEqual(len(maps), 1, "expected exactly one import map")
        imports = json.loads(maps[0].group(1))["imports"]
        self.assertEqual(
            imports.get("django-prose-editor/editor"),
            static("django_prose_editor/editor.js"),
        )
        self.assertEqual(
            imports.get("django-prose-editor/configurable"),
            static("django_prose_editor/configurable.js"),
        )

        # Every module script, inline or external, in page order. Attribute
        # order is js-asset's choice, so match either order.
        modules = [
            (m.start(), re.search(r'\ssrc="([^"]+)"', m.group(0)))
            for m in re.finditer(r'<script\b[^>]*\stype="module"[^>]*>', body)
        ]
        srcs = {src.group(1) for _, src in modules if src}
        for src in (static("django_prose_editor/editor.js"),
                    static("django_prose_editor/configurable.js")):
            with self.subTest(src=src):
                self.assertIn(src, srcs)
        self.assertTrue(modules, "no module scripts on the page")
        self.assertLess(maps[0].start(), modules[0][0],
                        "the import map must come before every module script")


class NormalizeNewsImageStylesTests(DatabaseTestCase):
    """The idempotent legacy-image normalizer (command + transform fn)."""

    def test_transform_strips_dimensions_preserves_markup(self):
        out = normalize_image_dimensions(LEGACY_HTML)
        # All inline dimensions gone (style decls AND width/height attributes).
        self.assertNotIn("style=", out)
        self.assertNotIn("width=", out)
        self.assertNotIn("height=", out)
        self.assertNotIn("width:", out)
        # The image and the rest of the markup are untouched.
        self.assertIn('src="/media/uploads/2024/01/01/CHU.JPG"', out)
        self.assertIn('alt="Chu presenting"', out)
        self.assertIn('href="https://example.com/x"', out)
        self.assertIn("<blockquote>", out)

    def test_transform_is_idempotent(self):
        once = normalize_image_dimensions(LEGACY_HTML)
        twice = normalize_image_dimensions(once)
        self.assertEqual(once, twice)

    def test_command_updates_rows(self):
        # Factory create() saves without full_clean, so the raw legacy HTML
        # (with inline dimensions) persists, mimicking a pre-migration row.
        news = self.make_news_item(content=LEGACY_HTML)
        call_command("normalize_news_image_styles")
        news.refresh_from_db()
        self.assertNotIn("style=", news.content)
        self.assertNotIn("width=", news.content)
        self.assertIn('src="/media/uploads/2024/01/01/CHU.JPG"', news.content)
