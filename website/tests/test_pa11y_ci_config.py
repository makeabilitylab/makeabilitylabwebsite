"""
Guard: the CI accessibility sweep must hide the django-debug-toolbar.

CI's ``a11y`` job (.github/workflows/test.yml) runs pa11y-ci with
``.pa11yci.ci.json`` against a ``DEBUG=True`` runserver, so the toolbar is
injected into every scanned page. Its markup is dev-only, so the config hides it
via ``hideElements``. That only works while the selector matches the element the
installed toolbar actually renders as its outermost node.

django-debug-toolbar 7.0 moved the toolbar into a shadow root hosted by a new
``#djDebugRoot`` element, so the old ``#djDebug`` selector stopped matching and
the a11y report silently grew from 260 to 491 errors (#1499). The a11y job is
report-only, so nothing failed. This test reads the host id from the installed
toolbar's own ``base.html`` template and checks that ``hideElements`` lists it,
so the next rename fails the ``test`` job instead.

``SimpleTestCase`` (no DB). Skipped if the toolbar is not installed.
"""

import importlib.util
import json
import re
from pathlib import Path
from unittest import skipUnless

from django.test import SimpleTestCase

# Repo root: website/tests/this_file.py -> parents[2].
REPO_ROOT = Path(__file__).resolve().parents[2]
PA11Y_CI_CONFIG = REPO_ROOT / ".pa11yci.ci.json"

# find_spec locates the package without importing it (importing would need settings).
_TOOLBAR_SPEC = importlib.util.find_spec("debug_toolbar")


def _toolbar_host_id():
    """Return the ``id`` of the outermost element in the toolbar's ``base.html``.

    Example: for toolbar 8.0.0 the template starts with
    ``<div id="djDebugRoot" ...>``, so this returns ``"djDebugRoot"``.
    """
    package_dir = Path(_TOOLBAR_SPEC.origin).parent
    template = package_dir / "templates" / "debug_toolbar" / "base.html"
    source = template.read_text(encoding="utf-8")
    # The first element tag (skipping {% %} tags) is the toolbar's outermost node.
    match = re.search(r"<(?!!)[a-zA-Z][^>]*?\bid=\"([^\"]+)\"", source)
    if match is None:
        raise AssertionError(f"No element with an id found in {template}")
    return match.group(1)


@skipUnless(_TOOLBAR_SPEC is not None, "django-debug-toolbar is not installed")
class Pa11yCiConfigHidesToolbarTests(SimpleTestCase):
    """``.pa11yci.ci.json`` must hide the toolbar's real outermost element."""

    def test_hide_elements_includes_installed_toolbar_host(self):
        config = json.loads(PA11Y_CI_CONFIG.read_text(encoding="utf-8"))
        hide = config["defaults"]["hideElements"]
        selectors = {s.strip() for s in hide.split(",")}
        host_selector = f"#{_toolbar_host_id()}"
        self.assertIn(
            host_selector,
            selectors,
            f"{PA11Y_CI_CONFIG.name} hideElements ({hide!r}) does not hide "
            f"{host_selector}, the outermost element the installed "
            "django-debug-toolbar renders; the CI a11y report would include "
            "the dev-only toolbar's violations.",
        )
