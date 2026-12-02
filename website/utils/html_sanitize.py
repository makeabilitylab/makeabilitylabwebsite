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

# Upper bound on cleaning passes (see _clean_to_fixpoint). Fuzzing nh3 0.3.5
# with mis-nested input never needed more than three.
_MAX_CLEAN_PASSES = 5


def _clean_to_fixpoint(value, **nh3_options):
    """Run ``nh3.clean`` until a pass changes nothing (at most _MAX_CLEAN_PASSES).

    For some mis-nested input the browser-style parser re-nests the cleaned
    output differently on the next pass: e.g. ``<h4>Title<pre><h2>Sub`` cleans
    to ``<h4>Title<h2>Sub</h2></h4>``, which cleans to
    ``<h4>Title</h4><h2>Sub</h2>``. Looping makes ``clean(clean(x)) ==
    clean(x)``, which Person's bio timestamp and the backfill command rely on.

    Cost: a value that is already clean (every stored row, on every container
    start) takes one call. A value that changes takes at least two, because the
    only way to know a pass's output is stable is to clean it once more. Every
    pass's output contains only allowlisted markup, so stopping at the cap is
    still safe.
    """
    cleaned = value
    for _ in range(_MAX_CLEAN_PASSES):
        again = nh3.clean(cleaned, **nh3_options)
        if again == cleaned:
            break
        cleaned = again
    return cleaned


def sanitize_rich_text(value):
    """Return ``value`` with everything outside the rich-text allowlist removed.

    ``None`` and ``""`` are returned unchanged so nullable fields keep their
    value. Text content is kept; disallowed tags are removed (``<table>``,
    ``<pre>``, ``<h1>`` ... are unwrapped, keeping their text), and so are the
    *contents* of ``<script>`` and ``<style>``. Markup inside an ``<iframe>``
    or ``<textarea>`` is kept as escaped, visible text. Every attribute
    outside the allowlist goes, including ``style``, ``class``, ``id`` and
    ``target``. Every link gets ``rel="noopener noreferrer"``.

    Cleaning a cleaned string returns it unchanged: the value is cleaned to a
    fixpoint (see ``_clean_to_fixpoint``), which the backfill command and the
    Person bio timestamp rely on.

    Example:
        >>> sanitize_rich_text('<p onclick="x()">Hi <script>evil()</script><b>there</b></p>')
        '<p>Hi <b>there</b></p>'
    """
    if not value:
        return value
    return _clean_to_fixpoint(
        value,
        tags=_RICH_TEXT_TAGS,
        attributes=_RICH_TEXT_ATTRIBUTES,
        url_schemes=_URL_SCHEMES,
        link_rel="noopener noreferrer",
    )


def sanitize_inline(value):
    """Return ``value`` keeping only ``<b> <strong> <i> <em> <br>``, no attributes.

    Cleaned to a fixpoint, like ``sanitize_rich_text``.

    Example:
        >>> sanitize_inline('Sidewalk <i>AI</i><img src=x onerror=alert(1)>')
        'Sidewalk <i>AI</i>'
    """
    if not value:
        return value
    return _clean_to_fixpoint(value, tags=_INLINE_TAGS, attributes={}, url_schemes=_URL_SCHEMES)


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
