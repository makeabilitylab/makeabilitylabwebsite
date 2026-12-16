"""
Django settings for makeabilitylab project.

Generated initially by 'django-admin startproject' using Django 1.9 but
then with many manual modifications since then. See:
https://docs.djangoproject.com/en/4.2/topics/settings/

A few things:
* We read in a config file on both test and production. These files are diff
  depending on the server
* Do not alter any of these settings at runtime (e.g., in a view)
  https://docs.djangoproject.com/en/4.2/topics/settings/#altering-settings-at-runtime
"""

import importlib.util # for the optional django-axes and WhiteNoise wiring
import os
import re # for _HOSTNAME_RE
import tempfile # for the log-rotation lock-file dir, see _file_log_handler
import configparser
from configparser import ConfigParser
from django.core.exceptions import ImproperlyConfigured
import datetime # for DATE_MAKEABILITYLAB_FORMED global

# Build paths inside the project like this: os.path.join(BASE_DIR, ...)
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Load a ConfigParser object from a file called config.ini at the base level
# of the django project.
config = ConfigParser()

config_file = os.path.join(BASE_DIR, 'config.ini')
# ConfigParser.read() silently skips a file that is missing, is a directory, or
# is not readable by this process, and returns the list of files it did parse.
# Keep that list: "config.ini was never read" and "config.ini lacks an option"
# need different error messages (see read_server_setting below).
#
# SECRET HYGIENE: configparser's own error messages quote the offending line or
# value ("found: '%abc...'", "Raw value: '...'"). For config.ini that text can be
# the SECRET_KEY or a database password, and a startup traceback ends up in logs
# (the deploy preflight prints to a PUBLIC GitHub Actions log). So every read of
# config.ini goes through this block or safe_config_get(), which re-raise with
# the error's type only. `from None` drops the original message from the
# traceback as well.
try:
    CONFIG_FILE_WAS_READ = bool(config.read(config_file))
except configparser.Error as e:
    raise ImproperlyConfigured(
        f"config.ini could not be parsed ({type(e).__name__}); file contents are "
        "deliberately not shown. Check for a missing [Django] header or a "
        "malformed line. See docs/DEPLOYMENT.md."
    ) from None


def safe_config_get(config, section, option):
    """``config.get(section, option)`` that can never leak the value in an error.

    A literal ``%`` in an .ini value must be written ``%%``; a bare one makes
    ConfigParser raise an interpolation error whose message includes the value.

    Raises:
        ImproperlyConfigured: naming the section, option and error type only.

    Example:
        >>> safe_config_get(config, 'Django', 'SECRET_KEY')
    """
    try:
        return config.get(section, option)
    except configparser.Error as e:
        raise ImproperlyConfigured(
            f"config.ini [{section}] {option} could not be read ({type(e).__name__}); "
            "the value is deliberately not shown. A literal % in a value must be "
            "written %%. See docs/DEPLOYMENT.md."
        ) from None


if CONFIG_FILE_WAS_READ:
    CONFIG_FILE = config_file
else:
    CONFIG_FILE = f"{config_file} (NOT READ: missing, a directory, or not readable)"

print(f"CONFIG_FILE: {CONFIG_FILE}")

# Which environment we are in. The deploy workflows set PROD or TEST, and
# docker-compose.yml defaults it to TEST. CI sets DEBUG. Local dev
# (docker-compose-local-dev.yml) leaves it unset.
DJANGO_ENV = os.environ.get('DJANGO_ENV')

# The dev-only fallback SECRET_KEY. This string is in a public repository, so
# it is NOT a secret: anyone can use it to forge session cookies for a site
# that runs on it. It exists only so a fresh local checkout starts without a
# config.ini. read_server_setting() below refuses to let a server use it.
_PUBLIC_DEV_SECRET_KEY = 'pe)-#st8rk!pomy!_1ha7=cpypp_(8%1xqmtw%!u@kw-f5&w^e'


def read_server_setting(config, option, django_env, dev_default):
    """Read ``[Django] <option>`` from config.ini, failing closed on the servers.

    Locally a missing option falls back to ``dev_default`` so a fresh checkout
    just works. On the deployed sites (``DJANGO_ENV`` of PROD or TEST) a missing
    or blank option raises instead: silently running production on a default
    that is published in this repository is worse than not starting.

    What a refusal looks like from outside: the deploy job fails at its
    "Preflight" step and this message is in that run's GitHub Actions log. The
    running container is not replaced, but its code directory is already the
    new checkout, so fix the config or revert promptly (see docs/DEPLOYMENT.md).
    If the preflight is ever bypassed, a refusal instead looks like a green
    deploy followed by 502/503, with the message only on the Docker host.

    Args:
        config: the ConfigParser loaded from config.ini.
        option: option name in the ``[Django]`` section, e.g. ``'SECRET_KEY'``.
        django_env: value of the DJANGO_ENV environment variable (may be None).
        dev_default: value to use off-server when the option is absent.

    Returns:
        The configured string, or ``dev_default`` when off-server and unset.

    Raises:
        ImproperlyConfigured: on PROD/TEST when the option is missing, blank,
            or equal to the public dev SECRET_KEY.

    Example:
        >>> read_server_setting(config, 'SECRET_KEY', 'PROD', 'dev-key')
        # -> the key from config.ini, or ImproperlyConfigured if it has none
    """
    on_server = django_env in ('PROD', 'TEST')
    if on_server and not config.sections():
        raise ImproperlyConfigured(
            f"config.ini has no sections, so it was not read at all (missing, a "
            f"directory, or not readable by this user) and DJANGO_ENV={django_env} "
            f"requires [Django] {option} from it. See docs/DEPLOYMENT.md."
        )
    value = safe_config_get(config, 'Django', option).strip() if config.has_option('Django', option) else ''
    if value and not (on_server and value == _PUBLIC_DEV_SECRET_KEY):
        return value
    if on_server:
        raise ImproperlyConfigured(
            f"config.ini must set a real [Django] {option} when DJANGO_ENV={django_env}. "
            "Refusing to start on the built-in development default. "
            "See docs/DEPLOYMENT.md."
        )
    return dev_default


def parse_allowed_hosts(value, django_env):
    """Split a comma-separated ALLOWED_HOSTS string into a clean list.

    Entries are stripped and empty ones dropped, so ``"a.edu, b.edu,"`` gives
    ``['a.edu', 'b.edu']``. On PROD/TEST an empty result raises: Django would
    otherwise start and answer every request with 400 Bad Request. A ``*``
    entry is accepted everywhere (the server's proxy may rely on it) but
    printed as a warning on the servers.

    Raises:
        ImproperlyConfigured: on PROD/TEST when no hostname is left.

    Example:
        >>> parse_allowed_hosts(' a.edu ,b.edu,, ', 'PROD')
        ['a.edu', 'b.edu']
    """
    hosts = [h.strip() for h in value.split(',') if h.strip()]
    if django_env in ('PROD', 'TEST'):
        if not hosts:
            raise ImproperlyConfigured(
                f"config.ini [Django] ALLOWED_HOSTS contains no hostnames (DJANGO_ENV={django_env}). "
                "See docs/DEPLOYMENT.md."
            )
        if '*' in hosts:
            print("WARNING: ALLOWED_HOSTS contains '*', so this site answers to any Host header.")
    return hosts


# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = read_server_setting(config, 'SECRET_KEY', DJANGO_ENV, _PUBLIC_DEV_SECRET_KEY)

def resolve_debug(config, django_env):
    """Decide ``DEBUG``; returns ``(debug, reason)``.

    DEBUG is always off on the deployed sites (``DJANGO_ENV`` of PROD or TEST),
    whatever config.ini says: with it on, any error page shows source code,
    settings and SQL to whoever triggered it, and the -test site is as public
    as production. Tracebacks from the servers are in ``debug.log``.

    Off-server the order is: config.ini ``[Django] DEBUG`` if present, then
    ``DJANGO_ENV=DEBUG`` (True), then False. The config value accepts the same
    spellings as ``ConfigParser.getboolean`` (true/false, yes/no, on/off, 1/0)
    but is read through ``safe_config_get`` and, if it is not a boolean, raises
    without quoting it.

    Raises:
        ImproperlyConfigured: off-server, when ``[Django] DEBUG`` is not a boolean.

    Example:
        >>> resolve_debug(ConfigParser(), 'TEST')[0]
        False
    """
    if django_env in ('PROD', 'TEST'):
        return False, f"DEBUG is always False on the deployed sites (DJANGO_ENV={django_env})"
    if config.has_option('Django', 'DEBUG'):
        raw = safe_config_get(config, 'Django', 'DEBUG')
        if raw.lower() not in ConfigParser.BOOLEAN_STATES:
            raise ImproperlyConfigured(
                "config.ini [Django] DEBUG is not a boolean (use True or False); "
                "the value is deliberately not shown."
            )
        return ConfigParser.BOOLEAN_STATES[raw.lower()], f"DEBUG was set by {CONFIG_FILE} file"
    if django_env == 'DEBUG':
        return True, f"DEBUG set by DJANGO_ENV variable, which is DJANGO_ENV={django_env}"
    return False, "Debug set to False as a default (appear not to be on production or using an .ini file)"


DEBUG, DEBUG_SET = resolve_debug(config, DJANGO_ENV)

print(f"DJANGO_ENV: {DJANGO_ENV}")
print(f"DEBUG_SET: {DEBUG_SET}")
print(f"DEBUG: {DEBUG}")

# ALLOWED_HOSTS is the list of hostnames Django will answer to. Off-server it
# defaults to '*' (any name) for convenience. On PROD/TEST it must come from
# config.ini: with '*', the site also answers requests that reach it by bare IP
# address or under a made-up Host header, which sidesteps anything keyed on the
# hostname and lets a forged Host leak into absolute URLs we generate.
ALLOWED_HOSTS = parse_allowed_hosts(
    read_server_setting(config, 'ALLOWED_HOSTS', DJANGO_ENV, '*'), DJANGO_ENV)
if config.has_option('Django', 'ALLOWED_HOSTS'):
    USE_X_FORWARDED_HOST = True

# Trust the X-Forwarded-Proto header from UW CSE's TLS-terminating Apache proxy so
# request.scheme / request.is_secure() report the real (https) scheme (#1329).
#
# The deployed Django container is reached over plain HTTP from Apache, so without
# this Django thinks every request is http even though visitors arrive over https.
# This is ONLY safe because the proxy is trusted: Apache sets X-Forwarded-Proto and
# the backend binds to the host's loopback only, so a client can't reach Django
# directly to spoof the header (confirmed with UW CSE IT). Gated to the deployed
# environments — in local dev there is no such proxy, so we must NOT trust the
# header (a direct client could forge it). Supersedes the in-app site_scheme
# workaround from #1236, which we keep for now and remove once verified on -test.
if DJANGO_ENV in ('PROD', 'TEST'):
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

    # Only send the session and CSRF cookies over HTTPS. Both deployed sites are
    # HTTPS-only (Apache redirects and sets HSTS), so this costs nothing there
    # and stops the admin session cookie from ever travelling in cleartext.
    # Gated like the header above: local dev is plain http://localhost:8571,
    # where a Secure cookie would never be sent back and /admin login would break.
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

    # The "__Host-" prefix makes browsers accept these cookies only from this
    # exact hostname, over HTTPS, with no Domain attribute. Without it, any
    # other site under cs.washington.edu could set a cookie for the whole
    # domain that our site would then read as its own session or CSRF token.
    # (Renaming the cookies signs everyone out once.) Needs the Secure flag
    # above, so it is gated the same way.
    SESSION_COOKIE_NAME = '__Host-sessionid'
    CSRF_COOKIE_NAME = '__Host-csrftoken'

    # Admin sessions end after a day (Django's default is two weeks).
    SESSION_COOKIE_AGE = 24 * 60 * 60

# Makeability Lab Global Variables, including Makeability Lab version
ML_WEBSITE_VERSION = "2.40.0" # Keep this updated with each release and also change the short description below
ML_WEBSITE_VERSION_DESCRIPTION = "Database changes now ship as committed migrations and run as a checked deploy step, instead of being regenerated on each server at startup."
DATE_MAKEABILITYLAB_FORMED = datetime.date(2012, 1, 1)  # Date Makeability Lab was formed
MAX_BANNERS = 7 # Maximum number of banners on a page

# Banner video conversion (#1468) runs in a daemon thread after the admin save
# commits. settings_test.py turns this on so tests run the job inline.
BANNER_VIDEO_CONVERT_INLINE = False

# With the upgrade to Django 3.2, we now need to specify the default auto field for primary keys
# See: 
#  - https://docs.djangoproject.com/en/3.2/releases/3.2/#customizing-type-of-auto-created-primary-keys
#  - https://stackoverflow.com/a/66971813
DEFAULT_AUTO_FIELD = 'django.db.models.AutoField'

# With the upgrade to Django 4.1.2, we now need to specify trusted origins
# See: https://docs.djangoproject.com/en/4.0/ref/settings/#csrf-trusted-origins
# See also: https://stackoverflow.com/a/70326426
#
# Only this site's own hostnames are trusted, taken from ALLOWED_HOSTS. (This
# used to be every site under cs.washington.edu, which let any of them submit
# forms to our admin on a signed-in editor's behalf.) Off-server the list is
# empty: a same-origin request needs no entry.
# One ALLOWED_HOSTS entry that can become a trusted origin: an optional leading
# dot (Django's "this domain and its subdomains"), dot-separated labels of
# letters, digits and inner hyphens, and an optional port. Matched against the
# lowercased entry.
_HOST_LABEL = r'[a-z0-9](?:[a-z0-9-]*[a-z0-9])?'
_HOSTNAME_RE = re.compile(rf'\.?{_HOST_LABEL}(?:\.{_HOST_LABEL})*(?::[0-9]{{1,5}})?')


def csrf_trusted_origins(allowed_hosts, django_env):
    """Return the ``https://`` origin for each real hostname in ``allowed_hosts``.

    Hostnames are lowercased (browsers send a lowercase ``Origin`` and Django
    compares it case-sensitively). Only hostname-shaped entries are used (see
    ``_HOSTNAME_RE``): ``'*'``, a bare ``'.'``, typos such as ``'..example.org'``
    and IPv6 literals are skipped, so they can neither produce a malformed
    origin nor hide the warning below. A leading-dot entry becomes the
    matching wildcard origin.

    On PROD/TEST an empty result prints a WARNING (it does not raise). Admin
    form posts then still work only while the proxy sends X-Forwarded-Proto,
    because Django's same-origin check needs the request to look like https.

    Example:
        >>> csrf_trusted_origins(['a.example.edu', '.Example.org', '*'], 'PROD')
        ['https://a.example.edu', 'https://example.org', 'https://*.example.org']
    """
    if django_env not in ('PROD', 'TEST'):
        return []
    origins = []
    for host in allowed_hosts:
        host = host.lower()
        if not _HOSTNAME_RE.fullmatch(host):
            continue
        if host.startswith('.'):
            origins += [f"https://{host[1:]}", f"https://*{host}"]
        else:
            origins.append(f"https://{host}")
    if not origins:
        print("WARNING: CSRF_TRUSTED_ORIGINS is empty because ALLOWED_HOSTS lists no real "
              "hostname, so admin form posts rely on the proxy's X-Forwarded-Proto header. "
              "List this site's hostname in config.ini [Django] ALLOWED_HOSTS.")
    return origins


CSRF_TRUSTED_ORIGINS = csrf_trusted_origins(ALLOWED_HOSTS, DJANGO_ENV)

# See: https://docs.djangoproject.com/en/2.0/topics/logging/
# https://lincolnloop.com/blog/django-logging-right-way/
# For the log format, see: https://stackoverflow.com/a/26276689/388117
#
# Log-file path (issue #1283): this used to be hardcoded to /code/media/debug.log,
# an absolute container-specific path. Django evaluates LOGGING at django.setup(),
# so on any host lacking that exact directory (e.g. GitHub Actions CI) startup died
# with FileNotFoundError before a single request/test ran. Derive the path from
# BASE_DIR instead (still under media/, the bind-mounted tree, so the file stays
# readable over SSH — see docs/DEPLOYMENT.md), allow an ML_LOG_DIR env override, and if
# the directory can't be created or written, fall back to a NullHandler so a bad
# log path never crashes startup.
#
# Degrading is silent by default, and that is dangerous here: the 'django' logger
# has only the 'file' handler, and the 'website' logger's console handler is gated
# by require_debug_true (False in prod), so an unwritable log dir means the app runs
# completely blind. We have no console access on the -test or prod servers, so the
# degraded state is surfaced two web-reachable ways instead: the 'log_to_file' field
# on /version.json (website/views/version.py) and a warning callout on the admin
# dashboard (website/templates/admin/index.html).
# Probed once, at import, so a missing package degrades the handler instead of
# killing startup (see _file_log_handler). This matters because the container
# bind-mounts the repo over /code while site-packages come from whenever the
# image was last built: a branch switch or the window between the deploy
# webhook's `git pull` and `docker compose build` can leave new settings.py
# running against an older image. dictConfig raises ValueError ("Unable to
# configure handler 'file'") on an unimportable class, and that aborts
# django.setup() — no NullHandler degrade, no /version.json, no admin callout.
try:
    import concurrent_log_handler  # noqa: F401  (imported only to probe availability)
    _HAS_CONCURRENT_LOG_HANDLER = True
except ImportError:
    _HAS_CONCURRENT_LOG_HANDLER = False


def _ensure_log_dir_writable(log_dir):
    """Create ``log_dir`` if needed and return True if it looks writable.

    Named for the side effect: this *creates* the directory (``os.makedirs``)
    rather than merely inspecting it. Used to decide whether the file log handler
    is active or degrades to a NullHandler, so a bad log path never crashes
    ``django.setup()`` (issue #1283).

    Two known limits, both accepted as strictly better than the previous
    unconditional crash:

    1. This checks the *directory*, not the eventual log file. A dir that is
       writable but already holds a root-owned, read-only ``debug.log`` would
       still let the file handler raise on open. That doesn't match the real
       deploy model, where media/ is owned by the app's own user.
    2. ``os.access(dir, os.W_OK)`` returns True for root regardless of the
       directory mode, so a mode-555 dir wouldn't be caught when running as root.
       The deployed container runs as ``apache`` (UID 48, see Dockerfile), so the
       guard is meaningful where it matters; only the root devcontainer bypasses
       it. The common failures — missing dir, uncreatable dir, read-only
       filesystem — are caught either way.
    """
    try:
        os.makedirs(log_dir, exist_ok=True)
        return os.access(log_dir, os.W_OK)
    except OSError:
        return False


def _lock_file_directory():
    """Return a writable directory for the rotation lock file, or None.

    ``ConcurrentRotatingFileHandler`` coordinates processes through a lock file.
    Two things about *where* that file goes matter here:

    1. By default it lands next to the log — i.e. inside the web-served media
       root (LOG_FILE lives there so the file is reachable over SSH;
       see the LOG_DIR note below). Lock files must not be in the public tree.
       ``test_lock_file_stays_out_of_media_root`` pins this.
    2. The lock name is derived from the log's basename alone, so every process
       sharing one temp dir shares ``/tmp/.__debug.lock`` — and that file is
       opened ``"r+"``. If a root process creates it first (the devcontainer
       connects as root; see CLAUDE.md), the ``apache`` workers get a
       PermissionError on every write and, thanks to /tmp's sticky bit, can't
       even unlink it to recover — file logging would die silently. So the
       directory is namespaced by uid: processes only ever share a lock with
       same-uid processes, which is exactly the case that needs the locking
       (all Gunicorn workers run as ``apache`` in one container).

    Returns None if the directory can't be created or written — including the
    pathological case where ``gettempdir()`` itself finds nowhere usable and
    raises. The caller then falls back to the stdlib handler, because the
    concurrent handler surfaces lock failures through ``handleError`` (stderr,
    which nothing reads on the servers) while ``/version.json`` would still
    report healthy — the exact blind spot #1283 exists to close.
    """
    try:
        lock_dir = os.path.join(tempfile.gettempdir(),
                                f'makelab-log-locks-{os.getuid()}')
    except (OSError, AttributeError):
        # No usable temp dir, or no getuid() (non-POSIX host).
        return None
    return lock_dir if _ensure_log_dir_writable(lock_dir) else None


def _file_log_handler(log_file, level, enabled):
    """Return the ``LOGGING['handlers']['file']`` config dict.

    Three outcomes, in descending order of goodness:

    * ``ConcurrentRotatingFileHandler`` (issue #1439) — the intended one. On
      -test and prod, Gunicorn runs 3 worker processes (docker-entrypoint.sh)
      that each open the *same* log file, and the stdlib ``RotatingFileHandler``
      is not multiprocess-safe: when rotated copies were still kept, workers
      raced on rollover, renaming each other's freshly created files and
      silently dropping records. The concurrent handler takes a cross-process
      lock around every write and rollover, so the in-place truncation at
      ``maxBytes`` (below) happens once, under the lock.
    * The stdlib ``RotatingFileHandler`` — if the package isn't importable or
      no lock directory is usable. Its ``maxBytes`` is set to 0, so it never
      rolls over and the file grows without bound (see below), but logging
      keeps working, which beats aborting ``django.setup()``.
    * ``NullHandler`` — ``enabled`` is False, meaning the log dir isn't
      writable. Keeps every logger's ``'file'`` handler reference valid while
      never touching disk (issue #1283).

    Only the first is multiprocess-safe, so which one we got is reported as
    ``log_rotation`` on ``/version.json`` (there is no console on the servers).

    **One file, no rotated copies** (``backupCount=0``). The log lives in the
    web-served media tree (see ``LOG_DIR``), so it is kept to one file under
    one fixed name: at ``maxBytes`` the concurrent handler truncates
    ``debug.log`` in place and starts again. The cost is that each rollover
    discards the whole history at once. Retained history used to stay between
    30 and 35 MiB (the live 5 MiB file plus six full copies); it now cycles
    between 0 and 30 MiB. Numbered copies left by the old configuration are
    deleted at container start by the ``tidy_rotated_logs`` command.

    The stdlib fallback gets ``maxBytes=0``: with no backups it could never
    roll over anyway, and past ``maxBytes`` it would close and reopen the file
    on every record. So it simply appends and grows without bound; that
    fallback is already a degraded state, reported on ``/version.json``.

    Split out of the ``LOGGING`` literal so the branches are directly testable;
    ``LOGGING`` is evaluated once at import, so a test can't re-derive it.
    See ``website/tests/test_logging_config.py``.
    """
    if not enabled:
        return {'class': 'logging.NullHandler'}
    handler = {
        'level': level,
        'class': 'logging.handlers.RotatingFileHandler',
        'filename': log_file,
        'maxBytes': 0,             # stdlib fallback: never roll over (see docstring)
        'backupCount': 0,          # no debug.log.<n> copies (see docstring)
        'formatter': 'verbose',  # can switch between verbose and simple
    }
    lock_dir = _lock_file_directory() if _HAS_CONCURRENT_LOG_HANDLER else None
    if lock_dir is not None:
        handler['class'] = 'concurrent_log_handler.ConcurrentRotatingFileHandler'
        handler['lock_file_directory'] = lock_dir
        handler['maxBytes'] = 1024*1024*30  # 30 MiB, then truncated in place
    return handler


# NOTE: this default must stay in sync with MEDIA_ROOT (defined further down as
# os.path.join(BASE_DIR, 'media')) — media/ is the tree bind-mounted out to the
# shared CSE filesystem, so keeping the log inside it is what makes debug.log
# readable over SSH at all. There is no shell on these hosts, so a log written
# anywhere else is a log nobody can read. MEDIA_ROOT isn't defined yet here
# (LOGGING has to be built before it), hence the duplicated expression;
# test_default_log_file_is_under_media_root pins the two together.
LOG_DIR = os.environ.get('ML_LOG_DIR', os.path.join(BASE_DIR, 'media'))
LOG_FILE = os.path.join(LOG_DIR, 'debug.log')

# Uppercase on purpose: Django only exposes uppercase module attributes through
# django.conf.settings, and both the /version.json view and the admin dashboard
# read this to surface a degraded-logging warning.
LOG_TO_FILE = _ensure_log_dir_writable(LOG_DIR)

if not LOG_TO_FILE:
    # Secondary signal only. There is no console access on the -test or prod
    # servers, so this print is really for local dev and the emailed buildlog;
    # the channels that actually work remotely are /version.json (log_to_file
    # field) and the warning callout on the admin dashboard.
    print(f"WARNING: log dir {LOG_DIR!r} is not writable — file logging disabled "
          f"(NullHandler). Check /version.json 'log_to_file'.")

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'filters': {
        'require_debug_false': {
            '()': 'django.utils.log.RequireDebugFalse',
        },
        'require_debug_true': {
            '()': 'django.utils.log.RequireDebugTrue',
        },
    },
    'formatters': {
        'verbose': {
            'format': '%(levelname)s %(asctime)s %(module)s %(funcName)s %(process)d %(thread)d %(message)s'
        },
        'simple': {
            'format': '%(levelname)s %(message)s'
        },
    },
    'handlers': {
        # The file handler writes LOG_FILE (media/debug.log by default), which lands
        # in the bind-mounted web root — that's what makes it readable over SSH at
        # /cse/web/research/makelab/www[-test]/debug.log, the only way to read it now
        # that the /logs/ URL is gone. media/ IS a web-served tree, so stay
        # conservative about what lands here: log at INFO when DEBUG is off, but keep
        # DEBUG-level file logging in local dev where DEBUG is on and nothing is
        # public. If the log dir isn't writable (LOG_TO_FILE is False), degrade to a
        # NullHandler so startup never dies (issue #1283).
        'file': _file_log_handler(LOG_FILE, 'DEBUG' if DEBUG else 'INFO', LOG_TO_FILE),
        'console': {
            'level': 'DEBUG',
            'filters': ['require_debug_true'],
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
    },
    'loggers': {
        'django': {
            'handlers': ['file'],
            'level': 'DEBUG',
            'propagate': True,
        },
        'website': {
            'handlers': ['file', 'console'],
            'level': 'DEBUG',
            'propagate': False,
        },
        'django.utils.autoreload': {
            'level': 'INFO',  # Change to 'INFO' or 'WARNING'
        },
        # Django logs every SQL query here at DEBUG, but only when DEBUG is on.
        # That is local dev only now (resolve_debug forces DEBUG off on both
        # servers); -test used to run with DEBUG on, and query logging was the
        # bulk of the log volume behind #1439's rapid rollovers — and every
        # record takes a cross-process lock, so the noisiest logger is also the
        # one paying the most for it. It also puts raw SQL in a file inside
        # the web-served media tree (see the LOG_DIR note). Pinned to INFO,
        # which silences query logging; set it back to DEBUG locally if you
        # need to see them.
        'django.db.backends': {
            'level': 'INFO',
        },
        # This logger captures information about incoming HTTP requests, including details 
        # about the request method, URL, and any exceptions that occur during request 
        # processing. It’s useful for getting a high-level overview of the requests 
        # your application is handling and for debugging issues related to request handling.
        'django.request': { 
            'handlers': ['console', 'file'],
            'level': 'DEBUG',
            'propagate': False,
        },

        # This logger specifically captures information about URL resolution. It logs 
        # details about how Django is matching incoming URLs to your URL patterns. This is 
        # particularly useful for debugging issues where URLs are not resolving as expected, 
        # such as NoReverseMatch errors.
        'django.urls': { # Adds logging for URL routing
            'handlers': ['console', 'file'],
            'level': 'DEBUG',
            'propagate': False,
        },
    },
}

# Which rotation handler we actually ended up with — derived from the built
# config rather than tracked separately so the two can't drift. Uppercase on
# purpose: like LOG_TO_FILE, it's read through django.conf.settings, here by
# /version.json ('log_rotation'). Only 'ConcurrentRotatingFileHandler' is
# multiprocess-safe; 'RotatingFileHandler' means we degraded: the log no longer
# rolls over and grows without bound (see _file_log_handler), which is
# otherwise invisible on the servers.
LOG_ROTATION = LOGGING['handlers']['file']['class'].rsplit('.', 1)[-1]

if LOG_TO_FILE and LOG_ROTATION != 'ConcurrentRotatingFileHandler':
    # Secondary signal only, same as the LOG_TO_FILE warning above: the channel
    # that works remotely is /version.json ('log_rotation').
    print(f"WARNING: falling back to {LOG_ROTATION} — the log will NOT roll over "
          f"and grows without bound (concurrent-log-handler importable: "
          f"{_HAS_CONCURRENT_LOG_HANDLER}). Check /version.json 'log_rotation'.")

# ---------------------------------------------------------------------------
# Database backup health (#1443)
# ---------------------------------------------------------------------------
# The db-backup sidecar writes a small JSON status file to a volume shared
# read-only with this container. Django reads it purely to *report* backup
# health; it never writes here and never touches the dumps themselves.
#
# The reporting is the whole point: the dumps live in a Docker named volume on
# a host nobody has a shell on, and PGDATA is mode 700/uid 999 while this
# container runs as uid 48 — so without this file there is no way to observe
# whether backups are running at all. Same reasoning as LOG_TO_FILE above.
BACKUP_STATUS_FILE = os.environ.get('ML_BACKUP_STATUS_FILE', '/var/backup-status/status.json')

# How old the newest dump may get before the admin dashboard complains. 36h,
# not 24h: backups run daily, so one missed pass or a little clock skew should
# not raise an alarm — but a second consecutive miss should.
BACKUP_STALE_AFTER_HOURS = int(os.environ.get('ML_BACKUP_STALE_AFTER_HOURS', '36'))

# Project inactivity rule (#1473). When on, a visible project with no end date
# that isn't marked "Keep active" is shown as Past once nothing new (publication,
# talk, poster, video, tagged news item, or its start date) is dated within the
# last 365 days. OFF by default, so deploying the rule changes nothing: Past
# means only "end date has passed". While it is off, Admin > Data Health >
# "Projects past by inactivity" lists the projects that WOULD go Past; review
# that list, tick "Keep active" where needed, then turn it on by setting the
# GitHub variable PROJECT_INACTIVITY_PAST_ENABLED to 'true' (per deploy
# environment, test or prod) and redeploying. The deploy workflows pass it in as
# ML_PROJECT_INACTIVITY_PAST_ENABLED. Read through
# website.models.project.inactivity_past_enabled().
PROJECT_INACTIVITY_PAST_ENABLED = (
    os.environ.get('ML_PROJECT_INACTIVITY_PAST_ENABLED', '').strip().lower() in ('true', '1', 'yes', 'on'))

# Application definition
INSTALLED_APPS = [
    'website.apps.WebsiteConfig',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    'django.contrib.humanize', # for humanizing numbers in templates: https://docs.djangoproject.com/en/4.2/ref/contrib/humanize/

    # Generates a dynamic /sitemap.xml from our querysets for SEO (issue #1252).
    # NOTE: we deliberately do NOT install django.contrib.sites — without it,
    # the sitemap framework falls back to RequestSite, deriving the domain from
    # the incoming request host. That makes the sitemap emit the correct domain
    # across all three environments (local / test / prod) with no per-env config
    # and no extra DB migration. See website/sitemaps.py.
    'django.contrib.sitemaps',

    # Image handling = two cooperating pieces: easy-thumbnails resizes/scales,
    # while image_cropping lets editors pick the crop box. easy-thumbnails then
    # renders that box at any size on demand (see crop_corners in
    # THUMBNAIL_PROCESSORS below).
    # NOTE: 'image_cropping' is an IN-REPO fork (top-level image_cropping/), not
    # the PyPI django-image-cropping package. It ships a modern Cropper.js admin
    # widget (instant client-side preview/crop). See image_cropping/README.md
    # and issues #1299 / #1269. Treated as project source, like sortedm2m below.
    'image_cropping',
    'easy_thumbnails', # for dynamically creating thumbnails: https://github.com/SmileyChris/easy-thumbnails
    'sortedm2m', # Used for SortedManyToManyFields in admin interface: https://pypi.org/project/django-sortedm2m-filter-horizontal-widget/
    'django_prose_editor', # ProseMirror rich-text editor for the News admin (replaced django-ckeditor; issue #1269)

    # This sortedm2m_filter_horizontal_widget widget was originally from:
    # https://github.com/svleeuwen/sortedm2m-filter-horizontal-widget
    # However, it was incompatible with Django 5.2.9, so we forked it and made some changes.
    # The new version is local to our project under the sortedm2m_filter_horizontal_widget directory.
    'sortedm2m_filter_horizontal_widget', 
    'rest_framework',

    # django-debug-toolbar is appended below, off-server only.

    # django-axes ("axes") is appended below, only when the package is importable.
]

# -----------------------------------------------------------------------------
# Admin login throttling (django-axes)
# -----------------------------------------------------------------------------
# Nothing used to limit password guessing against /admin/login/. Axes counts
# failed logins in the database (shared by all Gunicorn workers) and refuses
# further attempts for a locked username with HTTP 429.
#
# Policy: 10 wrong passwords for one username locks THAT USERNAME for 30 minutes.
#
# - Keyed on username only, not IP address. Behind UW CSE's Apache proxy Django
#   may see every visitor as the proxy's address, and we cannot inspect which
#   header carries the real one. An IP key could therefore lock out everybody at
#   once, or nobody. Revisit if CSE IT confirms the forwarding header.
# - The trade-off: someone who knows an admin username can lock that account by
#   guessing, and can re-lock it each time the 30 minutes end. Guesses made
#   DURING a lockout do not extend it
#   (AXES_RESET_COOL_OFF_ON_FAILURE_DURING_LOCKOUT=False). Recovery is in
#   docs/ADMIN_USERS_AND_GROUPS.md ("Locked out ...").
# - To unlock someone sooner: Admin > Administration > Access attempts, delete
#   their rows (superusers only). There is no shell on the servers, so the
#   `axes_reset_username` management command is for local dev only.
# - Tests turn this off (settings_test.py) except the ones that exercise it.
#
# Two ways it can be off, both reported to superusers on the admin dashboard
# through LOGIN_THROTTLE:
#
# - The package is not importable. On the servers the checkout is updated before
#   the image is rebuilt, so for a few minutes of every deploy that adds a
#   package, the old image runs the new settings. A Gunicorn worker restarted in
#   that window must still boot, so axes is wired in only when it is installed
#   (same pattern as concurrent-log-handler in the LOGGING block).
# - ML_DISABLE_LOGIN_THROTTLE=true in the environment. This is the way back in
#   when every superuser is locked out: the deploy workflows pass it from the
#   repository variable DISABLE_LOGIN_THROTTLE, so no commit is needed.
AXES_INSTALLED = importlib.util.find_spec("axes") is not None
AXES_ENABLED = os.environ.get('ML_DISABLE_LOGIN_THROTTLE', '').strip().lower() not in ('true', '1', 'yes', 'on')
if not AXES_INSTALLED:
    LOGIN_THROTTLE = "off: django-axes is not installed in this image"
elif not AXES_ENABLED:
    LOGIN_THROTTLE = "off: ML_DISABLE_LOGIN_THROTTLE is set"
else:
    LOGIN_THROTTLE = "on"

if AXES_INSTALLED:
    INSTALLED_APPS.append("axes")
    AUTHENTICATION_BACKENDS = [
        # Must be first: it rejects the login when the username is locked out.
        'axes.backends.AxesStandaloneBackend',
        'django.contrib.auth.backends.ModelBackend',
    ]
AXES_FAILURE_LIMIT = 10
AXES_COOLOFF_TIME = datetime.timedelta(minutes=30)
AXES_LOCKOUT_PARAMETERS = ["username"]
AXES_RESET_ON_SUCCESS = True  # a correct password clears the failure count
AXES_RESET_COOL_OFF_ON_FAILURE_DURING_LOCKOUT = False
AXES_ENABLE_RETRY_AFTER_HEADER = True
# What axes records as the username: see website/utils/login_throttle.py. Names
# that are not real accounts are stored as a keyed hash, so a password typed
# into the username box by mistake is never written to the database.
AXES_USERNAME_CALLABLE = 'website.utils.login_throttle.get_throttle_username'
# Keep a record of failed logins (Admin > Administration > Access failures).
# Without it a failed attempt leaves no trace once its lockout row expires.
# Attempts refused during a lockout are not recorded, so it undercounts those.
# Axes caps this at 1000 rows per username.
AXES_ENABLE_ACCESS_FAILURE_LOG = True
# The page a locked-out person sees (HTTP 429).
AXES_LOCKOUT_TEMPLATE = 'admin/login_locked_out.html'
# axes.W006 warns whenever 'ip_address' is not among the lockout keys. Leaving
# it out is the deliberate choice explained above, so silence that one check.
SILENCED_SYSTEM_CHECKS = ['axes.W006']

# django-debug-toolbar (https://django-debug-toolbar.readthedocs.io/) is a local
# development tool: it is loaded only when DEBUG is on, off-server, and only if
# it is installed, so any other combination (including a misspelled DJANGO_ENV)
# leaves it out. It is never part of the deployed sites, where its panels would
# expose SQL, settings and request data. makeabilitylab/urls.py mounts
# /__debug__/ on the same condition.
DEBUG_TOOLBAR_ENABLED = (
    DEBUG
    and DJANGO_ENV not in ('PROD', 'TEST')
    and importlib.util.find_spec('debug_toolbar') is not None
)
if DEBUG_TOOLBAR_ENABLED:
    INSTALLED_APPS.append('debug_toolbar')

# The Debug Toolbar is shown only if your IP address is listed in INTERNAL_IPS.
INTERNAL_IPS = [
    "127.0.0.1",
]

if DEBUG:
    # This code is from: https://django-debug-toolbar.readthedocs.io/en/stable/installation.html#configure-internal-ips
    import socket  # only if you haven't already imported this
    hostname, _, ips = socket.gethostbyname_ex(socket.gethostname())
    INTERNAL_IPS = [ip[: ip.rfind(".")] + ".1" for ip in ips] + ["127.0.0.1", "10.0.2.2"]

MIDDLEWARE = [
    # 'website.middleware.RenderTimingMiddleware', # couldn't get this work, see file for details

    # (The Debug Toolbar middleware is inserted at the front of this list
    # below, when DEBUG_TOOLBAR_ENABLED.)

    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',

    # Adds permissive CORS headers to /api/ responses only (#1268). Read-only,
    # already-public data -- see website/api/middleware.py.
    'website.api.middleware.ApiCorsMiddleware',
]

if DEBUG_TOOLBAR_ENABLED:
    # As early as possible, per the toolbar's installation notes.
    MIDDLEWARE.insert(0, 'debug_toolbar.middleware.DebugToolbarMiddleware')
if AXES_INSTALLED:
    # django-axes: turns a locked-out login into the 429 response. Kept last so
    # it sees the final result of authentication.
    MIDDLEWARE.append('axes.middleware.AxesMiddleware')

# Django REST Framework config for the public read-only API (#1268).
# Public data, so no auth and no throttle (per the #1268 scoping decision); the
# browsable HTML API is enabled only in DEBUG (JSON-only in prod).
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [],
    'DEFAULT_PERMISSION_CLASSES': ['rest_framework.permissions.AllowAny'],
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 25,
    'DEFAULT_RENDERER_CLASSES': (
        ['rest_framework.renderers.JSONRenderer',
         'rest_framework.renderers.BrowsableAPIRenderer']
        if DEBUG else
        ['rest_framework.renderers.JSONRenderer']
    ),
}

# A string representing the full Python import path to your root URLconf.
# See: https://docs.djangoproject.com/en/4.2/ref/settings/#root-urlconf
ROOT_URLCONF = 'makeabilitylab.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.template.context_processors.media',
                'django.template.context_processors.static',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'website.context_processors.recent_news',
                'website.context_processors.admin_version_info',
                'website.context_processors.google_analytics',
            ],
        },
    },
]

# Database
# https://docs.djangoproject.com/en/1.9/ref/settings/#databases
if config.has_section('Postgres'):
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql_psycopg2',
            'NAME': safe_config_get(config, 'Postgres', 'DATABASE'),
            'USER': safe_config_get(config, 'Postgres', 'USER'),
            'PASSWORD': safe_config_get(config, 'Postgres', 'PASSWORD'),
            'HOST': safe_config_get(config, 'Postgres', 'HOSTNAME'),
            'PORT': '',
        }
    }
else:
     DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': 'makeability',
        'USER': 'admin',
        'PASSWORD': 'password',
        'HOST': 'db', # set in docker-compose.yml
        'PORT': 5432 # default postgres port
    }
}


# Password validation
# https://docs.djangoproject.com/en/1.9/ref/settings/#auth-password-validators
AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME':'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization
# https://docs.djangoproject.com/en/1.9/topics/i18n/
LANGUAGE_CODE = 'en-us'

# Change timezone for server: https://stackoverflow.com/questions/29311354/how-to-set-the-timezone-in-django
TIME_ZONE = 'America/Los_Angeles'
USE_I18N = True
USE_L10N = True
USE_TZ = True

# JEF: I added these for uploading files.
# See:
#   http://stackoverflow.com/questions/22570723/handling-uploading-image-django-admin-python
#   https://github.com/axelpale/minimal-django-file-upload-example
# The MEDIA_URL is required by Django see and is a URL that handles the media served 
# from MEDIA_ROOT, used for managing stored files. 
# See: https://docs.djangoproject.com/en/4.2/ref/settings/#media-url
#
# NOTE: LOG_DIR (defined up with LOGGING, which has to be built before this) hard-codes
# the same expression, because this is the tree bind-mounted to the shared CSE
# filesystem — the log has to live inside it to be readable over SSH, which is the only
# access we have. If you move MEDIA_ROOT, move LOG_DIR with it —
# test_default_log_file_is_under_media_root fails loudly if the two ever diverge.
MEDIA_ROOT = os.path.join(BASE_DIR, 'media')
MEDIA_URL = '/media/'


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/1.9/howto/static-files/
#
# The app serves its own static files (#1528). `collectstatic` runs while the
# Docker image is built, into STATIC_ROOT, and WhiteNoise serves that folder at
# STATIC_URL under content-hashed names. So each deploy carries the CSS and JS
# that match its code, and browsers fetch a file again only when it changes.
#
# - STATIC_ROOT is outside /code because the checkout is bind-mounted over /code,
#   which would hide anything the image has there.
# - STATIC_URL is not '/static/' because Apache answers that path on the servers
#   itself, from an old folder that deploys don't update.
# - With DEBUG on, `runserver` serves the files straight from the app folders, so
#   edits show up at once and the collected copies are not used.
#
# If the whitenoise package is missing, everything falls back to the old /static/
# behaviour. That happens when an old image runs a newer checkout, which is
# possible for a few minutes of a deploy (see AXES_INSTALLED above): pages then
# keep Apache's old styling instead of losing it. STATIC_SERVING says which mode
# is live and is reported by /version.json.
#
# This must depend on nothing but the package. The image build runs without
# DJANGO_ENV or config.ini and before anything is collected, and it has to pick
# the same storage as the server that later runs the image.
WHITENOISE_INSTALLED = importlib.util.find_spec("whitenoise") is not None
STATIC_ROOT = '/staticfiles'
STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
}
if WHITENOISE_INSTALLED:
    STATIC_SERVING = "app"
    STATIC_URL = '/assets/'
    STORAGES['staticfiles'] = {
        'BACKEND': 'makeabilitylab.static_storage.ForgivingManifestStaticFilesStorage'}
    # WhiteNoise's documented position: right after SecurityMiddleware, so static
    # files get its headers but skip sessions and everything else.
    MIDDLEWARE.insert(
        MIDDLEWARE.index('django.middleware.security.SecurityMiddleware') + 1,
        'whitenoise.middleware.WhiteNoiseMiddleware')
else:
    STATIC_SERVING = "legacy: whitenoise is not installed in this image"
    STATIC_URL = '/static/'
    STORAGES['staticfiles'] = {
        'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}

# Rich text editing for the News admin is handled by django-prose-editor
# (issue #1269). Configuration is per-field on website/models/news.py
# (ProseEditorField extensions + sanitize), so no project-level settings are
# needed here. Image uploads go through our own staff-only picker view
# (website/views/news.py: news_image_upload), which still saves into
# media/uploads/ via website.utils.fileutils.get_ckeditor_image_filename.

# Thumbnail processing
# LS: from https://github.com/jonasundderwolf/django-image-cropping
from easy_thumbnails.conf import Settings as thumbnail_settings
THUMBNAIL_PROCESSORS = (
    'image_cropping.thumbnail_processors.crop_corners',
) + thumbnail_settings.THUMBNAIL_PROCESSORS

# https://easy-thumbnails.readthedocs.io/en/latest/ref/settings/#easy_thumbnails.conf.Settings.THUMBNAIL_DEFAULT_OPTIONS
THUMBNAIL_DEFAULT_OPTIONS = {
    # The default quality level for JPG images on a scale from 1 (worst) to 95 (best). 
    # Technically, values up to 100 are allowed, but this is not recommended.
    'quality': 90, # default is 85
    
    # 'bw': True, Would set all images to b&w
}