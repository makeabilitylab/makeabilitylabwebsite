"""
Read-only, superuser-gated admin views for the Data Health dashboard.

Wired into the admin URLconf by ``MakeabilityLabAdminSite.get_urls()``
(website/admin/admin_site.py). ``self.admin_view`` already enforces staff +
login; these views additionally require ``is_superuser`` because the
underlying checks expose personal data (e.g. member emails).
"""

import json
import re

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.shortcuts import render

from website.admin.data_health.registry import REGISTRY, get_check, rows_to_csv_response
from website.utils.schema_report import DIFF_KINDS, build_schema_report


def _require_superuser(request):
    """Raise PermissionDenied unless the logged-in admin is a superuser."""
    if not request.user.is_superuser:
        raise PermissionDenied("Data Health pages require superuser access.")


def _admin_context(request, title):
    """Base admin chrome context (site header, nav, etc.) plus a page title."""
    context = admin.site.each_context(request)
    context['title'] = title
    return context


def dashboard(request):
    """Hub page: list every registered check with its flagged-row count."""
    _require_superuser(request)
    checks = [
        {
            'slug': c.slug,
            'title': c.title,
            'description': c.description,
            'group': c.group,
            'count': c.count(),
        }
        for c in REGISTRY
    ]
    context = _admin_context(request, title='Data Health')
    context['checks'] = checks
    return render(request, 'admin/data_health/dashboard.html', context)


def detail(request, check_slug):
    """Detail page: full table for one check plus a CSV-download link."""
    _require_superuser(request)
    check = get_check(check_slug)
    if check is None:
        raise Http404("Unknown data-health check.")
    # Flatten dict rows into cell lists aligned to the column order so the
    # template can render them without a dynamic dict-lookup filter. Each row
    # also carries an optional (label, url) action link the check may provide.
    columns = check.columns
    rows = [
        {'cells': [row.get(col, '') for col in columns],
         'link': check.row_link(row)}
        for row in check.get_rows()
    ]
    context = _admin_context(request, title=check.title)
    context['check'] = check
    context['columns'] = columns
    context['rows'] = rows
    context['has_links'] = any(row['link'] for row in rows)
    return render(request, 'admin/data_health/detail.html', context)


def export_csv(request, check_slug):
    """Stream one check's rows as a CSV download (generated on the fly)."""
    _require_superuser(request)
    check = get_check(check_slug)
    if check is None:
        raise Http404("Unknown data-health check.")
    return rows_to_csv_response(check)


# Headings for the schema report's diff groups, in page order (#1492).
SCHEMA_KIND_TITLES = {
    'missing_table': 'Tables the models define but the database lacks',
    'extra_table': 'website_* tables the database has but no model defines',
    'missing_column': 'Columns the models define but the database lacks',
    'extra_column': 'Columns the database has but the models lack',
    'type': 'Column type differs',
    'nullability': 'Nullability differs',
    'default': 'Database default the models do not set',
    'pk_generation': 'Primary keys not generated as identity columns',
    'missing_index': 'Indexes the models expect but the database lacks',
    'extra_index': 'Indexes the database has but the models do not create',
    'missing_constraint': 'Constraints the models expect but the database lacks',
    'extra_constraint': 'Constraints the database has but the models do not create',
    'fk_target': 'Foreign key points at a different table',
    'unsupported': 'Model constructs this report cannot compare',
}


def schema_report(request):
    """Superuser-only page: the website models' drift from this server's
    database schema, plus the recorded migrations (#1492).

    Read-only: every query reads the PostgreSQL catalogs or
    ``django_migrations``. The full schema is in the download, not here.
    """
    _require_superuser(request)
    report = build_schema_report()
    groups = []
    for kind in DIFF_KINDS:
        entries = [e for e in report['diff'] if e['kind'] == kind]
        if kind == 'pk_generation':
            # One summary entry; flatten it to one row per generation style.
            entries = [
                {'table': ', '.join(tables), 'columns': [], 'database': style,
                 'model': entry['model'], 'type': None}
                for entry in entries for style, tables in entry['database'].items()
            ]
        if entries:
            groups.append({'kind': kind, 'title': SCHEMA_KIND_TITLES[kind], 'entries': entries})
    context = _admin_context(request, title='Schema report')
    context.update({
        'meta': report['meta'],
        'groups': groups,
        # Count the rows the page shows: the pk_generation summary entry
        # becomes one row per generation style.
        'diff_count': sum(len(group['entries']) for group in groups),
        'table_count': len(report['database']['tables']),
        'model_table_count': len(report['models']['tables']),
        'website_migrations': [r for r in report['migrations']['recorded']
                               if r['app'] == 'website'],
        'website_on_disk': report['migrations']['on_disk'].get('website'),
        'loader_error': report['migrations']['loader_error'],
        'role_rolsuper': report['privileges']['role_rolsuper'],
        'tables_not_owned': [t['name'] for t in report['privileges']['tables']
                             if not t['role_owns_table']],
    })
    return render(request, 'admin/data_health/schema_report.html', context)


def schema_report_download(request):
    """Return the whole schema report as a JSON attachment (#1492).

    Built in memory and sent in the response: nothing is written to disk, in
    particular nothing under the web-served ``media/`` tree, and the content
    is never logged. The filename carries the server's ``DJANGO_ENV`` and the
    UTC date, e.g. ``schema-report-test-2026-12-03.json``.
    """
    _require_superuser(request)
    report = build_schema_report()
    env = re.sub(r'[^a-z0-9_-]', '', report['meta']['django_env'].lower()) or 'unknown'
    day = report['meta']['generated_at'][:10]
    body = json.dumps(report, indent=2, sort_keys=True)
    response = HttpResponse(body, content_type='application/json')
    response['Content-Disposition'] = f'attachment; filename="schema-report-{env}-{day}.json"'
    return response
