#!/usr/bin/env python3
"""
Rehearse against a replica of a server's database schema (#1317).

Builds a throwaway database from a Schema report or committed fixture (see
``scripts/schema_report_to_sql.py``), owned and loaded by a non-superuser
role, then:

1. **checks the replica is faithful**: its own report must match the fixture
   in every table, column, constraint, index and sequence, and every recorded
   migration name. A mismatch stops the run, so a rehearsal is only ever done
   on a replica that is evidence about the real server; then
2. runs each ``--run`` ``manage.py`` command line against the replica as a
   deploy would (e.g. ``migrate --noinput``) and prints the replica's diff
   from the models afterwards.

The database and role are dropped at the end (``--keep`` leaves them).

Connection: the superuser connection used to create the role and database
comes from the standard libpq variables (``PGHOST``, ``PGPORT``, ``PGUSER``,
``PGPASSWORD``, ``PGDATABASE``). Django subprocesses get ``DATABASE_HOST``/
``DATABASE_PORT`` from ``PGHOST``/``PGPORT`` and use
``makeabilitylab.settings_rehearsal``.

Usage::

    # CI or a shell with Django installed, Postgres on localhost:
    PGHOST=localhost PGUSER=admin PGPASSWORD=password PGDATABASE=makeability \\
        python scripts/rehearse_schema.py website/tests/fixtures/schema/test.json

    # Rehearse the deploy's migrate step on the -test replica:
    ... python scripts/rehearse_schema.py website/tests/fixtures/schema/test.json \\
        --run "migrate --noinput"

The database and role are named ``schema_rehearsal_<random>``, so runs
sharing a server don't collide.

Exit status: 0 on success, 1 on a mismatch or a failed step, 2 on bad input.
"""

import argparse
import json
import os
import secrets
import shlex
import subprocess
import sys
import tempfile

import psycopg2
from psycopg2 import sql as pgsql

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, 'scripts'))
import schema_report_to_sql  # noqa: E402  (a sibling script, not a package)

# One name for both the database and its owner role; set per run in main().
DB_NAME = ROLE = None


def superuser_connection():
    conn = psycopg2.connect('')  # everything from the PG* environment variables
    conn.autocommit = True
    return conn


def drop_replica(cursor):
    cursor.execute(pgsql.SQL('DROP DATABASE IF EXISTS {} WITH (FORCE)').format(
        pgsql.Identifier(DB_NAME)))
    cursor.execute(pgsql.SQL('DROP ROLE IF EXISTS {}').format(pgsql.Identifier(ROLE)))


def create_replica(cursor, password):
    """Create a non-superuser role and an empty database it owns. The role
    cannot run COPY ... PROGRAM or create untrusted functions, so a hostile
    report could do no more than make a bad schema in a throwaway database."""
    cursor.execute(pgsql.SQL(
        'CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE').format(
        pgsql.Identifier(ROLE), pgsql.Literal(password)))
    cursor.execute(pgsql.SQL('CREATE DATABASE {} OWNER {} TEMPLATE template0').format(
        pgsql.Identifier(DB_NAME), pgsql.Identifier(ROLE)))


def load_replica(replica_sql, password):
    params = {'dbname': DB_NAME, 'user': ROLE, 'password': password}
    conn = psycopg2.connect('', **params)
    conn.autocommit = True  # the SQL carries its own BEGIN/COMMIT
    try:
        with conn.cursor() as cursor:
            # The role owns the database, so (PG 15+) it may create in public.
            cursor.execute(replica_sql)
    finally:
        conn.close()


def django_env(password):
    env = dict(os.environ)
    env.update({
        'REHEARSAL_DB_NAME': DB_NAME,
        'REHEARSAL_DB_USER': ROLE,
        'REHEARSAL_DB_PASSWORD': password,
        'DATABASE_HOST': os.environ.get('PGHOST', 'localhost'),
        'DATABASE_PORT': os.environ.get('PGPORT', '5432'),
        'DJANGO_ENV': os.environ.get('DJANGO_ENV', 'DEBUG'),
    })
    return env


def manage(args, env):
    cmd = [sys.executable, 'manage.py', *args, '--settings=makeabilitylab.settings_rehearsal']
    print('$ ' + ' '.join(shlex.quote(a) for a in cmd[1:]), flush=True)
    subprocess.run(cmd, cwd=REPO, env=env, check=True)


def recorded_names(report):
    return sorted((r['app'], r['name']) for r in report['migrations']['recorded'])


def compare_round_trip(fixture, replica):
    """Return a list of human-readable differences (empty when faithful)."""
    problems = []
    want = {t['name']: t for t in fixture['database']['tables']}
    have = {t['name']: t for t in replica['database']['tables']}
    for name in sorted(set(want) | set(have)):
        if name not in have:
            problems.append(f'table {name}: missing from the replica')
        elif name not in want:
            problems.append(f'table {name}: only in the replica')
        else:
            for part in ('columns', 'constraints', 'indexes'):
                if want[name][part] != have[name][part]:
                    problems.append(f'table {name}: {part} differ{_first_difference(want[name][part], have[name][part])}')
    if fixture['database']['other'] != replica['database']['other']:
        problems.append('database.other (sequences, views, schemas) differ')
    if recorded_names(fixture) != recorded_names(replica):
        problems.append('django_migrations rows differ')
    return problems


def _first_difference(want, have):
    """Name the first differing item and its differing keys (structure only,
    so safe in a public CI log), e.g. `` (first: 'title', keys type)``."""
    by_name = lambda items: {i.get('name'): i for i in items}
    w, h = by_name(want), by_name(have)
    for name in sorted(set(w) | set(h), key=str):
        if name not in h:
            return f' (first: {name!r} missing from the replica)'
        if name not in w:
            return f' (first: {name!r} only in the replica)'
        if w[name] != h[name]:
            keys = sorted(k for k in set(w[name]) | set(h[name]) if w[name].get(k) != h[name].get(k))
            return f' (first: {name!r}, keys {", ".join(keys)})'
    return ''


def diff_summary(diff):
    """``[(table, kind, columns)]`` for a report's diff, comparable across runs."""
    return sorted((e['table'] or '', e['kind'], tuple(e['columns'])) for e in diff)


def dump_report(env):
    """Run ``dump_schema_report`` against the replica and return the report."""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'report.json')
        manage(['dump_schema_report', '--indent', '0', '--output', path], env)
        with open(path, encoding='utf-8') as f:
            return json.load(f)


def main(argv=None):
    global DB_NAME, ROLE
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('fixture', help='schema report JSON or a fixture made from one')
    parser.add_argument('--run', action='append', default=[], metavar='"CMD ARGS"',
                        help='a manage.py command line to run against the replica (repeatable)')
    parser.add_argument('--keep', action='store_true', help='leave the database and role behind')
    args = parser.parse_args(argv)

    try:
        with open(args.fixture, encoding='utf-8') as f:
            fixture = json.load(f)
    except ValueError as exc:  # json.JSONDecodeError, or text that is not UTF-8
        print(f'refused: not JSON: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 2
    try:
        replica_sql = schema_report_to_sql.report_to_sql(fixture)
    except (schema_report_to_sql.ReportError, AttributeError, TypeError, KeyError) as exc:
        print(f'refused: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 2

    DB_NAME = ROLE = f'schema_rehearsal_{secrets.token_hex(4)}'
    password = secrets.token_urlsafe(24)
    admin = superuser_connection()
    try:
        with admin.cursor() as cursor:
            create_replica(cursor, password)
        load_replica(replica_sql, password)
        env = django_env(password)
        print(f'Loaded the replica of {args.fixture} into {DB_NAME}.')

        replica_report = dump_report(env)
        problems = compare_round_trip(fixture, replica_report)
        for problem in problems:
            print(f'MISMATCH: {problem}', file=sys.stderr)
        if problems:
            print('Round trip: FAILED; the replica is not faithful, so nothing was run on it.')
            return 1
        print('Round trip: replica matches the fixture')

        try:
            for line in args.run:
                manage(shlex.split(line), env)
        except subprocess.CalledProcessError as exc:
            print(f'FAILED: step exited {exc.returncode}', file=sys.stderr)
            return 1

        # With no steps run, the replica is unchanged: reuse the first dump.
        after = dump_report(env) if args.run else replica_report
        summary = diff_summary(after['diff'])
        label = 'after the run' if args.run else 'as loaded'
        print(f'Diff from the models {label}: {len(summary)} entries')
        for table, kind, columns in summary:
            print(f'  {kind:20} {table} {", ".join(columns)}')
        return 0
    finally:
        if not args.keep:
            with admin.cursor() as cursor:
                drop_replica(cursor)
        else:
            print(f'Kept database and role {DB_NAME}. The role\'s password was random and is '
                  'not shown, so connect to the kept database as the superuser.')
        admin.close()


if __name__ == '__main__':
    sys.exit(main())
