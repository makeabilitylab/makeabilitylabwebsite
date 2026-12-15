"""
Tests for ``scripts/schema_report_to_sql.py`` and the ``dump_schema_report``
command (#1317): the pieces that rebuild a server's schema from its Schema
report so migrations can be rehearsed on a replica.

The converter reads an untrusted download and its SQL is loaded into a real
PostgreSQL server, so most tests here pin what it refuses. That the replica
is *faithful* is proven end to end by ``scripts/rehearse_schema.py`` in CI
(a step of the ``test`` job), which needs a second database and so is not a
Django test; its comparison is pinned here by ``RoundTripComparisonTests``.
"""

import contextlib
import copy
import importlib.util
import io
import json
import os
import tempfile

from django.core.management import call_command
from django.test import SimpleTestCase

from website.tests.base import DatabaseTestCase

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FIXTURE_DIR = os.path.join(REPO, 'website', 'tests', 'fixtures', 'schema')


def _load_converter():
    spec = importlib.util.spec_from_file_location(
        'schema_report_to_sql', os.path.join(REPO, 'scripts', 'schema_report_to_sql.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


converter = _load_converter()


# The keys a committed fixture may carry, per object: pinned here rather than
# read from the converter, so a key added there must be added here too.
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


def _fixtures():
    return sorted(
        os.path.join(FIXTURE_DIR, name) for name in os.listdir(FIXTURE_DIR)
        if name.endswith('.json')
    )


def _minimal_report():
    """A one-table report in the shape build_schema_report() produces."""
    return {
        'meta': {'format_version': 1, 'postgres_server_version': '99.9 (Test build)'},
        'database': {
            'other': {'materialized_views': [], 'schemas': [], 'views': [],
                      'sequences': ['website_thing_id_seq', 'website_ident_id_seq']},
            'tables': [
                {
                    'name': 'website_thing',
                    'columns': [
                        {'name': 'id', 'type': 'integer', 'nullable': False, 'position': 1,
                         'default': "nextval('website_thing_id_seq'::regclass)",
                         'identity': None, 'generated': None, 'collation': None},
                        {'name': 'count', 'type': 'integer', 'nullable': False, 'position': 2,
                         'default': '0', 'identity': None, 'generated': None, 'collation': None},
                        {'name': 'title', 'type': 'character varying(50)', 'nullable': True,
                         'position': 3, 'default': None, 'identity': None, 'generated': None,
                         'collation': None},
                    ],
                    'constraints': [
                        {'name': 'website_thing_pkey', 'type': 'primary_key', 'columns': ['id'],
                         'definition': 'PRIMARY KEY (id)', 'deferrable': False,
                         'initially_deferred': False, 'references': None},
                        {'name': 'website_thing_count_check', 'type': 'check',
                         'columns': ['count'], 'definition': 'CHECK ((count >= 0))',
                         'deferrable': False, 'initially_deferred': False, 'references': None},
                    ],
                    'indexes': [
                        {'name': 'website_thing_title_like', 'columns': ['title'],
                         'opclasses': ['varchar_pattern_ops'], 'unique': False,
                         'method': 'btree', 'predicate': None, 'valid': True,
                         'descending': [False], 'nulls_first': [False], 'constraint': None,
                         'primary': False,
                         'definition': 'CREATE INDEX website_thing_title_like ON '
                                       'public.website_thing USING btree (title varchar_pattern_ops)'},
                        {'name': 'website_thing_pkey', 'columns': ['id'], 'opclasses': [None],
                         'unique': True, 'method': 'btree', 'predicate': None, 'valid': True,
                         'descending': [False], 'nulls_first': [False],
                         'constraint': 'website_thing_pkey', 'primary': True,
                         'definition': 'CREATE UNIQUE INDEX website_thing_pkey ON '
                                       'public.website_thing USING btree (id)'},
                    ],
                },
                {
                    'name': 'website_ident',
                    'columns': [
                        {'name': 'id', 'type': 'integer', 'nullable': False, 'position': 1,
                         'default': None, 'identity': 'by default', 'generated': None,
                         'collation': None},
                    ],
                    'constraints': [],
                    'indexes': [],
                },
            ],
        },
        'migrations': {'recorded': [
            {'app': 'website', 'name': '0001_initial', 'applied': '2018-05-31T18:16:11.579919+00:00'},
        ]},
    }


class ConverterOutputTests(SimpleTestCase):

    def test_minimal_report_converts(self):
        sql = converter.report_to_sql(_minimal_report())
        self.assertTrue(sql.startswith('BEGIN;'))
        self.assertTrue(sql.rstrip().endswith('COMMIT;'))
        # A serial column's sequence is integer, as serial makes it.
        self.assertIn('CREATE SEQUENCE "website_thing_id_seq" AS integer;', sql)
        self.assertIn('ALTER SEQUENCE "website_thing_id_seq" OWNED BY "website_thing"."id";', sql)
        self.assertIn('CHECK (("count" >= 0))', sql)
        self.assertIn('USING btree ("title" varchar_pattern_ops)', sql)
        self.assertIn("VALUES ('website', '0001_initial', '2018-05-31T18:16:11.579919+00:00')", sql)

    def test_identity_sequences_are_left_to_the_identity_column(self):
        """Creating an identity column's sequence up front makes PostgreSQL
        name the column's own one ..._seq1, and the replica stops matching."""
        sql = converter.report_to_sql(_minimal_report())
        self.assertNotIn('CREATE SEQUENCE "website_ident_id_seq"', sql)
        self.assertIn('"id" integer GENERATED BY DEFAULT AS IDENTITY NOT NULL', sql)

    def test_constraint_sql_ignores_the_definition_text(self):
        report = _minimal_report()
        pk = report['database']['tables'][0]['constraints'][0]
        pk['definition'] = 'PRIMARY KEY (id); DROP TABLE x'
        sql = converter.report_to_sql(report)
        self.assertNotIn('DROP TABLE', sql)

    def test_fixture_refuses_unknown_keys(self):
        """A key a future report adds must not reach the public repo unseen."""
        for path in (('database',), ('database', 'tables', 0), ('database', 'tables', 0, 'columns', 0)):
            with self.subTest(path=path):
                report = _minimal_report()
                obj = report
                for step in path:
                    obj = obj[step]
                obj['new_key'] = 'x'
                with self.assertRaises(converter.ReportError):
                    converter.report_to_fixture(report)

    def test_fixture_refuses_definitions_with_unexpected_characters(self):
        """Definition text is committed verbatim, so it must equal the text
        rebuilt from the structured fields."""
        for where in ('constraints', 'indexes'):
            with self.subTest(where=where):
                report = _minimal_report()
                report['database']['tables'][0][where][0]['definition'] = "PRIMARY KEY (id) -- 'x'"
                with self.assertRaises(converter.ReportError):
                    converter.report_to_fixture(report)

    def test_fixture_strips_meta_models_diff_and_timestamps(self):
        report = _minimal_report()
        report['models'] = {'tables': []}
        report['diff'] = []
        fixture = converter.report_to_fixture(report)
        self.assertEqual(set(fixture), {'format_version', 'database', 'migrations'})
        self.assertEqual(fixture['format_version'], 1)
        self.assertNotIn('Test build', json.dumps(fixture))
        self.assertEqual(fixture['migrations']['recorded'][0]['applied'], None)
        # A fixture converts too, with a fixed timestamp for the stripped rows.
        self.assertIn(converter.STRIPPED_APPLIED, converter.report_to_sql(fixture))

    def test_fixture_key_allowlist_is_pinned(self):
        """A key added to the converter's allowlist reaches the public repo,
        so adding one must change this test too."""
        self.assertEqual(converter.FIXTURE_KEYS, FIXTURE_KEYS)

    def test_committed_fixtures_convert_and_carry_no_meta(self):
        """Committed fixtures must be stripped: the repo is public, and meta
        describes the server. Every object carries exactly the allowlisted keys."""
        self.assertTrue(_fixtures(), 'no schema fixtures committed')
        for path in _fixtures():
            with self.subTest(fixture=os.path.basename(path)):
                with open(path, encoding='utf-8') as f:
                    fixture = json.load(f)
                self.assertEqual(set(fixture), {'format_version', 'database', 'migrations'})
                self.assertEqual(set(fixture['migrations']), {'recorded'})
                for row in fixture['migrations']['recorded']:
                    self.assertEqual(row, {'app': row['app'], 'name': row['name'], 'applied': None})
                keys = FIXTURE_KEYS
                database = fixture['database']
                self.assertEqual(set(database), set(keys['database']))
                self.assertEqual(set(database['other']), set(keys['other']))
                for table in database['tables']:
                    self.assertEqual(set(table), set(keys['table']))
                    for kind, items in (('column', table['columns']),
                                        ('constraint', table['constraints']),
                                        ('index', table['indexes'])):
                        for item in items:
                            self.assertEqual(set(item), set(keys[kind]), msg=table['name'])
                            if kind == 'constraint' and item['references']:
                                self.assertEqual(set(item['references']), set(keys['references']))
                # Re-deriving the fixture from itself changes nothing.
                self.assertEqual(converter.report_to_fixture(fixture), fixture)


class ConverterRefusalTests(SimpleTestCase):
    """Every string from the report that could reach SQL is allowlisted."""

    def assertRefused(self, report, fragment):
        with self.assertRaises(converter.ReportError) as ctx:
            converter.report_to_sql(report)
        self.assertIn(fragment, str(ctx.exception))

    def _column(self, report, index=1):
        return report['database']['tables'][0]['columns'][index]

    def test_unknown_format_version(self):
        report = _minimal_report()
        report['meta']['format_version'] = 99
        self.assertRefused(report, 'format_version')

    def test_injected_type(self):
        report = _minimal_report()
        self._column(report)['type'] = "integer; COPY x TO PROGRAM 'id'"
        self.assertRefused(report, 'column type')

    def test_injected_default(self):
        for default in ("0; DROP TABLE x", "'a'::text", "now()",
                        "nextval('x'::regclass); DROP TABLE y"):
            with self.subTest(default=default):
                report = _minimal_report()
                self._column(report)['default'] = default
                self.assertRefused(report, 'default')

    def test_trailing_newline_and_unicode_digits(self):
        """``$`` matches before a trailing newline and ``\\d`` matches any
        Unicode digit; the patterns must use fullmatch and ASCII."""
        cases = (
            ('name', 'id\n', 'identifier'),
            ('type', 'integer\n', 'column type'),
            ('default', '0\n', 'default'),
            ('default', '\u0663', 'default'),   # ARABIC-INDIC DIGIT THREE
            ('type', 'character varying(\u0665\u0660)', 'column type'),
        )
        for key, value, fragment in cases:
            with self.subTest(key=key, value=value):
                report = _minimal_report()
                self._column(report)[key] = value
                self.assertRefused(report, fragment)

    def test_types_outside_the_allowlist(self):
        for col_type in ('bytea', 'jsonb', 'integer[]', 'numeric(5,2)'):
            with self.subTest(col_type=col_type):
                report = _minimal_report()
                self._column(report)['type'] = col_type
                self.assertRefused(report, 'column type')

    def test_malformed_structure_is_a_refusal_not_a_traceback(self):
        report = _minimal_report()
        report['database']['tables'][0] = ['not', 'a', 'table']
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
            json.dump(report, f)
        try:
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = converter.main(['sql', f.name])
        finally:
            os.remove(f.name)
        self.assertEqual(code, 2)
        self.assertIn('refused', stderr.getvalue())

    def test_default_on_an_unlisted_sequence(self):
        report = _minimal_report()
        self._column(report, 0)['default'] = "nextval('other_seq'::regclass)"
        self.assertRefused(report, 'unlisted sequence')

    def test_bad_identifiers(self):
        for name in ('Thing', 'a"b', 'a b', 'x' * 64, '', None):
            with self.subTest(name=name):
                report = _minimal_report()
                report['database']['tables'][0]['name'] = name
                self.assertRefused(report, 'identifier')

    def test_check_other_than_non_negative(self):
        report = _minimal_report()
        report['database']['tables'][0]['constraints'][1]['definition'] = \
            "CHECK ((count >= 0)) NOT VALID; DROP TABLE x"
        self.assertRefused(report, 'CHECK')

    def test_fk_to_a_table_not_in_the_report(self):
        report = _minimal_report()
        report['database']['tables'][0]['constraints'].append(
            {'name': 'website_thing_fk', 'type': 'fk', 'columns': ['count'],
             'references': {'table': 'elsewhere', 'columns': ['id']},
             'definition': '', 'deferrable': True, 'initially_deferred': True})
        self.assertRefused(report, 'not in the report')

    def test_partial_or_non_btree_index(self):
        for change in ({'predicate': '(id > 0)'}, {'method': 'hash'}, {'valid': False},
                       {'opclasses': ['gin_trgm_ops']}, {'descending': [True]}):
            with self.subTest(change=change):
                report = _minimal_report()
                report['database']['tables'][0]['indexes'][0].update(change)
                self.assertRaises(converter.ReportError, converter.report_to_sql, report)

    def test_views_are_refused(self):
        report = _minimal_report()
        report['database']['other']['views'] = ['website_view']
        self.assertRefused(report, 'views')

    def test_generated_column(self):
        report = _minimal_report()
        self._column(report)['generated'] = 'stored'
        self.assertRefused(report, 'generated')

    def test_bad_migration_row(self):
        for row in ({'app': 'website', 'name': "0001'); DROP TABLE x; --", 'applied': None},
                    {'app': 'website', 'name': '0001_initial', 'applied': "2018'); DROP"}):
            with self.subTest(row=row):
                report = _minimal_report()
                report['migrations']['recorded'] = [row]
                self.assertRefused(report, 'django_migrations')

    def test_fixture_is_not_written_for_a_refused_report(self):
        report = _minimal_report()
        self._column(report)['type'] = 'integer; x'
        with self.assertRaises(converter.ReportError):
            converter.report_to_fixture(copy.deepcopy(report))

    def test_cli_exits_2_on_refusal(self):
        report = _minimal_report()
        report['meta']['format_version'] = 99
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
            json.dump(report, f)
        try:
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = converter.main(['sql', f.name])
        finally:
            os.remove(f.name)
        self.assertEqual(code, 2)
        self.assertIn('refused', stderr.getvalue())

    def test_cli_exits_2_on_malformed_json(self):
        """A truncated download or a saved login page is bad input, not a crash."""
        for text in ('{"database": ', '<html>login</html>'):
            with self.subTest(text=text):
                with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
                    f.write(text)
                try:
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr):
                        code = converter.main(['fixture', f.name])
                finally:
                    os.remove(f.name)
                self.assertEqual(code, 2)
                self.assertIn('refused', stderr.getvalue())


class FixtureFieldValidationTests(SimpleTestCase):
    """report_to_fixture() commits the database section verbatim, so every
    field must be validated, including those report_to_sql() makes no SQL
    from (backing indexes, not_null constraints, an identity column's
    default, a non-FK constraint's references)."""

    def assertRefused(self, report, fragment=''):
        with self.assertRaises(converter.ReportError) as ctx:
            converter.report_to_fixture(report)
        self.assertIn(fragment, str(ctx.exception))

    def _table(self, report):
        return report['database']['tables'][0]

    def test_minimal_report_makes_a_fixture(self):
        fixture = converter.report_to_fixture(_minimal_report())
        self.assertEqual(converter.report_to_fixture(fixture), fixture)

    def test_backing_index_fields_are_validated(self):
        cases = (
            ({'predicate': "email = 'someone@example.com'"}, 'non-partial btree'),
            ({'method': 'hash'}, 'non-partial btree'),
            ({'valid': 'yes'}, 'non-partial btree'),
            ({'opclasses': ['varchar_pattern_ops']}, 'does not match'),
            ({'opclasses': ['anything; DROP TABLE x']}, 'operator class'),
            ({'descending': [True]}, 'ascending'),
            ({'descending': [0]}, 'ascending'),
            ({'name': 'Bad Name'}, 'identifier'),
            ({'name': 'website_thing_other'}, 'does not match'),
            ({'columns': ['count']}, 'does not match'),
            ({'columns': ['a"b']}, 'identifier'),
            ({'unique': 1}, 'true or false'),
            ({'unique': False}, 'does not match'),
            ({'primary': 1}, 'true or false'),
            ({'primary': False}, 'does not match'),
            ({'constraint': 'website_thing_count_check'}, 'backs no'),
            ({'constraint': 'website_thing_missing'}, 'backs no'),
            ({'constraint': None}, 'backs no'),
        )
        for change, fragment in cases:
            with self.subTest(change=change):
                report = _minimal_report()
                self._table(report)['indexes'][1].update(change)
                self.assertRefused(report, fragment)

    def test_plain_index_flags_are_strict_bools(self):
        for change in ({'primary': 0}, {'primary': None}, {'unique': 'true'}, {'unique': 1}):
            with self.subTest(change=change):
                report = _minimal_report()
                self._table(report)['indexes'][0].update(change)
                self.assertRefused(report, 'true or false')

    def test_not_null_constraint_fields_are_validated(self):
        good = {'name': 'website_thing_id_not_null', 'type': 'not_null', 'columns': ['id'],
                'definition': 'NOT NULL id', 'deferrable': False,
                'initially_deferred': False, 'references': None}
        report = _minimal_report()
        self._table(report)['constraints'].append(dict(good))
        converter.report_to_fixture(report)  # the valid shape is accepted
        for change in ({'name': 'Bad Name'}, {'columns': ['a b']}, {'columns': []},
                       {'deferrable': 0}, {'deferrable': True}, {'initially_deferred': 'no'},
                       {'references': {'table': 'website_thing', 'columns': ['id']}}):
            with self.subTest(change=change):
                report = _minimal_report()
                self._table(report)['constraints'].append({**good, **change})
                self.assertRefused(report)

    def test_prose_in_any_definition_is_refused(self):
        """Only the text rebuilt from the structured fields may be committed:
        a definition that passes a charset check but says anything else
        (a person's name, say) is refused, for every kind of item."""
        fk = {'name': 'website_thing_ref_fk', 'type': 'fk', 'columns': ['count'],
              'references': {'table': 'website_ident', 'columns': ['id']},
              'definition': 'FOREIGN KEY (count) REFERENCES website_ident(id) '
                            'DEFERRABLE INITIALLY DEFERRED',
              'deferrable': True, 'initially_deferred': True}
        not_null = {'name': 'website_thing_id_not_null', 'type': 'not_null', 'columns': ['id'],
                    'definition': 'NOT NULL id', 'deferrable': False,
                    'initially_deferred': False, 'references': None}
        unique = {'name': 'website_thing_title_key', 'type': 'unique', 'columns': ['title'],
                  'definition': 'UNIQUE (title)', 'deferrable': False,
                  'initially_deferred': False, 'references': None}

        def with_extras(report):
            self._table(report)['constraints'] += [dict(fk), dict(not_null), dict(unique)]
            return report

        # The real shapes are accepted, including a not-deferrable FK.
        converter.report_to_fixture(with_extras(_minimal_report()))
        report = with_extras(_minimal_report())
        report['database']['tables'][0]['constraints'][2].update(
            deferrable=False, initially_deferred=False,
            definition='FOREIGN KEY (count) REFERENCES website_ident(id)')
        converter.report_to_fixture(report)

        prose = 'any prose at all e.g. Jane Doe'
        for where, index in (('constraints', 0), ('constraints', 1), ('constraints', 2),
                             ('constraints', 3), ('constraints', 4),
                             ('indexes', 0), ('indexes', 1)):
            for text in (prose, None):
                with self.subTest(where=where, index=index, text=text):
                    report = with_extras(_minimal_report())
                    self._table(report)[where][index]['definition'] = text
                    # The check is pattern-matched earlier, by report_to_sql().
                    fragment = ('only CHECK' if (where, index) == ('constraints', 1)
                                else 'definition does not match')
                    self.assertRefused(report, fragment)
        # A deferrable FK reported without its DEFERRABLE clause is refused too.
        report = with_extras(_minimal_report())
        report['database']['tables'][0]['constraints'][2]['definition'] = \
            'FOREIGN KEY (count) REFERENCES website_ident(id)'
        self.assertRefused(report, 'definition does not match')

    def test_plain_index_named_like_a_constraint(self):
        report = _minimal_report()
        self._table(report)['indexes'][0]['name'] = 'website_thing_count_check'
        self.assertRefused(report, 'shares its name')

    def test_column_positions_are_1_to_n(self):
        for positions in ((1, 2, 4), (1, 1, 2), (0, 1, 2), (2, 3, 4)):
            with self.subTest(positions=positions):
                report = _minimal_report()
                for column, position in zip(self._table(report)['columns'], positions):
                    column['position'] = position
                self.assertRefused(report, 'positions')

    def test_identity_column_with_a_default(self):
        report = _minimal_report()
        report['database']['tables'][1]['columns'][0]['default'] = "'someone@example.com'"
        self.assertRefused(report, 'identity')

    def test_references_on_a_non_fk_constraint(self):
        for index in (0, 1):  # the primary key and the check
            with self.subTest(index=index):
                report = _minimal_report()
                self._table(report)['constraints'][index]['references'] = {
                    'table': 'website_thing', 'columns': ['id']}
                self.assertRefused(report, 'references')

    def test_constraint_flags_are_strict_bools(self):
        for change in ({'deferrable': 0}, {'deferrable': 'false'}, {'initially_deferred': None},
                       {'deferrable': True, 'initially_deferred': 'yes'}):
            with self.subTest(change=change):
                report = _minimal_report()
                self._table(report)['constraints'][0].update(change)
                self.assertRefused(report, 'true or false')

    def test_column_position_must_be_an_int(self):
        for position in ('1', True, 1.0, None):
            with self.subTest(position=position):
                report = _minimal_report()
                self._table(report)['columns'][0]['position'] = position
                self.assertRefused(report, 'position')

    def test_generated_and_collation_must_be_none(self):
        for key, value in (('generated', ''), ('collation', 0), ('collation', 'C')):
            with self.subTest(key=key, value=value):
                report = _minimal_report()
                self._table(report)['columns'][2][key] = value
                self.assertRefused(report, 'generated')

    def test_sequences_must_be_a_list_of_identifiers(self):
        for sequences in ({'website_thing_id_seq': 'someone@example.com'},
                          ['website_thing_id_seq', 'website_ident_id_seq', 'Bad Seq']):
            with self.subTest(sequences=sequences):
                report = _minimal_report()
                report['database']['other']['sequences'] = sequences
                self.assertRefused(report)

    def test_other_lists_must_be_lists(self):
        report = _minimal_report()
        report['database']['other']['views'] = {}
        self.assertRefused(report, 'views')

    def test_format_version_true_is_not_1(self):
        report = _minimal_report()
        report['meta']['format_version'] = True
        self.assertRefused(report, 'format_version')


class DumpSchemaReportCommandTests(DatabaseTestCase):

    def test_writes_the_report_to_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'report.json')
            call_command('dump_schema_report', '--output', path)
            with open(path, encoding='utf-8') as f:
                report = json.load(f)
        self.assertEqual(set(report), {'meta', 'database', 'models', 'diff', 'migrations', 'privileges'})
        # The report of a fresh test database converts, so a rehearsal can
        # always start from this server's own report.
        converter.report_to_sql(report)


def _load_rehearsal():
    spec = importlib.util.spec_from_file_location(
        'rehearse_schema', os.path.join(REPO, 'scripts', 'rehearse_schema.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RoundTripComparisonTests(SimpleTestCase):
    """The check that decides whether a replica is faithful must be able to
    fail: one changed column, constraint, index, sequence or migration name
    each makes it report a problem."""

    rehearsal = _load_rehearsal()

    def test_malformed_json_exits_2(self):
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
            f.write('{"database": ')
        try:
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = self.rehearsal.main([f.name])
        finally:
            os.remove(f.name)
        self.assertEqual(code, 2)
        self.assertIn('refused', stderr.getvalue())

    def test_identical_reports_match(self):
        self.assertEqual(self.rehearsal.compare_round_trip(_minimal_report(), _minimal_report()), [])

    def test_each_kind_of_difference_is_caught(self):
        def column(r):
            r['database']['tables'][0]['columns'][1]['nullable'] = True

        def constraint(r):
            r['database']['tables'][0]['constraints'][0]['definition'] = 'PRIMARY KEY (id) x'

        def index(r):
            r['database']['tables'][0]['indexes'][0]['name'] = 'renamed'

        def sequence(r):
            r['database']['other']['sequences'].append('extra_seq')

        def migration(r):
            r['migrations']['recorded'][0]['name'] = '0001_other'

        def table(r):
            r['database']['tables'].pop()

        for change in (column, constraint, index, sequence, migration, table):
            with self.subTest(change=change.__name__):
                replica = _minimal_report()
                change(replica)
                self.assertTrue(self.rehearsal.compare_round_trip(_minimal_report(), replica))

    def test_difference_names_the_first_item_and_keys(self):
        """A red CI run has to say which column changed, not just the table."""
        replica = _minimal_report()
        replica['database']['tables'][0]['columns'][1]['nullable'] = True
        name = replica['database']['tables'][0]['columns'][1]['name']
        problems = self.rehearsal.compare_round_trip(_minimal_report(), replica)
        self.assertEqual(len(problems), 1)
        self.assertIn(repr(name), problems[0])
        self.assertIn('keys nullable', problems[0])
