"""
HTML sanitizing for editor-entered text that the site renders as markup.

A few model fields are documented as "HTML is allowed" (``Person.bio``,
``Project.about`` / ``summary``, ``Award.description``, banner titles and
captions) and their templates output them without escaping. Anything stored in
those fields therefore reaches visitors' browsers as-is, so it is cleaned with
an allowlist first: formatting tags and ordinary links survive, everything that
can run script (``<script>``, event-handler attributes, ``javascript:`` URLs,
``<iframe>``, ...) is removed.

Built on ``nh3`` (already a dependency: it is the sanitizer behind the News
editor), so there is one HTML-cleaning library in the project, not two.

Usage::

    from website.utils.html_sanitize import sanitize_rich_text, is_safe_link

    person.bio = sanitize_rich_text(person.bio)        # block-level content
    title = sanitize_inline(banner.title)              # <b>/<i>/<br> only
    if is_safe_link(banner.link): ...                  # http(s) or /path
"""

import nh3

# Schemes a link or image may use. Relative URLs ("/project/x/") are always
# allowed by nh3 and are fine: they stay on this site.
_URL_SCHEMES = {"http", "https", "mailto"}

# Block-level rich text: what the bio/about/description fields legitimately use.
_RICH_TEXT_TAGS = {
    "p", "br", "a", "b", "strong", "i", "em", "u", "s",
    "ul", "ol", "li", "sub", "sup", "blockquote", "code",
    "h2", "h3", "h4", "span", "div", "img",
}
_RICH_TEXT_ATTRIBUTES = {
    "a": {"href", "title"},
    "img": {"src", "alt", "width", "height"},
}

# Inline-only: a banner title or caption is one line of text with emphasis.
_INLINE_TAGS = {"b", "strong", "i", "em", "br"}


def sanitize_rich_text(value):
    """Return ``value`` with everything outside the rich-text allowlist removed.

    ``None`` and ``""`` are returned unchanged so nullable fields keep their
    value. Text content is always kept; only disallowed tags and attributes go
    (the *contents* of ``<script>`` and ``<style>`` are dropped too). Every
    link gets ``rel="noopener noreferrer"``. Idempotent: cleaning a cleaned
    string returns it unchanged, which the backfill command relies on.

    Example:
        >>> sanitize_rich_text('<p onclick="x()">Hi <script>evil()</script><b>there</b></p>')
        '<p>Hi <b>there</b></p>'
    """
    if not value:
        return value
    return nh3.clean(
        value,
        tags=_RICH_TEXT_TAGS,
        attributes=_RICH_TEXT_ATTRIBUTES,
        url_schemes=_URL_SCHEMES,
        link_rel="noopener noreferrer",
    )


def sanitize_inline(value):
    """Return ``value`` keeping only ``<b> <strong> <i> <em> <br>``, no attributes.

    Example:
        >>> sanitize_inline('Sidewalk <i>AI</i><img src=x onerror=alert(1)>')
        'Sidewalk <i>AI</i>'
    """
    if not value:
        return value
    return nh3.clean(value, tags=_INLINE_TAGS, attributes={}, url_schemes=_URL_SCHEMES)


def is_safe_link(url):
    """True if ``url`` is safe to place in an ``href``: http(s) or a same-site path.

    Accepts ``http://...`` / ``https://...`` (any letter case) and a
    root-relative path that starts with exactly one ``/``. Rejects every other
    scheme (``javascript:``, ``data:``, ...), protocol-relative ``//host`` and
    its ``/\\host`` variant (browsers treat a backslash as a slash), and
    anything with leading whitespace or control characters, which browsers
    strip before parsing the scheme.

    Example:
        >>> is_safe_link("https://example.org/a"), is_safe_link("/project/sidewalk/")
        (True, True)
        >>> is_safe_link("javascript:alert(1)"), is_safe_link("//evil.example")
        (False, False)
    """
    if is_http_url(url):
        return True
    if not _is_clean_url_string(url):
        return False
    return url.startswith("/") and not url.startswith(("//", "/\\"))


def is_http_url(url):
    """True if ``url`` is an absolute ``http://`` or ``https://`` address.

    Used where a stored value becomes a link to another site (a publication's
    DOI or official URL), so a same-site path is not wanted either.

    Example:
        >>> is_http_url("https://doi.org/10.1145/1"), is_http_url("javascript:alert(1)")
        (True, False)
    """
    return _is_clean_url_string(url) and url.lower().startswith(("http://", "https://"))


def _is_clean_url_string(url):
    """True for a non-empty str with no surrounding whitespace or control chars."""
    if not url or not isinstance(url, str):
        return False
    return url == url.strip() and not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url)
