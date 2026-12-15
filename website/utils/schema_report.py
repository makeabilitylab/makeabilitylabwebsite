"""
The admin Schema report (#1492): a server's database schema and its drift
from the ``website`` models.

Why this exists: committing migrations (#1317) needs a trustworthy picture of
each server's real schema, and there is no shell on the Docker host and no
network path to its Postgres. This module builds that picture from inside the
running site, for the superuser-only page and JSON download under Admin →
Data Health (``website/admin/data_health/views.py``).

:func:`build_schema_report` returns one JSON-ready dict:

``meta``
    A fixed allowlist (:data:`META_KEYS`) of build and server versions. No
    database name, user, host or password. Every volatile value lives here, so
    two servers' files diff cleanly outside ``meta``.
``database``
    Every table in the ``public`` schema, all apps
    (:func:`~website.utils.schema_introspection.collect_database_schema`).
``models``
    What the ``website`` models expect: columns, primary key, unique sets,
    indexes, foreign keys and checks per table, M2M through tables included.
``diff``
    A flat list of ``{'table', 'kind', 'columns', 'database', 'model'}``
    entries (constraint entries add ``'type'``). Kinds: ``missing_table``,
    ``extra_table``, ``missing_column``, ``extra_column``, ``type``,
    ``nullability``, ``default``, ``missing_index``, ``extra_index``,
    ``missing_constraint``, ``extra_constraint``, ``fk_target``,
    ``pk_generation`` (one summary entry) and ``unsupported`` (a model
    construct this module cannot derive; never skipped silently). Indexes
    and constraints are matched by what they cover, not by name.
``migrations``
    ``django_migrations`` rows for all apps, per-app migration names on
    disk, and ``loader_error`` (an exception class, or None).
``privileges``
    Whether the role the site connects as is a superuser, and per table
    whether it owns it (#1317): the migrations' DDL needs one or the other.
    Booleans only, no role names
    (:func:`~website.utils.schema_introspection.collect_privileges`). Not kept
    in committed fixtures.

Structure only: apart from ``django_migrations``, every query reads the
PostgreSQL catalogs, never a user table, and nothing is written anywhere.
The report is never logged, because ``debug.log`` is under web-served media.

Usage::

    from website.utils.schema_report import build_schema_report

    report = build_schema_report()
    for entry in report['diff']:
        print(entry['table'], entry['kind'], entry['columns'])
"""

import os
from collections import Counter, defaultdict
from datetime import datetime, timezone

import django
from django.apps import apps
from django.conf import settings
from django.db import connection, models
from django.db.migrations.loader import MigrationLoader
from django.db.models.fields import NOT_PROVIDED

from website.utils.schema_introspection import (
    collect_database_schema,
    collect_privileges,
    column_drift,
)

APP_LABEL = 'website'

# Bump when the file's structure changes incompatibly.
FORMAT_VERSION = 1

META_KEYS = (
    'format_version', 'generated_at', 'django_env', 'website_version',
    'git_sha', 'django_version', 'postgres_version', 'postgres_server_version',
)

# Order of the diff groups on the page.
DIFF_KINDS = (
    'missing_table', 'extra_table', 'missing_column', 'extra_column', 'type',
    'nullability', 'default', 'pk_generation', 'missing_index', 'extra_index',
    'missing_constraint', 'extra_constraint', 'fk_target', 'unsupported',
)


# -- models side ----------------------------------------------------------------

def website_models():
    """Managed, concrete ``website`` models plus their auto-created M2M
    through models, sorted by table name."""
    found = [
        m for m in apps.get_app_config(APP_LABEL).get_models(include_auto_created=True)
        if m._meta.managed and not m._meta.proxy
    ]
    return sorted(found, key=lambda m: m._meta.db_table)


def _is_simple_index(index):
    """True for a plain ``models.Index(fields=[...])``, which this module can
    derive; anything fancier is reported as unsupported."""
    return (
        type(index) is models.Index
        and index.fields
        and not index.expressions
        and not index.condition
        and not index.opclasses
        and not index.include
        and not any(f.startswith('-') for f in index.fields)
    )


def _is_simple_unique(constraint):
    """True for a plain ``UniqueConstraint(fields=[...])``."""
    return (
        isinstance(constraint, models.UniqueConstraint)
        and constraint.fields
        and not constraint.condition
        and not constraint.expressions
        and not constraint.include
        and not constraint.opclasses
        and constraint.deferrable is None
        and getattr(constraint, 'nulls_distinct', None) is None
    )


def _index_sort_key(index):
    return (index['columns'], [o or '' for o in index['opclasses']])


def expected_table(model):
    """Return what ``model`` expects of its table, as a JSON-ready dict.

    Mirrors what Django's PostgreSQL schema editor creates for the
    constructs the ``website`` models use: plain fields, primary keys,
    ``unique``, ``db_index``, foreign keys (with their implicit index),
    ``unique_together``, plain ``Meta.indexes``/``UniqueConstraint``, field
    checks (e.g. ``PositiveIntegerField``), and the ``_like`` pattern index
    Django adds for an indexed or unique ``varchar``/``text`` column.
    Anything else is listed under ``unsupported``.
    """
    meta = model._meta
    columns, unique, indexes, foreign_keys, checks, unsupported = [], [], [], [], [], []
    by_name = {f.name: f for f in meta.local_concrete_fields}

    def cols(field_names):
        return [meta.get_field(name).column for name in field_names]

    for field in meta.local_concrete_fields:
        db_type = field.db_type(connection)
        if db_type is None:
            unsupported.append((field.column, f'field {field.name} has no database type'))
            continue
        columns.append({
            'name': field.column,
            'type': db_type,
            'null': field.null,
            'primary_key': field.primary_key,
        })
        if getattr(field, 'db_default', NOT_PROVIDED) is not NOT_PROVIDED:
            unsupported.append((field.column, f'field {field.name} has db_default'))
        if getattr(field, 'db_collation', None):
            unsupported.append((field.column, f'field {field.name} has db_collation'))
        if isinstance(field, getattr(models, 'GeneratedField', ())):
            unsupported.append((field.column, f'field {field.name} is a GeneratedField'))
        if field.unique and not field.primary_key:
            unique.append([field.column])
        if field.db_index and not field.unique:
            indexes.append({'columns': [field.column], 'opclasses': [None]})
        if (field.db_index or field.unique) and '[' not in db_type:
            if db_type.startswith('varchar'):
                indexes.append({'columns': [field.column], 'opclasses': ['varchar_pattern_ops']})
            elif db_type.startswith('text'):
                indexes.append({'columns': [field.column], 'opclasses': ['text_pattern_ops']})
        if field.remote_field is not None and getattr(field, 'db_constraint', False):
            foreign_keys.append({
                'column': field.column,
                'references': (f'{field.related_model._meta.db_table}.'
                               f'{field.target_field.column}'),
            })
        if field.db_parameters(connection).get('check'):
            checks.append([field.column])

    for fields in meta.unique_together:
        unique.append(cols(fields))
    if getattr(meta, 'index_together', None):
        unsupported.append((None, 'Meta.index_together'))
    for index in meta.indexes:
        if _is_simple_index(index):
            names = cols(index.fields)
            indexes.append({'columns': names, 'opclasses': [None] * len(names)})
        else:
            unsupported.append((None, f'Meta.indexes: {type(index).__name__} {index.name}'))
    for constraint in meta.constraints:
        if _is_simple_unique(constraint):
            unique.append(cols(constraint.fields))
        else:
            unsupported.append(
                (None, f'Meta.constraints: {type(constraint).__name__} {constraint.name}')
            )

    pk = meta.pk if meta.pk is not None and meta.pk.name in by_name else None
    generation = None
    if pk is not None and isinstance(pk, models.fields.AutoFieldMixin):
        generation = 'identity'  # Django 4.1+ creates identity columns

    return {
        'name': meta.db_table,
        'model': meta.label,
        'columns': sorted(columns, key=lambda c: c['name']),
        'primary_key': {
            'columns': [pk.column] if pk is not None else [],
            'generation': generation,
        },
        'unique': sorted(unique),
        'indexes': sorted(indexes, key=_index_sort_key),
        'foreign_keys': sorted(foreign_keys, key=lambda f: f['column']),
        'checks': sorted(checks),
        'unsupported': sorted(
            [{'column': c, 'description': d} for c, d in unsupported],
            key=lambda u: (u['column'] or '', u['description']),
        ),
    }


def collect_model_schema(model_list=None):
    """Return ``{'app': 'website', 'tables': [...]}``, one
    :func:`expected_table` dict per model, sorted by table name."""
    model_list = website_models() if model_list is None else model_list
    return {'app': APP_LABEL, 'tables': [expected_table(m) for m in model_list]}


# -- diff -------------------------------------------------------------------------

def _entry(table, kind, columns=(), database=None, model=None, **extra):
    entry = {'table': table, 'kind': kind, 'columns': list(columns),
             'database': database, 'model': model}
    entry.update(extra)
    return entry


def _counter_diff(expected, actual):
    """Return (missing, extra) multisets of ``expected`` vs ``actual`` keys."""
    expected, actual = Counter(expected), Counter(actual)
    return list((expected - actual).elements()), list((actual - expected).elements())


def _diff_table(model, want, have, entries, generations):
    """Append the diff entries for one model table that exists."""
    table = want['name']
    existing = {c['name']: (c['type'], c['nullable']) for c in have['columns']}
    db_cols = {c['name']: c for c in have['columns']}
    model_cols = {c['name']: c for c in want['columns']}

    for name in sorted(set(model_cols) - set(existing)):
        entries.append(_entry(table, 'missing_column', [name], model=model_cols[name]['type']))
    for name in sorted(set(existing) - set(model_cols)):
        entries.append(_entry(table, 'extra_column', [name], database=existing[name][0]))
    for drift in column_drift(model, existing):
        entries.append(_entry(table, drift['kind'], [drift['column']],
                              drift['database'], drift['model']))

    def present(columns):
        # Index/constraint entries on a missing column would only repeat the
        # missing_column entry.
        return all(c in db_cols for c in columns)

    # Defaults, and how the primary key gets its values.
    pk_cols = want['primary_key']['columns']
    expected_generation = want['primary_key']['generation']
    for name in sorted(set(model_cols) & set(db_cols)):
        column = db_cols[name]
        default = column['default']
        is_serial = bool(default) and default.startswith('nextval(')
        if name in pk_cols and expected_generation == 'identity':
            actual = 'identity' if column['identity'] else ('serial' if is_serial else 'none')
            if actual != 'identity':
                generations[actual].append(table)
            if is_serial:
                continue  # folded into pk_generation, not a default
        if default is not None:
            entries.append(_entry(table, 'default', [name], database=default, model=None))

    constraints = have['constraints']
    by_type = defaultdict(list)
    for con in constraints:
        by_type[con['type']].append(con)

    # Primary key.
    db_pk = [tuple(c['columns']) for c in by_type['primary_key']]
    want_pk = [tuple(pk_cols)] if pk_cols else []
    missing, extra = _counter_diff(want_pk, db_pk)
    for cols in missing:
        if present(cols):
            entries.append(_entry(table, 'missing_constraint', cols,
                                  model='primary key', type='primary_key'))
    for cols in extra:
        entries.append(_entry(table, 'extra_constraint', cols,
                              database='primary key', type='primary_key'))

    # Unique constraints, matched by their column list. Several constraints
    # can cover the same columns, so keep every definition per key, and let
    # the expected constraints claim the plain ``UNIQUE (cols)`` ones (what
    # Django creates) so an extra entry shows the hand-made definition.
    defs = defaultdict(list)
    for con in by_type['unique']:
        defs[tuple(con['columns'])].append(con['definition'])
    for cols, found in defs.items():
        plain = f"UNIQUE ({', '.join(cols)})"
        found.sort(key=lambda d: d == plain)  # plain ones last; extras pop first
    missing, extra = _counter_diff([tuple(u) for u in want['unique']],
                                   [tuple(c['columns']) for c in by_type['unique']])
    for cols in missing:
        if present(cols):
            entries.append(_entry(table, 'missing_constraint', cols, model='UNIQUE', type='unique'))
    for cols in extra:
        entries.append(_entry(table, 'extra_constraint', cols, database=defs[cols].pop(0),
                              type='unique'))

    # Check constraints, matched by the columns they mention.
    defs = defaultdict(list)
    for con in by_type['check']:
        defs[tuple(sorted(con['columns']))].append(con['definition'])
    missing, extra = _counter_diff([tuple(sorted(c)) for c in want['checks']],
                                   [tuple(sorted(c['columns'])) for c in by_type['check']])
    for cols in missing:
        if present(cols):
            entries.append(_entry(table, 'missing_constraint', cols, model='CHECK', type='check'))
    for cols in extra:
        entries.append(_entry(table, 'extra_constraint', cols, database=defs[cols].pop(0),
                              type='check'))

    # Foreign keys, matched by column; a different target is fk_target.
    db_fks = defaultdict(list)
    for con in by_type['fk']:
        ref = con['references']
        db_fks[tuple(con['columns'])].append(f"{ref['table']}.{','.join(ref['columns'])}")
    for fk in want['foreign_keys']:
        cols = (fk['column'],)
        targets = db_fks.pop(cols, [])
        if fk['references'] in targets:
            targets.remove(fk['references'])
        elif targets:
            entries.append(_entry(table, 'fk_target', cols, database=targets.pop(0),
                                  model=fk['references']))
        elif present(cols):
            entries.append(_entry(table, 'missing_constraint', cols,
                                  model=f"REFERENCES {fk['references']}", type='fk'))
        for target in targets:
            entries.append(_entry(table, 'extra_constraint', cols,
                                  database=f'REFERENCES {target}', type='fk'))
    for cols, targets in db_fks.items():
        for target in targets:
            entries.append(_entry(table, 'extra_constraint', cols,
                                  database=f'REFERENCES {target}', type='fk'))

    # Any other constraint kind is not something the models create.
    for kind in ('exclusion', 'trigger'):
        for con in by_type[kind]:
            entries.append(_entry(table, 'extra_constraint', con['columns'],
                                  database=con['definition'], type=kind))

    # Indexes that do not back a constraint, matched by what they cover and
    # how: columns, operator classes, uniqueness, predicate, access method,
    # sort direction, nulls ordering and validity. Django creates valid,
    # ascending, NULLS LAST btree indexes; anything else on the same columns
    # is reported, not matched.
    def key(columns, opclasses, unique=False, predicate=None, method='btree',
            descending=None, nulls_first=None, valid=True):
        default = [False] * len(opclasses)
        return (tuple(columns), tuple(o or '' for o in opclasses), unique, predicate or '',
                method, tuple(descending or default), tuple(nulls_first or default), valid)

    def db_key(index):
        return key(index['columns'], index['opclasses'], index['unique'], index['predicate'],
                   index['method'], index['descending'], index['nulls_first'], index['valid'])

    db_indexes = [i for i in have['indexes'] if not i['constraint'] and not i['primary']]
    defs = defaultdict(list)
    for index in db_indexes:
        # pg_get_indexdef never says INVALID (e.g. a failed CREATE INDEX
        # CONCURRENTLY), so say it here.
        suffix = '' if index['valid'] else ' -- INVALID'
        defs[db_key(index)].append(index['definition'] + suffix)
    missing, extra = _counter_diff(
        [key(i['columns'], i['opclasses']) for i in want['indexes']],
        [db_key(i) for i in db_indexes],
    )
    for k in missing:
        if present(k[0]):
            opclass = f" {','.join(o for o in k[1] if o)}" if any(k[1]) else ''
            entries.append(_entry(table, 'missing_index', k[0],
                                  model=f"INDEX ({', '.join(k[0])}){opclass}"))
    for k in extra:
        entries.append(_entry(table, 'extra_index', k[0], database=defs[k].pop(0)))


def diff_schemas(database, model_list=None):
    """Compare a :func:`collect_database_schema` result with the models.

    Returns the flat, sorted list of diff entries described in the module
    docstring. Only ``website`` tables are compared (tables named
    ``website_*``); every other app's tables are in ``database`` only.
    """
    model_list = website_models() if model_list is None else model_list
    db_tables = {t['name']: t for t in database['tables']}
    entries = []
    generations = defaultdict(list)
    expected_names = set()

    for model in model_list:
        want = expected_table(model)
        table = want['name']
        expected_names.add(table)
        for item in want['unsupported']:
            columns = [item['column']] if item['column'] else []
            entries.append(_entry(table, 'unsupported', columns, model=item['description']))
        if table not in db_tables:
            entries.append(_entry(table, 'missing_table', model=want['model']))
            continue
        _diff_table(model, want, db_tables[table], entries, generations)

    prefix = f'{APP_LABEL}_'
    for name in sorted(set(db_tables) - expected_names):
        if name.startswith(prefix):
            columns = len(db_tables[name]['columns'])
            entries.append(_entry(name, 'extra_table', database=f'{columns} columns'))

    if generations:
        entries.append(_entry(
            None, 'pk_generation',
            database={kind: sorted(tables) for kind, tables in sorted(generations.items())},
            model='identity',
        ))

    entries.sort(key=lambda e: (e['table'] or '', e['kind'], e['columns']))
    return entries


# -- migrations ---------------------------------------------------------------------

def collect_migration_state():
    """Return ``{'recorded': [...], 'on_disk': {...}, 'loader_error': ...}``.

    ``recorded`` is every ``django_migrations`` row (``app``, ``name``,
    ``applied`` as ISO 8601), sorted by app then name. ``on_disk`` maps each
    app to its migration module, the names on disk, and the applied/on-disk
    differences; ``on_disk['website']`` also says whether the migrations
    directory exists and is writable by this process.

    The files are read with ``load_disk()`` only, without building the
    dependency graph, so a broken history (a missing dependency, say) still
    lists every file. If reading them fails anyway, ``loader_error`` is the
    exception class and the names are left empty: the message is left out
    because it can quote file contents. Otherwise ``loader_error`` is None.
    """
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('django_migrations') IS NOT NULL")
        has_table = cursor.fetchone()[0]
        rows = []
        if has_table:
            cursor.execute("SELECT app, name, applied FROM django_migrations ORDER BY app, name")
            rows = cursor.fetchall()
    recorded = [
        {'app': app, 'name': name, 'applied': applied.isoformat() if applied else None}
        for app, name, applied in rows
    ]

    disk = defaultdict(set)
    loader_error = None
    try:
        loader = MigrationLoader(None, load=False, ignore_no_migrations=True)
        loader.load_disk()
        for app, name in loader.disk_migrations:
            disk[app].add(name)
    except Exception as exc:  # a broken history is a finding, not a 500
        loader_error = type(exc).__name__
        disk.clear()

    applied = defaultdict(set)
    for row in recorded:
        applied[row['app']].add(row['name'])

    on_disk = {}
    for app in sorted(set(disk) | set(applied) | {APP_LABEL}):
        try:
            module, _ = MigrationLoader.migrations_module(app)
        except LookupError:  # recorded by an app no longer installed
            module = None
        on_disk[app] = {
            'module': module,
            'on_disk': sorted(disk[app]),
            'applied_not_on_disk': [] if loader_error else sorted(applied[app] - disk[app]),
            'on_disk_unapplied': sorted(disk[app] - applied[app]),
        }

    directory = os.path.join(apps.get_app_config(APP_LABEL).path, 'migrations')
    on_disk[APP_LABEL]['directory_exists'] = os.path.isdir(directory)
    on_disk[APP_LABEL]['directory_writable'] = (
        os.path.isdir(directory) and os.access(directory, os.W_OK)
    )
    return {'recorded': recorded, 'on_disk': on_disk, 'loader_error': loader_error}


# -- whole report ---------------------------------------------------------------------

def _meta(generated_at):
    from website.views.version import _read_build_info  # deferred: views import a lot

    version = connection.pg_version  # e.g. 160004; no query, read off the connection
    with connection.cursor() as cursor:
        # The full version string, including the build. Superuser-only page;
        # meta never goes into committed fixtures (schema_report_to_sql.py
        # fixture mode drops it).
        cursor.execute("SELECT current_setting('server_version')")
        server_version = cursor.fetchone()[0]
    return {
        'format_version': FORMAT_VERSION,
        'generated_at': generated_at.isoformat(timespec='seconds'),
        'django_env': settings.DJANGO_ENV or 'unknown',
        'website_version': settings.ML_WEBSITE_VERSION,
        'git_sha': _read_build_info()['git_sha'],
        'django_version': django.get_version(),
        'postgres_version': f'{version // 10000}.{version % 10000}',
        'postgres_server_version': server_version,
    }


def build_schema_report(generated_at=None):
    """Build the whole report as a JSON-ready dict (see the module docstring)."""
    generated_at = generated_at or datetime.now(timezone.utc)
    database = collect_database_schema()
    model_list = website_models()
    return {
        'meta': _meta(generated_at),
        'database': database,
        'models': collect_model_schema(model_list),
        'diff': diff_schemas(database, model_list),
        'migrations': collect_migration_state(),
        'privileges': collect_privileges(),
    }
