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


# Names in a crafted tag could be long; a log line only needs to identify them.
_MAX_NAME_LENGTH = 40


class _MarkupNames(HTMLParser):
    """Counts the tag names and ``tag.attribute`` names in an HTML fragment."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags = Counter()
        self.attributes = Counter()

    def handle_starttag(self, tag, attrs):
        tag = tag[:_MAX_NAME_LENGTH]
        self.tags[tag] += 1
        for name, _value in attrs:  # the value is never kept
            self.attributes[f"{tag}.{name[:_MAX_NAME_LENGTH]}"] += 1

    handle_startendtag = handle_starttag


def _markup_names(html):
    parser = _MarkupNames()
    parser.feed(html or "")
    parser.close()
    return parser


def removed_markup(original, cleaned):
    """Describe which tag and attribute names cleaning removed, by name only.

    Safe to log: no text, URL or attribute value from either string appears in
    the result, only the names of elements and attributes (as the parser
    lowercases them). Tags that were unwrapped (text kept) and tags dropped
    with their content are both listed.

    Example:
        >>> removed_markup('<p class="c">x</p><iframe src="y"></iframe>', '<p>x</p>')
        'tags=iframe attributes=iframe.src,p.class'
    """
    before, after = _markup_names(original), _markup_names(cleaned)
    tags = sorted(before.tags - after.tags)
    attributes = sorted(before.attributes - after.attributes)
    return f"tags={','.join(tags)} attributes={','.join(attributes)}"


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

        for model, fields in FIELDS_TO_SANITIZE:
            changed = failed = 0
            try:
                rows = list(model.objects.values("pk", *fields))
            except Exception:
                # Never abort container startup over a cleanup step.
                _logger.exception("sanitize_rich_text_fields: could not read %s", model.__name__)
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
                    if not dry_run:
                        # .update() so save() side effects (bio timestamp,
                        # image handling) do not fire.
                        model.objects.filter(pk=row["pk"]).update(**updates)
                    # Counted and logged only once the write has succeeded.
                    changed += 1
                    # Which row and the names of what was removed, never the
                    # content: debug.log is not private.
                    removed = "; ".join(f"{field}: {removed_markup(row[field], updates[field])}"
                                        for field in sorted(updates))
                    _logger.info("%ssanitize_rich_text_fields: %s pk=%s fields=%s removed: %s",
                                 prefix, model.__name__, row["pk"], ",".join(sorted(updates)),
                                 removed)
                except Exception:
                    failed += 1
                    _logger.exception("sanitize_rich_text_fields: failed on %s pk=%s",
                                      model.__name__, row.get("pk"))

            total += changed
            self.stdout.write(f"{prefix}{model.__name__}: {changed} row(s) "
                              f"{'would change' if dry_run else 'changed'}"
                              + (f", {failed} failed" if failed else ""))

        self.stdout.write(f"{prefix}sanitize_rich_text_fields: {total} row(s) in total")
