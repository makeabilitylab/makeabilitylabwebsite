"""Deploy preflight: can this image serve this checkout on this host?

Run by the deploy workflows in a throwaway container, before the running site
is replaced:

    docker compose run --rm --no-deps -T website python scripts/preflight_settings.py

Two checks. Exit status 0 means both passed; anything else fails the deploy job.

1. Django's settings load with this host's config.ini.
2. On the servers (DJANGO_ENV of PROD or TEST), every static file in the checkout
   has a byte-identical copy in the image (#1528). A stale image would otherwise
   go live with old CSS and JS and nothing would say so. The reverse is not
   checked: a file deleted from the checkout but left in the image is harmless.

Why a script instead of ``python -c "import makeabilitylab.settings"``: this
output goes to a PUBLIC GitHub Actions log, and an uncaught traceback can carry
text from config.ini (configparser quotes the bad line or value in its
errors). So this prints the exception's type, and its message only for
ImproperlyConfigured, whose messages settings.py writes without any values.
It never prints a traceback. The static-file check prints only paths that are in
this public repository.
"""
import filecmp
import json
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Running a file puts scripts/ on sys.path, not the project root.
sys.path.insert(0, BASE_DIR)

# Every static folder in this repo. test_preflight_settings.py fails if an app
# with a static folder is missing here.
STATIC_SOURCE_DIRS = [
    os.path.join(BASE_DIR, app, "static")
    for app in ("website", "image_cropping", "sortedm2m_filter_horizontal_widget")
]
MAX_LISTED = 10


def read_manifest_hash(static_root):
    """Return the ``hash`` in ``staticfiles.json``, or None if it isn't usable."""
    try:
        with open(os.path.join(static_root, "staticfiles.json"), encoding="utf-8") as f:
            return json.load(f)["hash"] or None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def mismatched_static_files(source_dirs, static_root):
    """List files whose collected copy is missing, unreadable or different.

    ``collectstatic`` keeps an unhashed copy of every file, so each source file
    is compared with the same relative path under ``static_root``. Files that
    ``collectstatic`` skips (dotfiles and the like) are skipped here too.

    Example:
        >>> mismatched_static_files(['/code/website/static'], '/staticfiles')
        ['website/css/project.css']
    """
    from django.contrib.staticfiles.apps import StaticFilesConfig
    from django.contrib.staticfiles.utils import matches_patterns

    ignored = StaticFilesConfig.ignore_patterns
    mismatched = []
    for source_dir in source_dirs:
        for folder, subfolders, files in os.walk(source_dir):
            subfolders[:] = [d for d in subfolders if not matches_patterns(d, ignored)]
            for name in files:
                if matches_patterns(name, ignored):
                    continue
                source = os.path.join(folder, name)
                relative = os.path.relpath(source, source_dir)
                try:
                    same = filecmp.cmp(source, os.path.join(static_root, relative), shallow=False)
                except OSError:
                    same = False
                if not same:
                    mismatched.append(relative)
    return sorted(mismatched)


def static_problem(settings):
    """Say what is wrong with the image's static files, or return None."""
    if not settings.WHITENOISE_INSTALLED:
        return "the whitenoise package is not installed in this image."
    if read_manifest_hash(settings.STATIC_ROOT) is None:
        return (f"{settings.STATIC_ROOT}/staticfiles.json is missing or unreadable, so "
                "collectstatic did not run while this image was built.")
    mismatched = mismatched_static_files(STATIC_SOURCE_DIRS, settings.STATIC_ROOT)
    if mismatched:
        listed = "".join(f"\n  {name}" for name in mismatched[:MAX_LISTED])
        return (f"{len(mismatched)} static file(s) in this image differ from the checkout, "
                f"so the image is stale or incomplete (up to {MAX_LISTED} listed):{listed}")
    return None


def main():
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
    print("PREFLIGHT OK: settings loaded and the image has this checkout's static files. "
          f"static_manifest_hash: {read_manifest_hash(settings.STATIC_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
