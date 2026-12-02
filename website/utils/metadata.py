"""
Helpers for building per-page SEO / social-sharing metadata.

These are used by views to populate the optional ``page_meta`` context dict
consumed by ``base.html`` (meta description, Open Graph, Twitter Card, and
canonical tags). Keeping the truncation/stripping logic here means each view
sets a clean string once and the template stays presentation-only.

See ``website/templates/website/base.html`` for how ``page_meta`` is rendered.
"""

import html
import json

from django.utils.html import strip_tags
from django.utils.safestring import mark_safe
from django.utils.text import Truncator

# Recommended upper bound for a meta description; Google typically renders
# ~150-160 chars in a snippet. og:description can run longer but we keep one
# value for both for simplicity and consistency.
META_DESCRIPTION_MAX_CHARS = 160


def meta_description(html_text, max_chars=META_DESCRIPTION_MAX_CHARS):
    """
    Turn (possibly HTML) body text into a clean, length-bounded meta description.

    Strips tags, decodes character entities, collapses surrounding whitespace,
    and truncates on a word boundary with an ellipsis. Returns ``None`` for
    empty/whitespace-only input so callers can fall back to a page-type default
    (``base.html`` substitutes the lab-wide description when
    ``page_meta.description`` is falsy).

    The result is plain text, not HTML: stored rich text is entity-encoded
    (``R&amp;D``) and the template escapes the description again, so entities
    are decoded here to avoid showing ``R&amp;amp;D``. Never mark it safe.

    Example:
        >>> meta_description("<p>Hello   <b>world</b> R&amp;D</p>")
        'Hello world R&D'
    """
    if not html_text:
        return None
    text = " ".join(html.unescape(strip_tags(html_text)).split())
    if not text:
        return None
    return Truncator(text).chars(max_chars)


def absolute_url(request, path):
    """Build an absolute, scheme-correct URL from a root-relative path.

    Uses ``request.scheme``, which is correct in every environment now that
    ``SECURE_PROXY_SSL_HEADER`` trusts the proxy's ``X-Forwarded-Proto`` header
    behind UW CSE's TLS-terminating Apache (#1329) — https on test/prod, http in
    local dev. This replaced the old ``site_scheme`` DJANGO_ENV workaround (#1236).
    """
    if not path:
        return None
    return f"{request.scheme}://{request.get_host()}{path}"


def render_jsonld(data):
    """
    Serialize a dict (or list of dicts) to a JSON string safe to embed inside a
    ``<script type="application/ld+json">`` tag.

    json.dumps does not escape ``<``/``>``/``&``, so a value containing the
    literal ``</script>`` (e.g. in a bio) could otherwise break out of the
    script element. We escape those three characters as ``\\uXXXX`` — still valid
    JSON, but inert in HTML — then mark the result safe so the template emits it
    verbatim. Returns ``None`` for falsy input so callers/templates can skip the
    tag entirely.
    """
    if not data:
        return None
    json_str = json.dumps(data, ensure_ascii=False)
    json_str = (json_str.replace('<', '\\u003c')
                        .replace('>', '\\u003e')
                        .replace('&', '\\u0026'))
    return mark_safe(json_str)
