"""Tests for ``read_server_setting`` in ``makeabilitylab/settings.py``.

The deployed sites (DJANGO_ENV of PROD or TEST) must refuse to start without a
real SECRET_KEY and ALLOWED_HOSTS in config.ini, instead of silently running on
defaults that are published in this public repository. Local dev keeps its
convenient fallbacks. Pure logic, no DB.
"""
import contextlib
import io
import json
import os
import subprocess
import sys
from configparser import ConfigParser

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

from makeabilitylab.settings import (
    _PUBLIC_DEV_SECRET_KEY,
    csrf_trusted_origins,
    resolve_debug,
    parse_allowed_hosts,
    read_server_setting,
    safe_config_get,
)

# ConfigParser treats '%' as interpolation syntax, so a literal '%' in an .ini
# value is written '%%'; config.get() hands back the single-'%' original.
ESCAPED_DEV_KEY = _PUBLIC_DEV_SECRET_KEY.replace('%', '%%')



def make_config(**django_options):
    """Build a ConfigParser with the given options in its [Django] section."""
    config = ConfigParser()
    if django_options:
        config['Django'] = django_options
    return config


class ReadServerSettingTests(SimpleTestCase):

    def test_configured_value_is_used_everywhere(self):
        config = make_config(SECRET_KEY='a-real-key')
        for env in ('PROD', 'TEST', 'DEBUG', None):
            with self.subTest(env=env):
                self.assertEqual(
                    read_server_setting(config, 'SECRET_KEY', env, 'dev'), 'a-real-key')

    def test_missing_option_falls_back_off_server(self):
        for env in ('DEBUG', None):
            with self.subTest(env=env):
                self.assertEqual(
                    read_server_setting(make_config(), 'ALLOWED_HOSTS', env, '*'), '*')

    def test_missing_option_raises_on_servers(self):
        for env in ('PROD', 'TEST'):
            with self.subTest(env=env):
                # The file was read (it has a [Django] section) but lacks the option.
                with self.assertRaises(ImproperlyConfigured) as ctx:
                    read_server_setting(make_config(DEBUG='False'), 'SECRET_KEY', env, 'dev')
                self.assertIn('must set', str(ctx.exception))

    def test_missing_section_raises_on_servers(self):
        # config.ini absent entirely -> ConfigParser has no [Django] section.
        with self.assertRaises(ImproperlyConfigured):
            read_server_setting(ConfigParser(), 'ALLOWED_HOSTS', 'PROD', '*')

    def test_unread_config_gets_its_own_message(self):
        """An unreadable/missing file must not be reported as a missing option."""
        with self.assertRaises(ImproperlyConfigured) as ctx:
            read_server_setting(ConfigParser(), 'SECRET_KEY', 'TEST', 'dev')
        self.assertIn('not read', str(ctx.exception))

    def test_option_in_wrong_section_raises_on_servers(self):
        # Section names are case-sensitive: [django] is not [Django].
        config = ConfigParser()
        config['django'] = {'SECRET_KEY': 'a-real-key'}
        with self.assertRaises(ImproperlyConfigured):
            read_server_setting(config, 'SECRET_KEY', 'PROD', 'dev')

    def test_blank_option_raises_on_servers(self):
        for env in ('PROD', 'TEST'):
            with self.subTest(env=env):
                with self.assertRaises(ImproperlyConfigured):
                    read_server_setting(make_config(SECRET_KEY='   '), 'SECRET_KEY', env, 'dev')

    def test_public_dev_key_is_rejected_on_servers(self):
        """A config.ini that copies the key from this repo is no better than none."""
        config = make_config(SECRET_KEY=ESCAPED_DEV_KEY)
        with self.assertRaises(ImproperlyConfigured):
            read_server_setting(config, 'SECRET_KEY', 'PROD', 'dev')
        # ...but it is still fine for local dev.
        self.assertEqual(
            read_server_setting(config, 'SECRET_KEY', 'DEBUG', 'dev'), _PUBLIC_DEV_SECRET_KEY)

    def test_error_names_the_option_but_never_a_value(self):
        config = make_config(SECRET_KEY=ESCAPED_DEV_KEY)
        with self.assertRaises(ImproperlyConfigured) as ctx:
            read_server_setting(config, 'SECRET_KEY', 'PROD', 'dev')
        self.assertIn('SECRET_KEY', str(ctx.exception))
        self.assertNotIn(_PUBLIC_DEV_SECRET_KEY, str(ctx.exception))


class ParseAllowedHostsTests(SimpleTestCase):

    def test_strips_and_drops_empty_entries(self):
        self.assertEqual(
            parse_allowed_hosts(' a.edu ,b.edu,, ', 'PROD'), ['a.edu', 'b.edu'])

    def test_multiline_ini_value(self):
        # An indented continuation line in config.ini arrives with a newline.
        self.assertEqual(
            parse_allowed_hosts('a.edu,\nb.edu', 'TEST'), ['a.edu', 'b.edu'])

    def test_no_hostnames_raises_on_servers(self):
        for value in (',', ' , ,'):
            with self.subTest(value=value):
                with self.assertRaises(ImproperlyConfigured):
                    parse_allowed_hosts(value, 'PROD')

    def test_wildcard_is_accepted(self):
        # Accepted on the servers too (with a printed warning): rejecting it
        # could take down a site whose config has always relied on it.
        self.assertEqual(parse_allowed_hosts('*', 'PROD'), ['*'])
        self.assertEqual(parse_allowed_hosts('*', None), ['*'])


class ConfigErrorsNeverLeakValuesTests(SimpleTestCase):
    """configparser quotes the bad value in its errors; ours must not.

    These messages reach the deploy preflight's log, which is public.
    """

    SECRET = "abc%xyzTAILSECRET"  # a bare % is an interpolation syntax error

    def raw_config(self, text):
        config = ConfigParser()
        config.read_string(text)
        return config

    def test_bare_percent_in_secret_key(self):
        config = self.raw_config(f"[Django]\nSECRET_KEY={self.SECRET}\n")
        with self.assertRaises(ImproperlyConfigured) as ctx:
            read_server_setting(config, 'SECRET_KEY', 'PROD', 'dev')
        self.assertNotIn('TAILSECRET', str(ctx.exception))
        self.assertIn('SECRET_KEY', str(ctx.exception))
        # `from None`: the original configparser error must not ride along.
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(ctx.exception.__suppress_context__)

    def test_missing_interpolation_target(self):
        config = self.raw_config("[Postgres]\nPASSWORD=hunter2%(nope)s\n")
        with self.assertRaises(ImproperlyConfigured) as ctx:
            safe_config_get(config, 'Postgres', 'PASSWORD')
        self.assertNotIn('hunter2', str(ctx.exception))

    def test_escaped_percent_reads_normally(self):
        config = self.raw_config("[Django]\nSECRET_KEY=abc%%def\n")
        self.assertEqual(safe_config_get(config, 'Django', 'SECRET_KEY'), 'abc%def')


class ResolveDebugTests(SimpleTestCase):
    """DEBUG can never be switched on for a deployed site."""

    def test_always_false_on_servers_even_if_config_says_true(self):
        for env in ('PROD', 'TEST'):
            with self.subTest(env=env):
                debug, _ = resolve_debug(make_config(DEBUG='True'), env)
                self.assertFalse(debug)

    def test_config_wins_off_server(self):
        self.assertTrue(resolve_debug(make_config(DEBUG='True'), None)[0])
        self.assertFalse(resolve_debug(make_config(DEBUG='False'), 'DEBUG')[0])

    def test_django_env_debug_turns_it_on_without_config(self):
        self.assertTrue(resolve_debug(make_config(), 'DEBUG')[0])

    def test_default_is_false(self):
        self.assertFalse(resolve_debug(make_config(), None)[0])

    def test_boolean_spellings_off_server(self):
        for value, expected in (('yes', True), ('on', True), ('1', True),
                                ('no', False), ('off', False), ('0', False)):
            with self.subTest(value=value):
                self.assertIs(resolve_debug(make_config(DEBUG=value), None)[0], expected)

    def test_bad_value_off_server_fails_without_quoting_it(self):
        with self.assertRaises(ImproperlyConfigured) as ctx:
            resolve_debug(make_config(DEBUG='maybeSECRETISH'), None)
        self.assertIn('DEBUG', str(ctx.exception))
        self.assertNotIn('maybeSECRETISH', str(ctx.exception))


class CsrfTrustedOriginsTests(SimpleTestCase):
    """Only this site's own hostnames are trusted for cross-origin form posts."""

    def test_one_https_origin_per_hostname_on_servers(self):
        self.assertEqual(
            csrf_trusted_origins(['a.example.edu', 'b.example.edu'], 'PROD'),
            ['https://a.example.edu', 'https://b.example.edu'])

    def test_star_is_never_trusted(self):
        self.assertEqual(csrf_trusted_origins(['*'], 'TEST'), [])

    def test_leading_dot_covers_the_domain_and_its_subdomains(self):
        self.assertEqual(
            csrf_trusted_origins(['.example.org'], 'PROD'),
            ['https://example.org', 'https://*.example.org'])

    def test_empty_off_server(self):
        self.assertEqual(csrf_trusted_origins(['localhost'], None), [])
        self.assertEqual(csrf_trusted_origins(['localhost'], 'DEBUG'), [])

    def test_hostnames_are_lowercased(self):
        """Browsers send a lowercase Origin; Django compares it case-sensitively."""
        self.assertEqual(
            csrf_trusted_origins(['MakeabilityLab.CS.Washington.edu', '.Example.ORG'], 'PROD'),
            ['https://makeabilitylab.cs.washington.edu', 'https://example.org',
             'https://*.example.org'])

    def test_bare_dot_is_skipped(self):
        self.assertEqual(csrf_trusted_origins(['.', 'a.example.edu'], 'TEST'),
                         ['https://a.example.edu'])

    def test_entries_that_are_not_hostnames_are_skipped(self):
        """A typo must not yield a malformed origin that also hides the warning."""
        bad = ['..', '.*', '..example.org', 'a..b.org', '-a.org', 'a b.org', '*.example.org',
               'https://a.example.org', 'a.example.org/', '[::1]']
        origins, printed = self._printed(['*'] + bad, 'PROD')
        self.assertEqual(origins, [])
        self.assertIn('WARNING: CSRF_TRUSTED_ORIGINS is empty', printed)

    def test_hostname_shapes_that_are_kept(self):
        self.assertEqual(
            csrf_trusted_origins(['localhost', '127.0.0.1', 'a-b.example.edu:8443', '.x1.org'],
                                 'TEST'),
            ['https://localhost', 'https://127.0.0.1', 'https://a-b.example.edu:8443',
             'https://x1.org', 'https://*.x1.org'])

    def _printed(self, hosts, env):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            origins = csrf_trusted_origins(hosts, env)
        return origins, out.getvalue()

    def test_empty_list_on_a_server_prints_a_warning(self):
        for hosts in (['*'], ['.'], ['*', '.']):
            for env in ('PROD', 'TEST'):
                with self.subTest(hosts=hosts, env=env):
                    origins, printed = self._printed(hosts, env)
                    self.assertEqual(origins, [])
                    self.assertIn('WARNING: CSRF_TRUSTED_ORIGINS is empty', printed)

    def test_no_warning_when_a_hostname_is_listed_or_off_server(self):
        self.assertEqual(self._printed(['*', 'a.example.edu'], 'PROD')[1], '')
        self.assertEqual(self._printed(['*'], None)[1], '')
        self.assertEqual(self._printed(['*'], 'DEBUG')[1], '')


class DebugToolbarWiringTests(SimpleTestCase):
    """The toolbar's app, middleware and URLs appear together or not at all."""

    def test_app_middleware_and_urls_agree_with_the_flag(self):
        from django.conf import settings
        from django.urls import NoReverseMatch, reverse
        enabled = settings.DEBUG_TOOLBAR_ENABLED
        self.assertEqual('debug_toolbar' in settings.INSTALLED_APPS, enabled)
        self.assertEqual(
            'debug_toolbar.middleware.DebugToolbarMiddleware' in settings.MIDDLEWARE, enabled)
        try:
            reverse('djdt:render_panel')
            mounted = True
        except NoReverseMatch:
            mounted = False
        self.assertEqual(mounted, enabled)


class ServerSettingsWiringTests(SimpleTestCase):
    """settings.py decides these at import time from DJANGO_ENV and config.ini,
    so each case imports it fresh in a subprocess with a stand-in config.ini
    (the real file, if any, is never read)."""

    def load(self, django_env, ini):
        """Import settings with ``DJANGO_ENV=django_env`` and ``ini`` as config.ini.

        Returns ``(values, stdout)``: a dict of the settings checked below, and
        everything settings.py printed.
        """
        code = (
            "import configparser, json\n"
            f"INI = {ini!r}\n"
            "def _read(self, filenames, encoding=None):\n"
            "    self.read_string(INI)\n"
            "    return [filenames]\n"
            "configparser.ConfigParser.read = _read\n"
            "from makeabilitylab import settings as s\n"
            "from django.conf import global_settings as g\n"
            "def get(name):  # the project's value, else Django's default\n"
            "    return getattr(s, name, getattr(g, name))\n"
            "print(json.dumps({\n"
            "  'debug': s.DEBUG,\n"
            "  'session_cookie': get('SESSION_COOKIE_NAME'),\n"
            "  'csrf_cookie': get('CSRF_COOKIE_NAME'),\n"
            "  'session_age': get('SESSION_COOKIE_AGE'),\n"
            "  'origins': s.CSRF_TRUSTED_ORIGINS,\n"
            "  'toolbar': s.DEBUG_TOOLBAR_ENABLED,\n"
            "  'toolbar_app': 'debug_toolbar' in s.INSTALLED_APPS,\n"
            "  'toolbar_mw': 'debug_toolbar.middleware.DebugToolbarMiddleware' in s.MIDDLEWARE,\n"
            "  'file_log_level': s.LOGGING['handlers']['file'].get('level'),\n"
            "}))\n"
        )
        env = {k: v for k, v in os.environ.items()
               if k not in ('DJANGO_ENV', 'DJANGO_SETTINGS_MODULE')}
        if django_env:
            env['DJANGO_ENV'] = django_env
        from django.conf import settings
        out = subprocess.run([sys.executable, '-c', code], cwd=settings.BASE_DIR,
                             env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        return json.loads(out.stdout.strip().splitlines()[-1]), out.stdout

    SERVER_INI = ("[Django]\nSECRET_KEY = test-only-not-a-real-key\n"
                  "ALLOWED_HOSTS = Site.Example.edu, other.example.edu\nDEBUG = True\n")

    def test_servers_get_host_prefixed_cookies_a_day_long_session_and_no_toolbar(self):
        for env in ('PROD', 'TEST'):
            with self.subTest(env=env):
                values, printed = self.load(env, self.SERVER_INI)
                self.assertEqual(values['session_cookie'], '__Host-sessionid')
                self.assertEqual(values['csrf_cookie'], '__Host-csrftoken')
                self.assertEqual(values['session_age'], 24 * 60 * 60)
                self.assertEqual(values['origins'],
                                 ['https://site.example.edu', 'https://other.example.edu'])
                self.assertFalse(values['debug'])
                self.assertFalse(values['toolbar'] or values['toolbar_app'] or values['toolbar_mw'])
                self.assertNotIn('CSRF_TRUSTED_ORIGINS is empty', printed)

    def test_servers_log_to_the_file_at_info_even_if_config_says_debug(self):
        """The file log is in the web-served media tree, so the servers keep it
        at INFO; DEBUG-level records stay a local-dev thing. Off-server with
        DEBUG on, the level is DEBUG, which shows the expression is live."""
        for env, level in (('PROD', 'INFO'), ('TEST', 'INFO'), (None, 'DEBUG')):
            with self.subTest(env=env):
                values, _ = self.load(env, self.SERVER_INI)
                self.assertEqual(values['file_log_level'], level)

    def test_star_only_allowed_hosts_warns_on_a_server(self):
        ini = "[Django]\nSECRET_KEY = test-only-not-a-real-key\nALLOWED_HOSTS = *\n"
        values, printed = self.load('TEST', ini)
        self.assertEqual(values['origins'], [])
        self.assertIn('WARNING: CSRF_TRUSTED_ORIGINS is empty', printed)

    def test_off_server_keeps_django_cookie_defaults(self):
        values, _ = self.load(None, "[Django]\nDEBUG = True\n")
        self.assertEqual(values['session_cookie'], 'sessionid')
        self.assertEqual(values['csrf_cookie'], 'csrftoken')
        self.assertEqual(values['session_age'], 14 * 24 * 60 * 60)
        self.assertEqual(values['origins'], [])

    def test_toolbar_needs_debug_off_server(self):
        """Fails closed: an unrecognised DJANGO_ENV with DEBUG off has no toolbar."""
        for env in (None, 'STAGING'):
            with self.subTest(env=env):
                values, _ = self.load(env, "[Django]\nDEBUG = False\n")
                self.assertFalse(values['toolbar'] or values['toolbar_app'] or values['toolbar_mw'])

    def test_toolbar_on_with_debug_off_server_when_installed(self):
        import importlib.util
        installed = importlib.util.find_spec('debug_toolbar') is not None
        values, _ = self.load(None, "[Django]\nDEBUG = True\n")
        self.assertTrue(values['debug'])
        self.assertEqual(values['toolbar'], installed)
        self.assertEqual(values['toolbar_app'], installed)
        self.assertEqual(values['toolbar_mw'], installed)
