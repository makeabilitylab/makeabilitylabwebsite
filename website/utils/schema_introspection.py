"""
Read-only introspection of the live PostgreSQL schema (#1492).

Shared by the ``add_missing_model_columns`` startup command and the admin
Schema report (``website/utils/schema_report.py``), so the two cannot disagree
about column drift.

**Imports are deliberately minimal** (``re`` and ``django.db`` only). The
startup command imports this module, and docker-entrypoint.sh ignores that
command's exit status: an import error here would silently stop the startup
schema repair. Keep it that way.

Everything here is a ``SELECT`` against the PostgreSQL catalogs
(``pg_catalog``). No query reads a user table, so no row value can leave the
database through this module.

Usage::

    from website.utils.schema_introspection import (
        collect_database_schema, column_drift, db_columns,
    )

    existing = db_columns('website_talk')       # {column: (type, nullable)}
    for entry in column_drift(Talk, existing):  # type / nullability drift
        print(entry['kind'], entry['column'])
    schema = collect_database_schema()          # every table in ``public``
"""

import re

from django.db import connection

SCHEMA = 'public'

# pg_constraint.contype codes, spelled out for the report.
CONSTRAINT_TYPES = {
    'p': 'primary_key',
    'u': 'unique',
    'f': 'fk',
    'c': 'check',
    'x': 'exclusion',
    't': 'trigger',
    'n': 'not_null',  # PostgreSQL 18+ records NOT NULL here too
}


def normalize_type(db_type):
    """Map Django's ``db_type()`` spelling and PostgreSQL's ``format_type()``
    spelling of a column type to one comparable string.

    >>> normalize_type('varchar(255)') == normalize_type('character varying(255)')
    True
    >>> normalize_type('varchar(50)') == normalize_type('character varying')
    False
    """
    t = db_type.lower().strip()
    t = re.sub(r'\s*,\s*', ',', t)
    t = re.sub(r'^varchar\b', 'character varying', t)
    t = re.sub(r'^char\b', 'character', t)
    return t


def db_columns(table):
    """Return ``{column name: (formatted type, is nullable)}`` for ``table``.

    An absent table gives an empty dict.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT a.attname, format_type(a.atttypid, a.atttypmod), NOT a.attnotnull
            FROM pg_catalog.pg_attribute a
            WHERE a.attrelid = to_regclass(%s) AND a.attnum > 0 AND NOT a.attisdropped
            """,
            [connection.ops.quote_name(table)],
        )
        return {name: (db_type, nullable) for name, db_type, nullable in cursor.fetchall()}


def column_drift(model, existing):
    """Compare ``model``'s columns that exist in the database with the model.

    Args:
        model: a Django model class (an auto-created M2M through model works).
        existing: ``{column: (formatted type, nullable)}``, as from
            :func:`db_columns` for the model's table.

    Returns:
        A list of dicts, in field order, each
        ``{'table', 'column', 'kind', 'database', 'model'}`` where ``kind`` is
        ``'type'`` (``database``/``model`` are type strings) or
        ``'nullability'`` (``'NULL'``/``'NOT NULL'``). Columns absent from
        ``existing`` are skipped; they are a missing column, not drift.

    Example::

        >>> column_drift(Talk, {'talk_type': ('character varying', True)})
        [{'table': 'website_talk', 'column': 'talk_type', 'kind': 'type',
          'database': 'character varying', 'model': 'varchar(50)'}]
    """
    table = model._meta.db_table
    drift = []
    for field in model._meta.local_concrete_fields:
        column = existing.get(field.column)
        if column is None:
            continue
        db_type, db_nullable = column
        expected = field.db_type(connection)
        if expected and normalize_type(expected) != normalize_type(db_type):
            drift.append({
                'table': table, 'column': field.column, 'kind': 'type',
                'database': db_type, 'model': expected,
            })
        if db_nullable != field.null:
            drift.append({
                'table': table, 'column': field.column, 'kind': 'nullability',
                'database': 'NULL' if db_nullable else 'NOT NULL',
                'model': 'NULL' if field.null else 'NOT NULL',
            })
    return drift


# -- full schema ---------------------------------------------------------------

_TABLES_SQL = """
SELECT c.oid, c.relname
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = %s AND c.relkind IN ('r', 'p')
"""

_COLUMNS_SQL = """
SELECT a.attrelid, a.attnum, a.attname,
       format_type(a.atttypid, a.atttypmod),
       NOT a.attnotnull,
       pg_get_expr(d.adbin, d.adrelid),
       a.attidentity,
       a.attgenerated,
       CASE WHEN a.attcollation <> 0 AND a.attcollation <> t.typcollation
            THEN co.collname END
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_type t ON t.oid = a.atttypid
LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
LEFT JOIN pg_catalog.pg_collation co ON co.oid = a.attcollation
WHERE n.nspname = %s AND c.relkind IN ('r', 'p') AND a.attnum > 0 AND NOT a.attisdropped
"""

_CONSTRAINTS_SQL = """
SELECT con.conrelid, con.conname, con.contype, con.conkey,
       con.confrelid, con.confkey, con.condeferrable, con.condeferred,
       pg_get_constraintdef(con.oid), con.conindid
FROM pg_catalog.pg_constraint con
JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = %s AND c.relkind IN ('r', 'p')
"""

_INDEXES_SQL = """
SELECT i.indrelid, ic.relname, i.indisunique, i.indisprimary,
       i.indkey::int2[], i.indclass::oid[],
       pg_get_indexdef(i.indexrelid),
       pg_get_expr(i.indpred, i.indrelid),
       i.indexrelid
FROM pg_catalog.pg_index i
JOIN pg_catalog.pg_class ic ON ic.oid = i.indexrelid
JOIN pg_catalog.pg_class c ON c.oid = i.indrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = %s AND c.relkind IN ('r', 'p')
"""

_OPCLASSES_SQL = """
SELECT oc.oid, oc.opcname, oc.opcdefault
FROM pg_catalog.pg_opclass oc
"""

_OTHER_SQL = """
SELECT n.nspname, c.relname, c.relkind
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('S', 'v', 'm')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND n.nspname NOT LIKE 'pg\\_%%'
"""

_SCHEMAS_SQL = """
SELECT n.nspname
FROM pg_catalog.pg_namespace n
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', %s)
  AND n.nspname NOT LIKE 'pg\\_%%'
"""


def _fetch(sql, params=()):
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchall()


def collect_database_schema():
    """Return the structure of every table in the ``public`` schema, all apps.

    Structure only: names, types, nullability, defaults, identity/serial,
    collations, constraints (with ``pg_get_constraintdef``) and indexes (with
    ``pg_get_indexdef``). No owners, ACLs, sizes, comments, row counts or
    sequence values. Defaults, check definitions and index predicates are DDL,
    but hand-written ones can contain literals.

    Returns:
        ``{'tables': [...], 'other': {...}}``. ``tables`` is sorted by name;
        within a table, ``columns`` by position and ``constraints`` and
        ``indexes`` by name. ``other`` holds names only (sequences, views,
        materialized views, and non-system schemas other than ``public``),
        each list sorted.
    """
    table_names = {oid: name for oid, name in _fetch(_TABLES_SQL, [SCHEMA])}
    tables = {
        oid: {'name': name, 'columns': [], 'constraints': [], 'indexes': []}
        for oid, name in table_names.items()
    }
    attnames = {}  # (table oid, attnum) -> column name

    for (relid, attnum, name, db_type, nullable, default, identity, generated,
         collation) in _fetch(_COLUMNS_SQL, [SCHEMA]):
        attnames[(relid, attnum)] = name
        tables[relid]['columns'].append({
            'name': name,
            'position': attnum,
            'type': db_type,
            'nullable': nullable,
            'default': default,
            'identity': {'a': 'always', 'd': 'by default'}.get(identity),
            'generated': 'stored' if generated == 's' else None,
            'collation': collation,
        })

    def column_names(relid, attnums):
        # attnum 0 in an index key means an expression, not a column.
        return [attnames.get((relid, n), '(expression)') if n else '(expression)'
                for n in (attnums or [])]

    backing = {}  # index oid -> name of the constraint it backs
    for (relid, name, contype, conkey, confrelid, confkey, deferrable, deferred,
         definition, conindid) in _fetch(_CONSTRAINTS_SQL, [SCHEMA]):
        if conindid:
            backing[conindid] = name
        references = None
        if contype == 'f':
            references = {
                'table': table_names.get(confrelid, '(outside public)'),
                'columns': column_names(confrelid, confkey),
            }
        tables[relid]['constraints'].append({
            'name': name,
            'type': CONSTRAINT_TYPES.get(contype, contype),
            'columns': column_names(relid, conkey),
            'definition': definition,
            'references': references,
            'deferrable': deferrable,
            'initially_deferred': deferred,
        })

    opclasses = {oid: (name, default) for oid, name, default in _fetch(_OPCLASSES_SQL)}
    for (relid, name, unique, primary, indkey, indclass, definition, predicate,
         indexrelid) in _fetch(_INDEXES_SQL, [SCHEMA]):
        # Name an operator class only when it is not the type's default
        # (e.g. varchar_pattern_ops on Django's ``_like`` indexes).
        classes = []
        for oid in indclass or []:
            opname, is_default = opclasses.get(oid, (None, True))
            classes.append(None if is_default else opname)
        tables[relid]['indexes'].append({
            'name': name,
            'columns': column_names(relid, indkey),
            'opclasses': classes,
            'unique': unique,
            'primary': primary,
            'predicate': predicate,
            'definition': definition,
            'constraint': backing.get(indexrelid),
        })

    for table in tables.values():
        table['columns'].sort(key=lambda c: c['position'])
        table['constraints'].sort(key=lambda c: c['name'])
        table['indexes'].sort(key=lambda i: i['name'])

    other = {'sequences': [], 'views': [], 'materialized_views': []}
    kinds = {'S': 'sequences', 'v': 'views', 'm': 'materialized_views'}
    for schema, name, relkind in _fetch(_OTHER_SQL):
        other[kinds[relkind]].append(name if schema == SCHEMA else f'{schema}.{name}')
    other['schemas'] = [row[0] for row in _fetch(_SCHEMAS_SQL, [SCHEMA])]
    for names in other.values():
        names.sort()

    return {
        'tables': sorted(tables.values(), key=lambda t: t['name']),
        'other': other,
    }
