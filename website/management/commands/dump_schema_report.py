"""
Print the admin Schema report (#1492) as JSON on stdout.

The same report the superuser-only Admin -> Data Health -> Schema report page
offers as a download, for use where there is no browser: chiefly
``scripts/rehearse_schema.py``, which builds a replica of a server's schema
and compares the report of the replica with the server's (#1317).

Structure only, as on the page: it reads the PostgreSQL catalogs and
``django_migrations``, never a user table. It writes only stdout or the
``--output`` file, and
never logs the report (``debug.log`` is under web-served media).

Usage::

    python manage.py dump_schema_report --output schema-report.json
    python manage.py dump_schema_report            # to stdout

Prefer ``--output``: ``settings.py`` prints a few configuration lines to
stdout at startup, which would end up in front of the JSON.
"""

import json

from django.core.management.base import BaseCommand

from website.utils.schema_report import build_schema_report


class Command(BaseCommand):
    help = 'Print the Schema report (#1492) for this database as JSON on stdout.'

    def add_arguments(self, parser):
        parser.add_argument('--indent', type=int, default=1,
                            help='JSON indent (default 1; 0 for compact JSON on a single line).')
        parser.add_argument('--output', help='write the JSON to this file instead of stdout')

    def handle(self, *args, **options):
        text = json.dumps(build_schema_report(), indent=options['indent'] or None, sort_keys=True)
        if options['output']:
            with open(options['output'], 'w', encoding='utf-8') as f:
                f.write(text + '\n')
        else:
            self.stdout.write(text)
