"""
Clean the stored value of every model field that the site renders as HTML.

New and edited rows are cleaned by each model's ``save()``; this command brings
rows saved before that rule in line. It runs on every container start (see
docker-entrypoint.sh, which for now passes ``--dry-run``) and is idempotent: a
cleaned value cleans to itself, so a second run changes nothing.

Usage::

    python manage.py sanitize_rich_text_fields --dry-run   # report only
    python manage.py sanitize_rich_text_fields

A legitimate value that uses a tag outside the allowlist in
``website/utils/html_sanitize.py`` loses that tag (its text is kept), so run
``--dry-run`` against real data and widen the allowlist first if needed. For
each row that would change, the log (``debug.log`` on the servers) names the
tags and attributes that cleaning removes, never the content or an attribute
value, e.g.::

    [dry run] sanitize_rich_text_fields: Project pk=12 fields=about removed: about: tags=iframe attributes=div.style,iframe.src

Only names from a fixed list of HTML tag and attribute names are written out
(``data-*`` and ``aria-*`` attributes by family only). Anything else the
parser reads as a name -- stored prose such as ``Contact <jane@example.edu>``,
a misspelled tag, control characters -- is only counted, as ``(other: N)``.
"""

import logging
from collections import Counter
from html.parser import HTMLParser

from django.core.management.base import BaseCommand

from website.models import Award, Person, Project
from website.utils.html_sanitize import sanitize_rich_text

_logger = logging.getLogger(__name__)

# (model, field names). Keep in step with the save() methods that call
# sanitize_rich_text.
FIELDS_TO_SANITIZE = [
    (Person, ["bio"]),
    (Project, ["about", "summary"]),
    (Award, ["description"]),
]


# The only names removed_markup() may write to the log. debug.log is not
# private, and html.parser accepts almost any text as a tag or attribute name
# (an e-mail address in angle brackets, the words of an unquoted attribute
# value), so a name is logged only if it is a real HTML name on these lists;
# every other name is counted. A pattern such as ^[a-z][a-z0-9-]*$ would not
# be enough: "<secretword>" and "<p my-password-is-hunter2>" both match it.
# The lists cover HTML elements (including obsolete ones that old content
# might use) and the attributes that matter for deciding the allowlist;
# anything missing only shows up in the "other" count.
_KNOWN_TAGS = frozenset("""
    a abbr acronym address applet area article aside audio b base basefont bdi
    bdo big blink blockquote body br button canvas caption center cite code col
    colgroup data datalist dd del details dfn dialog dir div dl dt em embed
    fieldset figcaption figure font footer form frame frameset h1 h2 h3 h4 h5 h6
    head header hgroup hr html i iframe img input ins kbd label legend li link
    main map mark marquee math menu meta meter nav nobr noembed noframes
    noscript object ol optgroup option output p param picture plaintext pre
    progress q rp rt ruby s samp script search section select slot small source
    span strike strong style sub summary sup svg table tbody td template
    textarea tfoot th thead time title tr track tt u ul var video wbr xmp
""".split())

_KNOWN_ATTRIBUTES = frozenset("""
    accesskey action align allow allowfullscreen alt autocomplete autofocus
    autoplay background bgcolor border cellpadding cellspacing charset checked
    cite class color cols colspan content contenteditable controls coords
    crossorigin data datetime decoding dir disabled download draggable enctype
    face for form formaction frameborder headers height hidden href hreflang
    http-equiv id inert is ismap itemprop itemscope itemtype label lang loading
    loop marginheight marginwidth max maxlength media method min minlength
    multiple muted name nonce novalidate pattern ping placeholder playsinline
    popover poster preload readonly referrerpolicy rel required reversed role
    rows rowspan sandbox scope scrolling selected shape size sizes slot span
    spellcheck src srcdoc srcset start step style tabindex target title
    translate type usemap valign value width wrap xmlns xmlns:xlink xlink:href
    onabort onafterprint onanimationend onanimationiteration onanimationstart
    onbeforeprint onbeforeunload onbegin onblur oncanplay oncanplaythrough
    onchange onclick oncontextmenu oncopy oncut ondblclick ondrag ondragend
    ondragenter ondragleave ondragover ondragstart ondrop ondurationchange
    onend onended onerror onfocus onfocusin onfocusout onhashchange oninput
    oninvalid onkeydown onkeypress onkeyup onload onloadeddata
    onloadedmetadata onloadstart onmessage onmousedown onmouseenter
    onmouseleave onmousemove onmouseout onmouseover onmouseup onpageshow
    onpaste onpause onplay onplaying onpointerdown onpointerenter
    onpointerleave onpointermove onpointerout onpointerover onpointerup
    onpopstate onprogress onratechange onrepeat onreset onresize onscroll
    onsearch onseeked onseeking onselect onshow onstalled onstorage onsubmit
    onsuspend ontimeupdate ontoggle ontouchend ontouchmove ontouchstart
    ontransitionend onunload onvolumechange onwaiting onwheel
""".split())

# Attribute families logged by prefix only: the rest of the name is free text.
_ATTRIBUTE_FAMILIES = ("data-", "aria-")


def _loggable_attribute(name):
    """The attribute's name as it may be logged, or None to count it instead."""
    if name in _KNOWN_ATTRIBUTES:
        return name
    for family in _ATTRIBUTE_FAMILIES:
        if name.startswith(family):
            return family + "*"
    return None


class _MarkupNames(HTMLParser):
    """Counts the tag names and ``tag.attribute`` names in an HTML fragment.

    Elements whose content browsers (and nh3) treat as text are parsed as
    text here too, so fallback markup inside an ``<iframe>`` or a
    ``<textarea>`` is not reported as removed ``<p>``/``<a>`` tags.
    (``CDATA_CONTENT_ELEMENTS`` is html.parser's hook for this; it holds
    ``script`` and ``style`` by default.)
    """

    CDATA_CONTENT_ELEMENTS = ("script", "style", "iframe", "noembed", "noframes",
                              "noscript", "plaintext", "textarea", "title", "xmp")

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags = Counter()
        self.attributes = Counter()

    def handle_starttag(self, tag, attrs):
        self.tags[tag] += 1
        for name, _value in attrs:  # the value is never kept
            self.attributes[(tag, name)] += 1

    handle_startendtag = handle_starttag


def _markup_names(html):
    parser = _MarkupNames()
    parser.feed(html or "")
    parser.close()
    return parser


def _with_other(names, other):
    listed = ",".join(sorted(names))
    return f"{listed} (other: {other})" if other else listed


def removed_markup(original, cleaned):
    """Describe which tag and attribute names cleaning removed, safe to log.

    Lists only names on the fixed lists above (``data-*``/``aria-*`` by
    family); every other removed name is counted as ``(other: N)``, so no
    text, URL, attribute value or control character from either string can
    appear in the result. Tags that were unwrapped (text kept) and tags
    dropped with their content are both listed.

    Example:
        >>> removed_markup('<p class="c">x</p><iframe src="y"></iframe>', '<p>x</p>')
        'tags=iframe attributes=iframe.src,p.class'
        >>> removed_markup('Mail <jane@example.edu> or <p secretword>x</p>', '<p>x</p>')
        'tags= (other: 1) attributes= (other: 1)'
    """
    before, after = _markup_names(original), _markup_names(cleaned)

    tags, other_tags = set(), 0
    for tag in before.tags - after.tags:
        if tag in _KNOWN_TAGS:
            tags.add(tag)
        else:
            other_tags += 1

    attributes, other_attributes = set(), 0
    for tag, name in before.attributes - after.attributes:
        loggable = _loggable_attribute(name)
        if tag in _KNOWN_TAGS and loggable:
            attributes.add(f"{tag}.{loggable}")
        else:
            other_attributes += 1

    return (f"tags={_with_other(tags, other_tags)} "
            f"attributes={_with_other(attributes, other_attributes)}")


def _describe_removed(row, updates):
    """removed_markup() for each changed field; never raises (it is for the log only)."""
    try:
        return "; ".join(f"{field}: {removed_markup(row[field], updates[field])}"
                         for field in sorted(updates))
    except Exception as exc:  # describing must never block the cleaning itself
        _logger.warning("sanitize_rich_text_fields: could not describe removed markup (%s)",
                        type(exc).__name__)
        return "unavailable"


class Command(BaseCommand):
    help = "Sanitize stored HTML in Person.bio, Project.about/summary and Award.description."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Report which rows would change without writing anything.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        prefix = "[dry run] " if dry_run else ""
        total = 0
        per_model = []  # for the one-line summary written to the log

        for model, fields in FIELDS_TO_SANITIZE:
            changed = failed = 0
            try:
                rows = list(model.objects.values("pk", *fields))
            except Exception:
                # Never abort container startup over a cleanup step.
                _logger.exception("sanitize_rich_text_fields: could not read %s", model.__name__)
                per_model.append(f"{model.__name__}: unreadable")
                continue

            for row in rows:
                try:
                    updates = {}
                    for field in fields:
                        cleaned = sanitize_rich_text(row[field])
                        if cleaned != row[field]:
                            updates[field] = cleaned
                    if not updates:
                        continue
                    # Which row and the names of what was removed, never the
                    # content: debug.log is not private. Built before the
                    # write and cannot raise, so a row is counted either as
                    # changed or as failed, never both.
                    removed = _describe_removed(row, updates)
                    if not dry_run:
                        # .update() so save() side effects (bio timestamp,
                        # image handling) do not fire.
                        model.objects.filter(pk=row["pk"]).update(**updates)
                    # Counted and logged only once the write has succeeded.
                    changed += 1
                    _logger.info("%ssanitize_rich_text_fields: %s pk=%s fields=%s removed: %s",
                                 prefix, model.__name__, row["pk"], ",".join(sorted(updates)),
                                 removed)
                except Exception:
                    failed += 1
                    _logger.exception("sanitize_rich_text_fields: failed on %s pk=%s",
                                      model.__name__, row.get("pk"))

            total += changed
            per_model.append(f"{model.__name__}: {changed}"
                             + (f" ({failed} failed)" if failed else ""))
            self.stdout.write(f"{prefix}{model.__name__}: {changed} row(s) "
                              f"{'would change' if dry_run else 'changed'}"
                              + (f", {failed} failed" if failed else ""))

        self.stdout.write(f"{prefix}sanitize_rich_text_fields: {total} row(s) in total")
        # Also to the log: stdout is not kept on the servers, so without this
        # a run that changes nothing (or a step that never ran) looks the same
        # in debug.log. Counts and model names only.
        _logger.info("%ssanitize_rich_text_fields: finished; %s row(s) %s (%s)",
                     prefix, total, "would change" if dry_run else "changed",
                     ", ".join(per_model))
