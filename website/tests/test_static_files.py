"""
Tests for serving CSS/JS/images from the app (#1528).

On the servers ``collectstatic`` runs while the image is built, and WhiteNoise
serves the result at ``/assets/`` under content-hashed names. The suite's own
settings use plain, unhashed storage (``settings_test.py``), so the classes here
switch back to the storage from ``settings.py`` and run a real ``collectstatic``
into a temporary folder.

What they guard, roughly in order:

- no template, stylesheet or script hard-codes ``/static/``, which Apache
  answers from an old folder that deploys never update;
- ``collectstatic`` works on this tree, and still fails on a broken reference;
- pages link only to hashed files that exist;
- a missing file or manifest is a 404 for that file, never a 500 for the page;
- settings fall back to the old ``/static/`` behaviour when ``whitenoise`` is
  missing from the image, and the image build and the server agree otherwise.
"""

import gzip
import html
import io
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.templatetags.static import static
from django.test import Client, SimpleTestCase, override_settings
from django.urls import reverse

from makeabilitylab import settings as base_settings
from website.models.news import DEFAULT_NEWS_IMAGE_FILENAMES
from website.tests.base import DatabaseTestCase
from website.tests.factories import ProjectRoleFactory

REPO_ROOT = Path(__file__).resolve().parents[2]

# The in-repo apps that ship templates or static files.
IN_REPO_APPS = ("website", "image_cropping", "sortedm2m_filter_horizontal_widget")

# "/static/" at the start of a path ("/static/x", url(/static/x)), or right
# after a hostname. A repo path in a comment ("website/static/website/x") is
# neither, so it doesn't match.
HARD_CODED_STATIC_RE = re.compile(r"(?<![\w.-])/static/|://[^\s\"'/]+/static/")


def hard_codes_static(text):
    """Whether our own source hard-codes a static URL, ``/static/`` or ``/assets/``.

    Another site's ``https://host/assets/...`` is fine. Rendered pages are checked
    with the pattern alone: there ``/assets/`` is right.
    """
    return bool(HARD_CODED_STATIC_RE.search(text) or re.search(r"(?<![\w.-])/assets/", text))


def in_repo_files(*suffixes):
    """Yield this repo's own (not vendored-minified) files with these suffixes."""
    for app in IN_REPO_APPS:
        for path in sorted((REPO_ROOT / app).rglob("*")):
            if path.suffix in suffixes and ".min." not in path.name:
                yield path


class HardCodedStaticUrlTests(SimpleTestCase):
    """Use ``{% static %}`` in templates and relative URLs in CSS and JS."""

    def test_no_hard_coded_static_urls(self):
        offenders = [
            f"{path.relative_to(REPO_ROOT)}:{number}"
            for path in in_repo_files(".html", ".css", ".js")
            for number, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1)
            if hard_codes_static(line)
        ]
        self.assertEqual(
            offenders, [],
            "Hard-coded static URL(s). On the servers Apache answers /static/ from "
            "an old folder, and /assets/ skips the hashed name. Use {% static %} in "
            "templates and a relative url(../img/...) in CSS:\n  " + "\n  ".join(offenders))

    def test_the_detector(self):
        for text in ("src='/static/website/x.png'", 'url("/static/x.png")',
                     "url(/static/x.png)", "https://example.edu/static/x.png",
                     "/static/x.js", "url(/assets/website/x.png)"):
            with self.subTest(text=text):
                self.assertTrue(hard_codes_static(text))
        for text in ("website/static/website/css/base.css", "url(../img/x.png)",
                     "static/x", "docs/assets/x.png", "https://example.edu/assets/x.js"):
            with self.subTest(text=text):
                self.assertFalse(hard_codes_static(text))
        self.assertNotRegex("/assets/website/x.png", HARD_CODED_STATIC_RE)

    def test_the_scan_reaches_css_js_and_templates(self):
        """A skipped folder would make the test above pass on nothing."""
        names = {path.name for path in in_repo_files(".html", ".css", ".js")}
        self.assertLessEqual({"top-navbar.css", "carousel.js", "base.html"}, names)


class CollectedStaticMixin:
    """Run a real ``collectstatic`` with the storage the servers use.

    Once per class, into a temporary ``STATIC_ROOT``. ``cls.manifest`` maps each
    source name to its hashed name.
    """

    @classmethod
    def setUpClass(cls):
        cls.static_root = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.enterClassContext(override_settings(
            STORAGES=base_settings.STORAGES,
            STATIC_URL=base_settings.STATIC_URL,
            STATIC_ROOT=cls.static_root,
            WHITENOISE_AUTOREFRESH=False,  # index the files at start-up, as a server does
        ))
        call_command("collectstatic", interactive=False, stdout=io.StringIO())
        manifest = Path(cls.static_root, "staticfiles.json").read_text(encoding="utf-8")
        cls.manifest = json.loads(manifest)["paths"]
        # Last: if collecting fails after TestCase has opened its transaction, the
        # connection stays broken and unrelated test classes fail too.
        super().setUpClass()

    def read_collected(self, name):
        return Path(self.static_root, name).read_text(encoding="utf-8")

    def assertOnlyHashedAssets(self, text):
        """No /static/ URL, and every /assets/ URL is a hashed file that exists.

        Returns the set of asset names found, so a caller can check that the
        page had some.
        """
        text = html.unescape(text)
        self.assertNotRegex(text, HARD_CODED_STATIC_RE)
        names = {
            name for name in re.findall(r"/assets/([^\s\"'<>()\\?#,]+)", text)
            if not name.endswith("/")  # a folder prefix handed to JS, not a file
        }
        hashed = set(self.manifest.values())
        self.assertEqual({n for n in names if n not in hashed}, set(),
                         "these URLs are not hashed files from the manifest")
        self.assertEqual({n for n in names if not Path(self.static_root, n).is_file()}, set())
        return names


class CollectStaticTests(CollectedStaticMixin, SimpleTestCase):

    def test_settings_serve_from_the_app(self):
        self.assertEqual(base_settings.STATIC_URL, "/assets/")
        self.assertEqual(base_settings.STATIC_SERVING, "app")

    def test_own_css_points_only_at_hashed_files(self):
        checked = 0
        for path in in_repo_files(".css"):
            name = path.relative_to(REPO_ROOT).as_posix().split("/static/", 1)[1]
            css = self.read_collected(self.manifest[name])
            with self.subTest(css=name):
                self.assertNotRegex(css, HARD_CODED_STATIC_RE)
                for url in re.findall(r"url\(\s*['\"]?([^'\")]+)", css):
                    if re.match(r"[a-z]+:|//|#", url):
                        continue  # data:, https: and in-page references
                    target = posixpath.normpath(posixpath.join(
                        posixpath.dirname(name), re.split(r"[?#]", url)[0]))
                    self.assertIn(target, self.manifest.values())
                    checked += 1
        self.assertGreaterEqual(checked, 4, "found too few url()s to mean anything")

    def test_navbar_and_footer_logos_are_rewritten(self):
        logos = "website/img/logos/"
        for css, images in (
            ("top-navbar", ("makelab_logo_white_no_text_100x67.png",
                            "makelab_logo_v3_white_with_colors_no_text_100x68.png")),
            ("footer", ("uw_solo_white_w_logo.png", "umd_logo_white.png")),
        ):
            text = self.read_collected(self.manifest[f"website/css/{css}.css"])
            for image in images:
                hashed = posixpath.basename(self.manifest[logos + image])
                with self.subTest(css=css, image=image):
                    self.assertIn(f"../img/logos/{hashed}", text)

    def test_names_used_by_templates_and_python_are_in_the_manifest(self):
        names = {f"website/img/news-thumbnails/{n}" for n in DEFAULT_NEWS_IMAGE_FILENAMES}
        for path in in_repo_files(".html"):
            names.update(re.findall(r"{%\s*static\s+[\"']([^\"']+)[\"']",
                                    path.read_text(encoding="utf-8")))
        for path in in_repo_files(".py"):
            if "tests" not in path.parts:
                names.update(re.findall(r"\bstatic\(\s*[\"']([^\"']+)[\"']",
                                        path.read_text(encoding="utf-8")))
        self.assertGreater(len(names), 40)
        self.assertEqual({n for n in names if n not in self.manifest}, set())

    def test_admin_media_is_hashed(self):
        for model, model_admin in admin.site._registry.items():
            with self.subTest(model=model.__name__):
                self.assertOnlyHashedAssets(str(model_admin.media))

    def test_unhashed_copies_are_kept(self):
        """makelab-logo.js builds art_data/*.json URLs itself, so it asks for the
        unhashed names; the deploy preflight compares against them too."""
        self.assertTrue(
            list(Path(self.static_root, "website/js/art_data").glob("santa.json")))

    def test_missing_name_gives_an_unhashed_url_instead_of_an_error(self):
        self.assertEqual(static("website/css/nope.css"), "/assets/website/css/nope.css")
        self.assertNotEqual(static("website/css/base.css"), "/assets/website/css/base.css")


class ServedPagesTests(CollectedStaticMixin, DatabaseTestCase):
    """Pages and files through the test client, i.e. through WhiteNoise."""

    def setUp(self):
        super().setUp()
        self.person = self.make_person(first_name="Static", last_name="Tester")
        self.project = self.make_project(
            name="Static Project", is_visible=True, start_date=date(2022, 1, 1))
        self.make_publication(title="Static Paper", authors=[self.person]
                              ).projects.add(self.project)
        ProjectRoleFactory(person=self.person, project=self.project)
        # No image, so the pages fall back to a default news thumbnail.
        self.news = self.make_news_item(title="Static News", author=self.person, image=None)

    def assertPage(self, url, status=200):
        response = self.client.get(url)
        self.assertEqual(response.status_code, status)
        self.assertTrue(self.assertOnlyHashedAssets(response.content.decode()),
                        "the page links to no static files at all")

    def test_public_pages(self):
        pages = [reverse(f"website:{name}") for name in (
            "index", "people", "publications", "awards", "projects", "news_listing")]
        pages += [
            reverse("website:project", kwargs={"project_name": self.project.short_name}),
            reverse("website:member_by_id", kwargs={"member_id": self.person.id}),
            reverse("website:news_item_by_id", kwargs={"id": self.news.id}),
            reverse("admin:login"),
        ]
        for url in pages:
            with self.subTest(url=url):
                self.assertPage(url)
        with self.subTest(url="404"):
            self.assertPage("/no-such-page-1528/", status=404)

    def test_admin_pages(self):
        """News has the rich text editor, Person a cropper, Publication the
        sortable picker, Banner the upload check."""
        self.client.force_login(
            get_user_model().objects.create_superuser("boss", "boss@example.com", "pw"))
        names = ["admin:index", "website:view_project_people"]
        names += [f"admin:website_{model}_add"
                  for model in ("news", "person", "publication", "banner", "project")]
        for name in names:
            with self.subTest(page=name):
                self.assertPage(reverse(name))

    def get_asset(self, url, **headers):
        """GET a static file and return ``(response, body)``.

        Reading the body to the end is also what closes the file. Calling
        ``response.close()`` directly would close the test's database connection.
        """
        response = self.client.get(url, headers=headers)
        self.assertEqual(response.status_code, 200)
        return response, response.getvalue()

    def test_hashed_file_is_cached_forever_and_compressed(self):
        url = static("website/css/base.css")
        response, body = self.get_asset(url, **{"accept-encoding": "gzip"})
        self.assertIn("immutable", response["Cache-Control"])
        self.assertEqual(response["Content-Encoding"], "gzip")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertIn("text/css", response["Content-Type"])
        self.assertEqual(gzip.decompress(body).decode(),
                         self.read_collected(url.removeprefix("/assets/")))

    def test_unhashed_file_is_cached_briefly(self):
        response, _ = self.get_asset("/assets/website/css/base.css")
        self.assertIn("max-age=60", response["Cache-Control"])
        self.assertNotIn("immutable", response["Cache-Control"])

    def test_unknown_file_is_our_404(self):
        response = self.client.get("/assets/website/css/nope.css")
        self.assertEqual(response.status_code, 404)
        self.assertTemplateUsed(response, "website/404.html")


class MissingCollectedFilesTests(DatabaseTestCase):

    def test_pages_render_without_a_manifest(self):
        with tempfile.TemporaryDirectory() as empty, override_settings(
                STORAGES=base_settings.STORAGES, STATIC_URL=base_settings.STATIC_URL,
                STATIC_ROOT=empty, WHITENOISE_AUTOREFRESH=False):
            response = Client().get(reverse("website:index"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "/assets/website/css/base.css")


class CollectStaticStrictnessTests(SimpleTestCase):

    def test_a_broken_css_reference_fails_collectstatic(self):
        """Rendering forgives a missing file; the image build must not."""
        with tempfile.TemporaryDirectory() as source, tempfile.TemporaryDirectory() as root:
            Path(source, "broken.css").write_text("a { background: url(gone.png); }")
            with override_settings(
                    STORAGES=base_settings.STORAGES, STATIC_URL=base_settings.STATIC_URL,
                    STATIC_ROOT=root, STATICFILES_DIRS=[source],
                    STATICFILES_FINDERS=["django.contrib.staticfiles.finders.FileSystemFinder"]):
                with self.assertRaisesRegex(ValueError, "gone.png"):
                    call_command("collectstatic", interactive=False,
                                 stdout=io.StringIO(), stderr=io.StringIO())


class StaticSettingsTests(SimpleTestCase):
    """settings.py picks the backend at import time, so load it in a subprocess."""

    SERVER_INI = ("[Django]\nSECRET_KEY = test-only-not-a-real-key\n"
                  "ALLOWED_HOSTS = site.example.edu\n")

    def load(self, django_env=None, ini="", hide_whitenoise=False):
        """Import settings with ``ini`` as config.ini and return what it decided."""
        code = (
            "import configparser, importlib.util as u, json, sys\n"
            f"INI = {ini!r}\n"
            "def _read(self, filenames, encoding=None):\n"
            "    self.read_string(INI)\n"
            "    return [filenames]\n"
            "configparser.ConfigParser.read = _read\n"
            + ("sys.modules['whitenoise'] = None\n"
               "_f = u.find_spec\n"
               "u.find_spec = lambda n, *a, **k: None if n == 'whitenoise' else _f(n, *a, **k)\n"
               if hide_whitenoise else "")
            + "from makeabilitylab import settings as s\n"
            "print(json.dumps({'url': s.STATIC_URL, 'root': s.STATIC_ROOT, 'debug': s.DEBUG,\n"
            "  'storages': s.STORAGES, 'serving': s.STATIC_SERVING,\n"
            "  'middleware': s.MIDDLEWARE}))\n"
        )
        env = {k: v for k, v in os.environ.items()
               if k not in ("DJANGO_ENV", "DJANGO_SETTINGS_MODULE")}
        if django_env:
            env["DJANGO_ENV"] = django_env
        out = subprocess.run([sys.executable, "-c", code], cwd=settings.BASE_DIR,
                             env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        return json.loads(out.stdout.strip().splitlines()[-1])

    def test_image_build_and_servers_pick_the_same_backend(self):
        """The build has no DJANGO_ENV and no config.ini. If it skipped the
        manifest that a server then expects, every page would lose its styling."""
        build = self.load()
        for env in ("TEST", "PROD"):
            with self.subTest(env=env):
                server = self.load(env, self.SERVER_INI)
                for key in ("url", "root", "storages", "serving"):
                    self.assertEqual(build[key], server[key], key)
        self.assertEqual(build["url"], "/assets/")
        # Outside the checkout: the bind mount at /code would hide it.
        self.assertFalse(build["root"].startswith(str(REPO_ROOT)))

    def test_debug_does_not_change_the_backend(self):
        local = self.load("DEBUG")
        self.assertTrue(local["debug"])
        self.assertEqual(local["storages"], self.load()["storages"])

    def test_whitenoise_runs_right_after_the_security_middleware(self):
        middleware = self.load()["middleware"]
        security = middleware.index("django.middleware.security.SecurityMiddleware")
        self.assertEqual(middleware[security + 1],
                         "whitenoise.middleware.WhiteNoiseMiddleware")

    def test_settings_load_in_legacy_mode_without_the_package(self):
        """Mid-deploy an old image can restart on the new checkout."""
        result = self.load("TEST", self.SERVER_INI, hide_whitenoise=True)
        self.assertEqual(result["url"], "/static/")
        self.assertTrue(result["serving"].startswith("legacy"))
        self.assertNotIn("whitenoise", json.dumps([result["middleware"], result["storages"]]))
        self.assertEqual(result["storages"]["staticfiles"]["BACKEND"],
                         "django.contrib.staticfiles.storage.StaticFilesStorage")
