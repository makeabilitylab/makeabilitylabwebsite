#!/usr/bin/env python3
"""
Turn an admin Schema report (#1492) into SQL that rebuilds that server's schema
in an empty PostgreSQL database, so migrations can be rehearsed against a
faithful replica of the test or production schema (#1317) without a shell on
either server.

The report comes from Admin -> Data Health -> Schema report -> Download JSON.
It holds structure only (no row values), plus the ``django_migrations`` rows.

**The report is untrusted input.** It is a downloaded file, and the replica is
loaded into a real PostgreSQL server, so this script never pastes a string
from the report into SQL. Every identifier must be a plain lowercase name and
is quoted; every column type and default must match a short allowlist;
constraints and indexes are rebuilt from the report's structured fields (type,
columns, referenced table, opclasses, ...) rather than from its ``definition``
text, and the only free-form expression accepted is a ``CHECK ((col >= 0))``.
Anything else stops the script with a message naming the table, so the
allowlist grows deliberately. ``scripts/rehearse_schema.py`` additionally loads
the SQL as a non-superuser role.

Standard library only; run it with ``python3 -I`` (isolated mode) so nothing
next to the downloaded file can be imported.

Usage::

    # SQL replica of a downloaded report (format_version 1)
    python3 -I scripts/schema_report_to_sql.py sql schema-report-test-2026-12-05.json > replica.sql

    # A fixture safe to commit to this public repo: structure and migration
    # names only (no meta, which describes the server; no timestamps).
    python3 -I scripts/schema_report_to_sql.py fixture schema-report-test-2026-12-05.json \\
        > website/tests/fixtures/schema/test.json

Not reproduced, because no report so far contains any: views, materialized
views, extra schemas, generated columns, column collations, partial or
non-btree indexes. Each is refused if present.
"""

import argparse
import json
import re
import sys

SUPPORTED_FORMAT_VERSIONS = {1}

IDENT_RE = re.compile(r'[a-z_][a-z0-9_]{0,62}', re.ASCII)
MIGRATION_NAME_RE = re.compile(r'[A-Za-z0-9_]{1,255}', re.ASCII)
TIMESTAMP_RE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?([+-][0-9]{2}:[0-9]{2}|Z)?', re.ASCII)

# Column types as PostgreSQL's format_type() spells them: only those the
# reports contain so far. Grow it deliberately, with a test.
TYPE_RE = re.compile(
    r'(?:integer|smallint|boolean|text|date|inet|timestamp with time zone'
    r'|character varying(?:\([0-9]{1,5}\))?)',
    re.ASCII,
)

NEXTVAL_RE = re.compile(r"nextval\('([a-z_][a-z0-9_]{0,62})'::regclass\)", re.ASCII)
NUMBER_RE = re.compile(r'-?[0-9]{1,18}(?:\.[0-9]{1,18})?', re.ASCII)
CHECK_NONNEG_RE = re.compile(r'CHECK \(\(([a-z_][a-z0-9_]{0,62}) >= 0\)\)', re.ASCII)

IDENTITY_KINDS = {'by default': 'BY DEFAULT', 'always': 'ALWAYS'}
OPCLASSES = {None, 'varchar_pattern_ops', 'text_pattern_ops'}

# The keys a fixture keeps, per object in the database section. Anything else
# is refused by report_to_fixture(), so new report keys get a deliberate
# decision before they can reach the public repo.
FIXTURE_KEYS = {
    'database': ('other', 'tables'),
    'other': ('materialized_views', 'schemas', 'sequences', 'views'),
    'table': ('columns', 'constraints', 'indexes', 'name'),
    'column': ('collation', 'default', 'generated', 'identity', 'name', 'nullable',
               'position', 'type'),
    'constraint': ('columns', 'deferrable', 'definition', 'initially_deferred', 'name',
                   'references', 'type'),
    'references': ('columns', 'table'),
    'index': ('columns', 'constraint', 'definition', 'descending', 'method', 'name',
              'nulls_first', 'opclasses', 'predicate', 'primary', 'unique', 'valid'),
}

# Timestamp written for migration rows whose time was stripped from a fixture.
STRIPPED_APPLIED = '2000-01-01T00:00:00+00:00'


class ReportError(ValueError):
    """The report holds something this script refuses to turn into SQL."""


def ident(name, where):
    """Return ``name`` double-quoted, after checking it is a plain identifier."""
    if not isinstance(name, str) or not IDENT_RE.fullmatch(name):
        raise ReportError(f'{where}: not a plain identifier: {name!r}')
    return f'"{name}"'


def ident_list(names, where):
    if not isinstance(names, list) or not names:
        raise ReportError(f'{where}: expected a non-empty column list')
    return ', '.join(ident(n, where) for n in names)


def _check_bools(item, keys, where):
    """Refuse unless each of ``keys`` in ``item`` is a real bool (not 0, 1 or
    a string), since a fixture commits these values verbatim."""
    for key in keys:
        if not isinstance(item.get(key), bool):
            raise ReportError(f'{where}: {key} must be true or false, got {item.get(key)!r}')


def column_sql(table, column, sequences):
    """Return the column definition for CREATE TABLE, and the sequence its
    default draws from (or None)."""
    where = f'{table!r}.{column.get("name")!r}'
    name = ident(column.get('name'), where)
    col_type = column.get('type')
    if not isinstance(col_type, str) or not TYPE_RE.fullmatch(col_type):
        raise ReportError(f'{where}: column type not in the allowlist: {col_type!r}')
    if column.get('generated') is not None or column.get('collation') is not None:
        raise ReportError(f'{where}: generated columns and collations are not supported')

    parts = [name, col_type]
    owner_seq = None
    identity, default = column.get('identity'), column.get('default')
    if identity is not None:
        if identity not in IDENTITY_KINDS:
            raise ReportError(f'{where}: unknown identity kind {identity!r}')
        if default is not None:
            # PostgreSQL never reports one; it would be committed unchecked.
            raise ReportError(f'{where}: an identity column cannot have a default')
        parts.append(f'GENERATED {IDENTITY_KINDS[identity]} AS IDENTITY')
    elif default is not None:
        match = NEXTVAL_RE.fullmatch(default) if isinstance(default, str) else None
        if match:
            owner_seq = match.group(1)
            if owner_seq not in sequences:
                raise ReportError(f'{where}: default uses unlisted sequence {owner_seq!r}')
            parts.append(f"DEFAULT nextval('{owner_seq}'::regclass)")
        elif isinstance(default, str) and NUMBER_RE.fullmatch(default):
            parts.append(f'DEFAULT {default}')
        elif default in ('true', 'false'):
            parts.append(f'DEFAULT {default}')
        else:
            raise ReportError(f'{where}: column default not in the allowlist: {default!r}')
    if column.get('nullable') is False:
        parts.append('NOT NULL')
    elif column.get('nullable') is not True:
        raise ReportError(f'{where}: nullable must be true or false')
    return ' '.join(parts), owner_seq


def constraint_sql(table, con, table_names):
    """Return ``ALTER TABLE ... ADD CONSTRAINT`` for one reported constraint."""
    where = f'{table!r} constraint {con.get("name")!r}'
    name = ident(con.get('name'), where)
    kind = con.get('type')
    cols = con.get('columns')
    _check_bools(con, ('deferrable', 'initially_deferred'), where)
    if kind != 'fk' and con.get('references') is not None:
        raise ReportError(f'{where}: only a foreign key may have references')
    if kind == 'primary_key':
        body = f'PRIMARY KEY ({ident_list(cols, where)})'
    elif kind == 'unique':
        body = f'UNIQUE ({ident_list(cols, where)})'
    elif kind == 'fk':
        ref = con.get('references') or {}
        ref_table = ref.get('table')
        if ref_table not in table_names:
            raise ReportError(f'{where}: references a table not in the report: {ref_table!r}')
        body = (f'FOREIGN KEY ({ident_list(cols, where)}) '
                f'REFERENCES {ident(ref_table, where)} ({ident_list(ref.get("columns"), where)})')
    elif kind == 'check':
        match = CHECK_NONNEG_RE.fullmatch(con.get('definition') or '')
        if not match or [match.group(1)] != cols:
            raise ReportError(f'{where}: only CHECK ((col >= 0)) is supported, '
                              f'got {con.get("definition")!r}')
        body = f'CHECK (({ident(match.group(1), where)} >= 0))'
    else:
        raise ReportError(f'{where}: unsupported constraint type {kind!r}')

    deferrable, deferred = con.get('deferrable'), con.get('initially_deferred')
    if deferrable:
        body += ' DEFERRABLE INITIALLY DEFERRED' if deferred else ' DEFERRABLE'
    elif deferred:
        raise ReportError(f'{where}: bad deferrable flags')
    return f'ALTER TABLE {ident(table, where)} ADD CONSTRAINT {name} {body};'


def not_null_check(table, con):
    """Validate a ``not_null`` constraint (PostgreSQL 18+). No SQL is made for
    it, since the column's NOT NULL already says it, but the fixture commits
    it, so every field is checked as for the other kinds."""
    where = f'{table!r} constraint {con.get("name")!r}'
    ident(con.get('name'), where)
    ident_list(con.get('columns'), where)
    _check_bools(con, ('deferrable', 'initially_deferred'), where)
    if con.get('deferrable') or con.get('initially_deferred'):
        raise ReportError(f'{where}: bad deferrable flags')
    if con.get('references') is not None:
        raise ReportError(f'{where}: only a foreign key may have references')


def index_check(table, index):
    """Validate the fields every index shares, whether or not it backs a
    constraint, and return its quoted name and column items for SQL."""
    where = f'{table!r} index {index.get("name")!r}'
    name = ident(index.get('name'), where)
    cols = index.get('columns')
    opclasses = index.get('opclasses')
    if not isinstance(cols, list) or not cols or not isinstance(opclasses, list) \
            or len(opclasses) != len(cols):
        raise ReportError(f'{where}: columns and opclasses must be equal-length lists')
    if index.get('method') != 'btree' or index.get('predicate') is not None \
            or index.get('valid') is not True:
        raise ReportError(f'{where}: only valid, non-partial btree indexes are supported')
    if any(not isinstance(index.get(k), list) or index.get(k) != [False] * len(cols)
           or not all(v is False for v in index.get(k)) for k in ('descending', 'nulls_first')):
        raise ReportError(f'{where}: only ascending, NULLS LAST indexes are supported')
    _check_bools(index, ('unique', 'primary', 'valid'), where)
    if index.get('constraint') is not None:
        ident(index.get('constraint'), where)
    items = []
    for col, opclass in zip(cols, opclasses):
        if opclass not in OPCLASSES:
            raise ReportError(f'{where}: operator class not in the allowlist: {opclass!r}')
        items.append(ident(col, where) + (f' {opclass}' if opclass else ''))
    return name, items


def index_sql(table, index):
    """Return ``CREATE INDEX`` for one index that backs no constraint."""
    name, items = index_check(table, index)
    unique = 'UNIQUE ' if index['unique'] else ''
    return f'CREATE {unique}INDEX {name} ON {ident(table, table)} USING btree ({", ".join(items)});'


def backing_index_check(table, index, constraints):
    """Validate an index that backs a primary key or unique constraint. No SQL
    is made for it (ADD CONSTRAINT creates it), so check that it is exactly
    what that ADD CONSTRAINT would create: same name and columns, unique,
    default operator classes, and ``primary`` only for a primary key."""
    index_check(table, index)
    where = f'{table!r} index {index.get("name")!r}'
    con = constraints.get(index['constraint'])
    if con is None or con.get('type') not in ('primary_key', 'unique'):
        raise ReportError(f'{where}: backs no primary key or unique constraint on this table')
    if index['name'] != index['constraint'] or index['columns'] != con.get('columns') \
            or index['unique'] is not True or index['primary'] != (con['type'] == 'primary_key') \
            or any(op is not None for op in index['opclasses']):
        raise ReportError(f'{where}: does not match the constraint it backs')


def check_version(report):
    version = (report.get('meta') or {}).get('format_version', report.get('format_version'))
    # type() is int, not isinstance(): True == 1 would pass otherwise.
    if type(version) is not int or version not in SUPPORTED_FORMAT_VERSIONS:
        raise ReportError(f'unsupported report format_version {version!r} '
                          f'(this script reads {sorted(SUPPORTED_FORMAT_VERSIONS)})')


def report_to_sql(report):
    """Return the SQL that rebuilds ``report``'s database schema and
    ``django_migrations`` rows, as one transaction.

    Example::

        >>> sql = report_to_sql(json.load(open('schema-report-test.json')))
        >>> sql.splitlines()[0]
        'BEGIN;'
    """
    check_version(report)
    database = report.get('database') or {}
    other = database.get('other') or {}
    for key in ('views', 'materialized_views', 'schemas'):
        if other.get(key):
            raise ReportError(f'the report lists {key}, which this script does not rebuild')
        if not isinstance(other.get(key, []), list):
            raise ReportError(f'database.other.{key} must be a list')
    if not isinstance(other.get('sequences', []), list):
        raise ReportError('database.other.sequences must be a list')
    tables = database.get('tables') or []
    table_names = {t.get('name') for t in tables}
    sequences = set(other.get('sequences') or [])
    for seq in sequences:
        ident(seq, 'sequence')

    # An identity column creates its own sequence, named <table>_<column>_seq
    # (a sequence that kept an old name after a table rename, or a name
    # truncated at 63 characters, breaks this inference; the round trip then
    # fails loudly), so only the others (serial-style, drawn by a nextval() default, or
    # free-standing) are created here; creating them all would make each
    # identity column's sequence come out as ..._seq1.
    identity_sequences = {
        f"{t.get('name')}_{c.get('name')}_seq"
        for t in tables for c in t.get('columns') or [] if c.get('identity')
    }
    # A serial column's sequence is AS integer; CREATE SEQUENCE defaults to
    # bigint, which the report cannot see but a replica should not differ in.
    seq_types = {}
    for t in tables:
        for c in t.get('columns') or []:
            m = NEXTVAL_RE.fullmatch(c.get('default') or '') if isinstance(c.get('default'), str) else None
            if m and c.get('type') in ('integer', 'smallint'):
                seq_types[m.group(1)] = c['type']
    out = ['BEGIN;', 'SET LOCAL search_path = public;']
    for seq in sorted(sequences - identity_sequences):
        as_type = f' AS {seq_types[seq]}' if seq in seq_types else ''
        out.append(f'CREATE SEQUENCE {ident(seq, "sequence")}{as_type};')

    owned = []
    for table in tables:
        tname = table.get('name')
        ident(tname, 'table')
        for column in table.get('columns') or []:
            # type() is int, not isinstance(): True is an int too.
            if type(column.get('position')) is not int:
                raise ReportError(f'{tname!r}.{column.get("name")!r}: position must be an integer')
        # Positions are a rank (schema_introspection), so exactly 1..n.
        positions = sorted(c['position'] for c in table.get('columns') or [])
        if positions != list(range(1, len(positions) + 1)):
            raise ReportError(f'{tname!r}: column positions must be 1..n without gaps '
                              f'or duplicates, got {positions!r}')
        columns = sorted(table.get('columns') or [], key=lambda c: c.get('position', 0))
        if not columns:
            raise ReportError(f'{tname}: no columns')
        defs = []
        for column in columns:
            sql, seq = column_sql(tname, column, sequences - identity_sequences)
            defs.append(sql)
            if seq:
                owned.append(f'ALTER SEQUENCE {ident(seq, tname)} OWNED BY '
                             f'{ident(tname, tname)}.{ident(column["name"], tname)};')
        out.append(f'CREATE TABLE {ident(tname, tname)} (\n  ' + ',\n  '.join(defs) + '\n);')
    out += owned

    # Primary keys and uniques first, so foreign keys can reference them.
    order = {'primary_key': 0, 'unique': 1, 'check': 2, 'fk': 3}
    constraints = []
    for table in tables:
        for con in table.get('constraints') or []:
            if con.get('type') == 'not_null':  # PostgreSQL 18+; the column says it already
                not_null_check(table['name'], con)
                continue
            constraints.append(
                (order.get(con.get('type'), 9), table['name'], con.get('name') or '', con))
    for _, tname, _, con in sorted(constraints, key=lambda c: c[:3]):
        out.append(constraint_sql(tname, con, table_names))

    for table in tables:
        constraints_by_name = {c.get('name'): c for c in table.get('constraints') or []}
        for index in table.get('indexes') or []:
            # A primary index always backs a constraint, so primary with no
            # constraint is refused by backing_index_check().
            if index.get('constraint') is None and index.get('primary') is False:
                if index.get('name') in constraints_by_name:
                    # PostgreSQL names a constraint's index after it, so this
                    # index would have to be the constraint's own.
                    raise ReportError(f'{table["name"]!r} index {index.get("name")!r}: '
                                      'shares its name with a constraint but backs none')
                out.append(index_sql(table['name'], index))
            else:
                backing_index_check(table['name'], index, constraints_by_name)

    for row in (report.get('migrations') or {}).get('recorded') or []:
        app, name, applied = row.get('app'), row.get('name'), row.get('applied')
        if not isinstance(app, str) or not IDENT_RE.fullmatch(app) \
                or not isinstance(name, str) or not MIGRATION_NAME_RE.fullmatch(name):
            raise ReportError(f'django_migrations: bad row {app!r} {name!r}')
        if applied is None:
            applied = STRIPPED_APPLIED
        elif not isinstance(applied, str) or not TIMESTAMP_RE.fullmatch(applied):
            raise ReportError(f'django_migrations: bad applied time for {app}.{name}')
        out.append(f"INSERT INTO django_migrations (app, name, applied) "
                   f"VALUES ('{app}', '{name}', '{applied}');")
    out.append('COMMIT;')
    return '\n'.join(out) + '\n'


def report_to_fixture(report):
    """Return the part of ``report`` a rehearsal needs, safe to commit to a
    public repo: ``format_version``, the ``database`` section, and the recorded
    migration names with their timestamps nulled. Dropped: ``meta`` (it
    describes the server, and stays out of the public repo), ``models`` and
    ``diff`` (both are recomputed from the code under test), and the on-disk
    migration listing.

    The ``database`` section is copied key by key from fixed lists
    (:data:`FIXTURE_KEYS`), and an unknown key is refused, so a key a future
    report adds is never committed without a deliberate decision.

    The SQL it produces is checked first, so a fixture is never written for a
    report this script would refuse.
    """
    report_to_sql(report)
    _check_definitions(report)
    database = _pick(report['database'], 'database')
    database['other'] = _pick(database['other'], 'other')
    database['tables'] = [
        {**_pick(t, 'table'),
         'columns': [_pick(c, 'column') for c in t['columns']],
         'constraints': [
             {**_pick(c, 'constraint'),
              'references': _pick(c['references'], 'references') if c['references'] else None}
             for c in t['constraints']],
         'indexes': [_pick(i, 'index') for i in t['indexes']]}
        for t in database['tables']
    ]
    return {
        'format_version': (report.get('meta') or {}).get(
            'format_version', report.get('format_version')),
        'database': database,
        'migrations': {'recorded': [
            {'app': row['app'], 'name': row['name'], 'applied': None}
            for row in (report.get('migrations') or {}).get('recorded') or []
        ]},
    }


def expected_definition(table, item, is_index):
    """Return the ``definition`` text PostgreSQL reports for ``item`` (a
    constraint, or an index when ``is_index``), rebuilt from its structured
    fields, which report_to_sql() has already validated.

    ``definition`` is committed to the public repo verbatim, so it must equal
    this string exactly: a tampered or unusual report cannot put free text in
    a fixture. The formats are pg_get_constraintdef() and pg_get_indexdef()
    as they appear in the reports. Those functions quote a reserved word
    (``"order"``); no report so far has one, so such a name is refused here
    until the format is extended, with a test.

    Example::

        >>> con = {'type': 'unique', 'columns': ['a', 'b'], 'deferrable': False}
        >>> expected_definition('website_thing', con, False)
        'UNIQUE (a, b)'
    """
    cols = ', '.join(item['columns'])
    if is_index:
        items = ', '.join(col + (f' {op}' if op else '')
                          for col, op in zip(item['columns'], item['opclasses']))
        unique = 'UNIQUE ' if item['unique'] else ''
        return f'CREATE {unique}INDEX {item["name"]} ON public.{table} USING btree ({items})'
    kind = item['type']
    if kind == 'primary_key':
        text = f'PRIMARY KEY ({cols})'
    elif kind == 'unique':
        text = f'UNIQUE ({cols})'
    elif kind == 'fk':
        ref = item['references']
        text = f'FOREIGN KEY ({cols}) REFERENCES {ref["table"]}({", ".join(ref["columns"])})'
    elif kind == 'check':
        text = f'CHECK (({item["columns"][0]} >= 0))'
    elif kind == 'not_null':
        text = f'NOT NULL {cols}'
    else:
        raise ReportError(f'{table!r} {item.get("name")!r}: unsupported constraint type {kind!r}')
    if item['deferrable']:
        text += ' DEFERRABLE INITIALLY DEFERRED' if item['initially_deferred'] else ' DEFERRABLE'
    return text


def _check_definitions(report):
    """Refuse a report whose constraint or index ``definition`` differs from
    the text :func:`expected_definition` rebuilds from its structured fields.
    Call it only after report_to_sql() has validated those fields."""
    for table in report['database']['tables']:
        tname = table['name']
        for items, is_index in ((table['constraints'], False), (table['indexes'], True)):
            for item in items:
                if item.get('definition') != expected_definition(tname, item, is_index):
                    raise ReportError(
                        f'{tname!r} {item.get("name")!r}: definition does not match its '
                        'structured fields, so a fixture may not commit it')


def _pick(obj, kind):
    """Return a shallow copy of ``obj`` after checking its keys are exactly
    ``FIXTURE_KEYS[kind]``."""
    if not isinstance(obj, dict) or set(obj) != set(FIXTURE_KEYS[kind]):
        extra = sorted(set(obj) - set(FIXTURE_KEYS[kind])) if isinstance(obj, dict) else obj
        raise ReportError(f'{kind}: keys differ from the fixture allowlist (extra: {extra!r})')
    return dict(obj)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('mode', choices=('sql', 'fixture'))
    parser.add_argument('report', help='a schema report JSON file (or a fixture made from one)')
    args = parser.parse_args(argv)
    try:
        with open(args.report, encoding='utf-8') as f:
            report = json.load(f)
    except ValueError as exc:  # json.JSONDecodeError, or text that is not UTF-8
        # A truncated download or a login page saved as .json is bad input.
        print(f'schema_report_to_sql: refused: not JSON: {type(exc).__name__}: {exc}',
              file=sys.stderr)
        return 2
    try:
        if args.mode == 'sql':
            sys.stdout.write(report_to_sql(report))
        else:
            json.dump(report_to_fixture(report), sys.stdout, indent=1, sort_keys=True)
            sys.stdout.write('\n')
    except (ReportError, AttributeError, TypeError, KeyError) as exc:
        # Malformed structure (a list where a dict belongs, say) is a refusal
        # too, not a traceback.
        print(f'schema_report_to_sql: refused: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
