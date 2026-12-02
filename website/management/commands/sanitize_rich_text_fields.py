"""
Clean the stored value of every model field that the site renders as HTML.

New and edited rows are cleaned by each model's ``save()``; this command brings
rows saved before that rule in line. It runs on every container start (see
docker-entrypoint.sh) and is idempotent: a cleaned value cleans to itself, so a
second run changes nothing.

Usage::

    python manage.py sanitize_rich_text_fields --dry-run   # report only
    python manage.py sanitize_rich_text_fields

A legitimate value that uses a tag outside the allowlist in
``website/utils/html_sanitize.py`` loses that tag (its text is kept), so run
``--dry-run`` against real data and widen the allowlist first if needed.
"""

import logging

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
            changed = 0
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
                    changed += 1
                    # Log which row, never the content: debug.log is not private.
                    _logger.info("%ssanitize_rich_text_fields: %s pk=%s fields=%s",
                                 prefix, model.__name__, row["pk"], ",".join(sorted(updates)))
                    if not dry_run:
                        # .update() so save() side effects (bio timestamp,
                        # image handling) do not fire.
                        model.objects.filter(pk=row["pk"]).update(**updates)
                except Exception:
                    _logger.exception("sanitize_rich_text_fields: failed on %s pk=%s",
                                      model.__name__, row.get("pk"))

            total += changed
            self.stdout.write(f"{prefix}{model.__name__}: {changed} row(s) "
                              f"{'would change' if dry_run else 'changed'}")

        self.stdout.write(f"{prefix}sanitize_rich_text_fields: {total} row(s) in total")
