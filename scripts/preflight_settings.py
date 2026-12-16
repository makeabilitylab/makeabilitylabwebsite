"""Deploy preflight: can this image serve this checkout on this host?

Run by the deploy workflows in a throwaway container, before the running site
is replaced:

    docker compose run --rm --no-deps -T website python scripts/preflight_settings.py

Three checks. Exit status 0 means all passed; anything else fails the deploy job.

1. Django's settings load with this host's config.ini.
2. On the servers (DJANGO_ENV of PROD or TEST), the image can serve its own CSS
   and JS (#1528): whitenoise is installed and collectstatic ran in the build.
   The files aren't compared with the checkout, because the workflow builds the
   image from it one step earlier and stops if that build fails.
3. On the servers, the container user can read the code baked into the image
   (#1533). The servers run that copy, not a mounted checkout, and it is
   root-owned, so the container user (uid 48) reads it through the "other"
   permission bits the checkout had when the image was built. Every directory
   must be readable and enterable, every file readable, and
   ``docker-entrypoint.sh`` executable: the steps before the swap call
   ``python`` directly and never run the entrypoint, so without this a missing
   bit would show up only as a crash loop after the swap. ``media/`` and
   ``config.ini`` are mounts from the host, not code, and are skipped.

Why a script instead of ``python -c "import makeabilitylab.settings"``: this
output goes to a PUBLIC GitHub Actions log, and an uncaught traceback can carry
text from config.ini (configparser quotes the bad line or value in its
errors). So this prints the exception's type, and its message only for
ImproperlyConfigured, whose messages settings.py writes without any values.
It never prints a traceback.
"""
import json
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Running a file puts scripts/ on sys.path, not the project root.
sys.path.insert(0, BASE_DIR)


def read_manifest_hash(static_root):
    """Return the ``hash`` in ``staticfiles.json``, or None if it isn't usable."""
    try:
        with open(os.path.join(static_root, "staticfiles.json"), encoding="utf-8") as f:
            return json.load(f)["hash"] or None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def static_problem(settings):
    """Say what is wrong with the image's static files, or return None."""
    if not settings.WHITENOISE_INSTALLED:
        return "the whitenoise package is not installed in this image."
    if read_manifest_hash(settings.STATIC_ROOT) is None:
        return (f"{settings.STATIC_ROOT}/staticfiles.json is missing or unreadable, so "
                "collectstatic did not run while this image was built.")
    return None


# Mounted from the host at runtime, not part of the image's code (#1533).
CODE_CHECK_SKIP = frozenset({"media", "config.ini"})
ENTRYPOINT = "docker-entrypoint.sh"
MAX_LISTED = 3  # the log is public: a count and at most this many paths


def code_problem(code_root=BASE_DIR):
    """Say what in the image's code the current user can't use, or return None.

    Walks ``code_root``, skipping the top-level names in ``CODE_CHECK_SKIP``.
    A directory must be readable and enterable (R_OK and X_OK), a file
    readable, and ``docker-entrypoint.sh`` executable. A directory the walk
    can't open counts as a problem (``os.walk`` would skip it silently).

    Example: a checkout built with umask 077 leaves ``website/`` mode 700, root
    owned; for uid 48 this returns
    ``"1 path(s) not usable by this user (uid 48), e.g. website"``.
    """
    code_root = os.fspath(code_root)  # os.walk yields str paths; compare like with like
    if os.getuid() == 0:
        # root passes every R_OK test, so the check would prove nothing: the
        # image must run as its own user (USER apache in the Dockerfile).
        return "running as root (uid 0), so permissions can't be checked; the image must run as uid 48"
    bad = []

    def note(path):
        bad.append(os.path.relpath(path, code_root))

    for dirpath, dirnames, filenames in os.walk(
            code_root, onerror=lambda e: note(e.filename or code_root)):
        if dirpath == code_root:
            dirnames[:] = [d for d in dirnames if d not in CODE_CHECK_SKIP]
            filenames = [f for f in filenames if f not in CODE_CHECK_SKIP]
        for name in dirnames:
            path = os.path.join(dirpath, name)
            if not os.access(path, os.R_OK | os.X_OK):
                note(path)
        for name in filenames:
            path = os.path.join(dirpath, name)
            if not os.access(path, os.R_OK):
                note(path)
    if not os.access(os.path.join(code_root, ENTRYPOINT), os.X_OK):
        bad.append(ENTRYPOINT)
    if not bad:
        return None
    bad = sorted(set(bad))
    shown = ", ".join(bad[:MAX_LISTED]) + (", ..." if len(bad) > MAX_LISTED else "")
    return f"{len(bad)} path(s) not usable by this user (uid {os.getuid()}), e.g. {shown}"


def main():
    # The code check runs first, before anything is imported from /code: an
    # unreadable website/ or makeabilitylab/ would otherwise surface as a
    # vague "settings did not load". Keyed on the environment variable, the
    # same one settings.py reads.
    if os.environ.get("DJANGO_ENV") in ("PROD", "TEST"):
        try:
            problem = code_problem()
        except Exception as e:  # same rule as below: the type only
            problem = f"the check itself failed ({type(e).__name__})."
        if problem:
            print(f"PREFLIGHT FAILED: code permissions: {problem}")
            return 1

    try:
        from makeabilitylab import settings
    except Exception as e:  # deliberately broad: nothing may escape as a traceback
        from django.core.exceptions import ImproperlyConfigured

        print(f"PREFLIGHT FAILED: settings did not load ({type(e).__name__}).")
        if isinstance(e, ImproperlyConfigured):
            print(f"Reason: {e}")
        else:
            print("Details are withheld from this public log; reproduce locally "
                  "or see docs/DEPLOYMENT.md.")
        return 1

    # Off-server there may be no collected files: runserver doesn't need them.
    if settings.DJANGO_ENV not in ("PROD", "TEST"):
        print("PREFLIGHT OK: settings loaded (static files are checked on the servers only).")
        return 0

    try:
        problem = static_problem(settings)
    except Exception as e:  # same rule: the type only
        problem = f"the check itself failed ({type(e).__name__})."
    if problem:
        print(f"PREFLIGHT FAILED: static files: {problem}")
        return 1
    print("PREFLIGHT OK: settings loaded, the image has its static files, and its code is readable. "
          f"static_manifest_hash: {read_manifest_hash(settings.STATIC_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
