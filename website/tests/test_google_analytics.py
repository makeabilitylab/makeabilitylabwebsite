"""
Google Analytics loads on the production site only.

``base.html`` used to decide with Django's ``debug`` template variable, so a
server was left out of the analytics only while it ran with DEBUG on. Both
servers now run with DEBUG off (``resolve_debug`` in settings.py), which would
have started counting test-site traffic, so the decision is made on
``DJANGO_ENV`` instead: ``PROD`` loads the tag, and every other environment
(TEST, local dev, CI) does not, whatever ``DEBUG`` is.
"""

from django.test import override_settings
from django.urls import reverse

from website.tests.base import DatabaseTestCase

GA_TAG = "googletagmanager.com/gtag/js"


class GoogleAnalyticsGatingTests(DatabaseTestCase):

    def _page(self):
        response = self.client.get(reverse("website:people"))
        self.assertEqual(response.status_code, 200)
        return response

    @override_settings(DJANGO_ENV="PROD", DEBUG=False)
    def test_production_loads_analytics(self):
        self.assertContains(self._page(), GA_TAG)

    def test_other_environments_do_not_load_analytics(self):
        for env in ("TEST", "DEBUG", None, "prod", "PRODUCTION"):
            for debug in (False, True):
                with self.subTest(env=env, debug=debug), override_settings(
                    DJANGO_ENV=env, DEBUG=debug
                ):
                    self.assertNotContains(self._page(), GA_TAG)
