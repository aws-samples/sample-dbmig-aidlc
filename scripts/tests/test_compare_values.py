"""Value-level reconciliation in ``dbmig compare`` (issue #3).

Row counts alone report "match" when a value changed in transit and the count did
not. These tests pin down the value check: a changed value is reported with its key
and column, engine-representation differences are normalised, NULL vs '' and
tables without a usable key are reported rather than passed, partitions bound the
work, rules change how a column is compared, and the gate counts a value mismatch.

The fake engines evaluate the partition specs (``range`` / ``between`` / ``keys``)
in Python, so the planner and runner are exercised without a database.
"""
from __future__ import annotations

import datetime as dt
import sys
from decimal import Decimal

import pytest
import yaml

from dbmig import gates, reconcile_values as rv, value_check as vc, value_rules as vr
from dbmig.commands import compare
from dbmig.engines.base import SourceEngine, build_value_select, key_predicate, Binds
from dbmig.project import load

COLS = [("ID", "NUMBER"), ("NAME", "VARCHAR2"), ("PRICE", "NUMBER"), ("CODE", "CHAR")]


def _cmp(src, tgt, **kw):
    kw.setdefault("columns", [c for c, _ in COLS])
    kw.setdefault("key_idx", [0])
    kw.setdefault("orderable", True)
    kw.setdefault("fixed_char", [rv.is_fixed_char(t) for _, t in COLS])
    return rv.compare_rows(src, tgt, **kw)


# ---- pure comparison ---------------------------------------------------------

def test_identical_rows_match():
    rows = [(1, "Arcadia Books", Decimal("10.50"), "AB"), (2, "Astral", Decimal("3"), "AS")]
    r = _cmp(rows, list(rows))
    assert r["status"] == rv.MATCH and r["rows_compared"] == 2 and r["strategy"] == "merge"


def test_changed_value_with_equal_count_is_a_mismatch_naming_key_and_column():
    src = [(1, "Arcadia Books", Decimal("10.50"), "AB"), (2, "Astral", Decimal("3"), "AS")]
    tgt = [(1, "Arcadia Bookz", Decimal("10.50"), "AB"), (2, "Astral", Decimal("3"), "AS")]
    r = _cmp(src, tgt)
    assert r["status"] == rv.MISMATCH and r["mismatched_rows"] == 1
    assert r["first"]["key"] == [1] and r["first"]["column"] == "NAME"
    assert r["first"]["kind"] == "value"


def test_representation_differences_are_normalised():
    src = [(Decimal("1"), "A", Decimal("10.50"), "AB  ")]
    tgt = [(1, "A", Decimal("10.5"), "AB")]
    assert _cmp(src, tgt)["status"] == rv.MATCH


def test_date_matches_midnight_timestamp_and_bytes_compare_by_content():
    cols = ["ID", "D", "B"]
    src = [(1, dt.date(2026, 1, 2), b"\x00\x01")]
    tgt = [(1, dt.datetime(2026, 1, 2, 0, 0), memoryview(b"\x00\x01"))]
    assert rv.compare_rows(src, tgt, columns=cols, key_idx=[0], orderable=True)["status"] == rv.MATCH
    tgt_bad = [(1, dt.datetime(2026, 1, 2, 0, 0), b"\x00\x02")]
    r = rv.compare_rows(src, tgt_bad, columns=cols, key_idx=[0], orderable=True)
    assert r["status"] == rv.MISMATCH and r["first"]["column"] == "B"


def test_float_within_tolerance_matches_and_outside_does_not():
    cols = ["ID", "F"]
    ok = rv.compare_rows([(1, 0.1 + 0.2)], [(1, 0.3)], columns=cols, key_idx=[0],
                         orderable=True, tol=1e-9)
    bad = rv.compare_rows([(1, 0.3)], [(1, 0.31)], columns=cols, key_idx=[0],
                          orderable=True, tol=1e-9)
    assert ok["status"] == rv.MATCH and bad["status"] == rv.MISMATCH


def test_null_vs_empty_string_is_reported_not_normalised():
    r = _cmp([(1, None, Decimal("1"), "AB")], [(1, "", Decimal("1"), "AB")])
    assert r["status"] == rv.MISMATCH
    assert r["first"]["kind"] == "empty_string_vs_null" and r["first"]["column"] == "NAME"


def test_large_integers_are_compared_exactly():
    r = rv.compare_rows([(1, 12345678901234567)], [(1, 12345678901234568)],
                        columns=["ID", "V"], key_idx=[0], orderable=True)
    assert r["status"] == rv.MISMATCH


def test_missing_and_extra_keys():
    src = [(1, "a", None, None), (2, "b", None, None)]
    tgt = [(2, "b", None, None), (3, "c", None, None)]
    r = _cmp(src, tgt)
    assert r["status"] == rv.MISMATCH and r["mismatched_rows"] == 2
    assert r["first"] == {"key": [1], "column": None, "kind": "missing_in_target"}


def test_no_primary_key_is_skipped_never_passed():
    r = _cmp([(1, "a", None, None)], [(1, "a", None, None)], key_idx=[])
    assert r["status"] == rv.SKIPPED and r["reason"] == "no primary key"


def test_text_key_map_is_independent_of_target_order():
    src = [("A", 1), ("b", 2), ("B", 3)]           # Oracle binary order
    tgt = [("A", 1), ("B", 3), ("b", 2)]           # a collation-ordered target
    r = rv.compare_rows(src, tgt, columns=["S", "V"], key_idx=[0], orderable=False)
    assert r["status"] == rv.MATCH and r["strategy"] == "map"


def test_fixed_char_key_padding_is_ignored_when_matching_keys():
    r = rv.compare_rows([("AB  ", 1)], [("AB", 1)], columns=["CODE", "V"], key_idx=[0],
                        orderable=False, fixed_char=[True, False])
    assert r["status"] == rv.MATCH


def test_nan_equals_nan():
    r = rv.compare_rows([(1, float("nan"))], [(1, float("nan"))], columns=["ID", "F"],
                        key_idx=[0], orderable=True)
    assert r["status"] == rv.MATCH


@pytest.mark.parametrize("types,expected", [
    (["NUMBER"], True), (["bigint"], True), (["DATE"], True),
    (["TIMESTAMP(6) WITH TIME ZONE"], True), (["NUMBER", "DATE"], True),
    (["VARCHAR2"], False), (["NUMBER", "VARCHAR2"], False), ([], False)])
def test_orderable_key_types(types, expected):
    assert rv.is_orderable_key(types) is expected


def test_json_dict_from_driver_matches_source_text():
    r = rv.compare_rows([(1, '{"b": [1, 2.50], "a": "x"}')], [(1, {"a": "x", "b": [1, 2.5]})],
                        columns=["ID", "DOC"], key_idx=[0], orderable=True,
                        json_cols=[False, True])
    assert r["status"] == rv.MATCH, r


def test_json_text_formatting_differences_match_on_a_json_column():
    src = [(1, '{"a":1,"b":{"c":null}}')]
    ok = rv.compare_rows(src, [(1, '{"b": {"c": null}, "a": 1}')], columns=["ID", "DOC"],
                         key_idx=[0], orderable=True, json_cols=[False, True])
    bad = rv.compare_rows(src, [(1, '{"a": 2, "b": {"c": null}}')], columns=["ID", "DOC"],
                          key_idx=[0], orderable=True, json_cols=[False, True])
    assert ok["status"] == rv.MATCH
    assert bad["status"] == rv.MISMATCH and bad["first"]["column"] == "DOC"


def test_redact_keeps_key_column_and_kind_only():
    r = _cmp([(1, "secret", None, None)], [(1, "other", None, None)], redact=True)
    assert r["first"] == {"key": [1], "column": "NAME", "kind": "value"}


@pytest.mark.parametrize("opts,a,b,equal", [
    (rv.ColumnOpts(numeric_scale=2), Decimal("1.234"), Decimal("1.23"), True),
    (rv.ColumnOpts(numeric_scale=2), Decimal("1.236"), Decimal("1.23"), False),
    (rv.ColumnOpts(timestamp_precision=6), dt.datetime(2026, 1, 1, 0, 0, 0, 123456),
     dt.datetime(2026, 1, 1, 0, 0, 0, 123456), True),
    (rv.ColumnOpts(timestamp_precision=3), dt.datetime(2026, 1, 1, 0, 0, 0, 123456),
     dt.datetime(2026, 1, 1, 0, 0, 0, 123999), True),
    (rv.ColumnOpts(trim=True), " a ", "a", True),
    (rv.ColumnOpts(case_insensitive=True), "ABC", "abc", True),
    (rv.ColumnOpts(empty_string_as_null=True), None, "", True),
    (rv.ColumnOpts(ignore=True), "x", "y", True),
    (rv.ColumnOpts(tolerance=0.01), Decimal("1.000"), Decimal("1.005"), True),
    (rv.ColumnOpts(lob_prefix=3), "abcdef", "abcxyz", True),
])
def test_comparators(opts, a, b, equal):
    na, nb = rv.normalise(a, opts=opts), rv.normalise(b, opts=opts)
    assert (rv.compare_values(na, nb, 1e-9, opts) is None) is equal


# ---- rules -----------------------------------------------------------------------

def test_rules_parse_and_most_specific_match_wins():
    rules = vr.parse_rules({"rules": [
        {"id": "all-amounts", "match": {"table": "%", "column": "AMOUNT"},
         "compare": {"numeric_scale": 2}},
        {"id": "orders-amount", "match": {"table": "ORDERS", "column": "AMOUNT"},
         "compare": {"numeric_scale": 0}},
        {"id": "ts", "match": {"table": "ORDERS", "column": "CREATED_AT"},
         "source": "to_char(cast(${column} as timestamp(6)), 'YYYY-MM-DD HH24:MI:SS.FF6')",
         "target": "date_format(${column}, '%Y-%m-%d %H:%i:%s.%f')"},
        {"id": "skip-sync", "match": {"column": "LAST_SYNC%"}, "compare": "ignore"},
    ]})
    assert vr.rule_for(rules, "ORDERS", "amount").id == "orders-amount"
    assert vr.rule_for(rules, "ITEMS", "AMOUNT").id == "all-amounts"
    assert vr.rule_for(rules, "ITEMS", "LAST_SYNC_TS").ignore
    assert vr.rule_for(rules, "ITEMS", "NAME") is None
    o = vr.apply_rule(rv.ColumnOpts(), vr.rule_for(rules, "ORDERS", "CREATED_AT"))
    assert o.as_text and o.rule == "ts"


@pytest.mark.parametrize("bad,msg", [
    ({"rules": [{"match": {"column": "A"}, "compare": "ignore"}]}, "'id' is required"),
    ({"rules": [{"id": "x", "match": {"column": "A"}, "source": "upper(${column})"}]},
     "both 'source' and 'target'"),
    ({"rules": [{"id": "x", "match": {"column": "A"}, "source": "${column}; drop table t",
                 "target": "${column}"}]}, "single expression"),
    ({"rules": [{"id": "x", "match": {"column": "A"},
                 "source": "(select 1 into t from dual) || ${column}",
                 "target": "${column}"}]}, "'into' is not allowed"),
    ({"rules": [{"id": "x", "match": {"column": "A"}, "source": "upper(c)",
                 "target": "upper(c)"}]}, "${column}"),
    ({"rules": [{"id": "x", "match": {"column": "A"}, "compare": {"rounding": 2}}]},
     "unknown comparator"),
    ({"rules": [{"id": "x", "match": {"column": "A"},
                 "compare": {"timestamp_precision": 9}}]}, "0..6"),
    ({"rules": [{"id": "x", "match": {"table": "T"}, "compare": "ignore"}]}, "match.column"),
])
def test_bad_rules_are_rejected(bad, msg):
    with pytest.raises(vr.RuleError) as e:
        vr.parse_rules(bad)
    assert msg in str(e.value)


def test_keywords_inside_string_literals_are_allowed():
    expr = vr.check_expression("to_char(${column}, 'CREATE INTO DELETE')", "t")
    assert "CREATE" in expr


def test_proposals_for_known_patterns():
    p = vr.propose("T", "TS", "value", "2026-01-01 00:00:00.123456789",
                   "2026-01-01 00:00:00.123457", "TIMESTAMP(9)")
    assert p["compare"] == {"timestamp_precision": 6}
    p = vr.propose("T", "D", "value", "2026-01-01 00:00:00", "2026-01-01 00:00:00.5", "DATE")
    assert p["compare"] == {"timestamp_precision": 0}
    assert vr.propose("T", "N", "value", "1.234", "1.23", "NUMBER")["compare"] == {"numeric_scale": 2}
    assert vr.propose("T", "S", "empty_string_vs_null", None, "", "VARCHAR2")["compare"] == \
        {"empty_string_as_null": True}
    assert vr.propose("T", "S", "value", "abc", "xyz", "VARCHAR2") is None


# ---- SQL builders ----------------------------------------------------------------------

def test_key_predicates():
    b = Binds("format")
    assert key_predicate(['"id"'], ("range", 1, 10), b) == '"id" >= %s AND "id" < %s'
    assert b.params == (1, 10)
    b = Binds("named")
    s = key_predicate(['"A"', '"B"'], ("between", ("x", 1), ("y", 2)), b)
    assert s == ('(("A" > :p0) OR ("A" = :p1 AND "B" > :p2)) AND NOT '
                 '(("A" > :p3) OR ("A" = :p4 AND "B" > :p5))')
    assert b.params == {"p0": "x", "p1": "x", "p2": 1, "p3": "y", "p4": "y", "p5": 2}
    b = Binds("format")
    assert key_predicate(['"a"', '"b"'], ("keys", [(1, 2), (3, 4)]), b) == \
        '("a", "b") IN ((%s, %s), (%s, %s))'
    b = Binds("pyformat")
    assert key_predicate(["[a]", "[b]"], ("keys", [(1, 2)]), b, row_in=False) == \
        "(([a] = %(p0)s AND [b] = %(p1)s))"


def test_value_select_per_engine():
    from dbmig.engines.mysql import MySQLEngine
    from dbmig.engines.oracle import OracleEngine
    from dbmig.engines.postgresql import PostgreSQLEngine
    from dbmig.engines.sqlserver import SQLServerEngine
    typed = [("ID", "NUMBER"), ("NAME", "VARCHAR2")]
    sql, p = OracleEngine.value_select(None, "DEMO", "PUBLISHERS", typed, ["ID"], ("range", 1, 5))
    assert sql == ('SELECT "ID", "NAME" FROM DEMO.PUBLISHERS WHERE "ID" >= :p0 AND "ID" < :p1 '
                   'ORDER BY "ID"') and p == {"p0": 1, "p1": 5}
    sql, _ = OracleEngine.value_select(None, "DEMO", "PUBLISHERS", typed, ["ID"], limit=5)
    assert sql.startswith("SELECT * FROM (SELECT") and sql.endswith("WHERE ROWNUM <= 5")
    sql, p = SQLServerEngine.value_select(None, "dbo", "T", [("id", "int"), ("n", "nvarchar")],
                                          ["id"], ("keys", [(7,)]), limit=3)
    assert sql.startswith("SELECT TOP 3 ") and "WHERE [id] IN (%(p0)s)" in sql and p == {"p0": 7}
    sql, p = PostgreSQLEngine.value_select(None, "demo", "t", ["id", "ts"], ["id"],
                                           ("range", 1, 2),
                                           exprs={"ts": "to_char(${column}, 'YYYY%')"})
    assert '(to_char("ts", \'YYYY%%\')) AS "ts"' in sql and p == (1, 2)
    sql, p = MySQLEngine.value_select(None, "demo", "t", ["id", "ts"], ["id"],
                                      exprs={"ts": "date_format(${column}, '%Y')"})
    assert "(date_format(`ts`, '%Y')) AS `ts`" in sql and p is None   # nothing bound: % kept
    with pytest.raises(ValueError):
        OracleEngine.value_select(None, "DEMO", "T; DROP", typed, ["ID"])
    assert OracleEngine.key_scan_sql(None, "DEMO", "T", ["A", "B"]) == \
        'SELECT "A", "B" FROM DEMO.T ORDER BY "A", "B"'


# ---- fakes ---------------------------------------------------------------------------

def _match(row_key, spec, norm=False):
    if spec is None:
        return True
    kind = spec[0]
    if kind == "range":
        return spec[1] <= row_key[0] < spec[2]
    if kind == "between":
        return ((spec[1] is None or row_key > tuple(spec[1]))
                and (spec[2] is None or row_key <= tuple(spec[2])))
    if kind == "keys":
        if norm:
            nk = tuple(rv.normalise(v) for v in row_key)
            return any(nk == tuple(rv.normalise(v) for v in k) for k in spec[1])
        return row_key in [tuple(k) for k in spec[1]]
    raise AssertionError(spec)


class _FakeSource:
    _adaptive_chunk_step = SourceEngine._adaptive_chunk_step

    def __init__(self, tables):
        self.tables = tables
        self.reads = []

    def list_tables(self, schema, only=None):
        return [t for t in self.tables if not only or t in only]

    def count_rows(self, schema, table):
        return len(self.tables[table]["rows"])

    def data_columns(self, schema, table):
        virt = set(self.tables[table].get("virtual", []))
        return [c for c in self.tables[table]["cols"] if c[0] not in virt]

    def table_columns(self, schema, table):
        return self.tables[table]["cols"]

    def primary_key_columns(self, schema, table):
        return self.tables[table]["pk"]

    def unique_key_columns(self, schema, table):
        return self.tables[table].get("uk", [])

    def _keys(self, t):
        names = [c for c, _ in t["cols"]]
        return [names.index(k) for k in (t["pk"] or t.get("uk", []))]

    def numeric_pk_bounds(self, schema, table, pk):
        t = self.tables[table]
        vals = [r[self._keys(t)[0]] for r in t["rows"]]
        return (int(min(vals)), int(max(vals))) if vals else None

    def key_scan_sql(self, schema, table, keys):
        return ("scan", table)

    def value_select(self, schema, table, typed, keys, spec=None, limit=None, exprs=None):
        return ("src", table, spec, limit, exprs or {}), None

    def _rows(self, table, spec, limit, exprs, norm=False):
        t = self.tables[table]
        idx = self._keys(t)
        rows = [r for r in t["rows"] if _match(tuple(r[i] for i in idx), spec, norm)]
        rows.sort(key=lambda r: tuple(r[i] for i in idx))
        if exprs:
            names = [c.upper() for c, _ in t["cols"]]
            fx = t.get("expr_funcs", {})

            def apply(i, v):
                e = exprs.get(names[i])
                return fx[e](v) if e in fx else v
            rows = [tuple(apply(i, v) for i, v in enumerate(r)) for r in rows]
        return rows[:limit] if limit else rows

    def fetch_iter(self, sql, params=None):
        if sql[0] == "scan":
            t = self.tables[sql[1]]
            idx = self._keys(t)
            return iter(sorted(tuple(r[i] for i in idx) for r in t["rows"]))
        _, table, spec, limit, exprs = sql
        self.reads.append((table, spec, limit))
        return iter(self._rows(table, spec, limit, exprs))

    def rollback(self):
        self.rolled_back = True

    def close(self):
        pass


class _FakeTarget(_FakeSource):
    def get_row_count(self, schema, table):
        return len(self.tables[table.upper()]["rows"])

    def target_columns(self, schema, table):
        return [c.lower() for c, _ in self.tables[table.upper()]["cols"]]

    def column_data_types(self, schema, table):
        return self.tables[table.upper()].get("ttypes", {})

    def value_select(self, schema, table, cols, keys, spec=None, limit=None, exprs=None):
        return ("tgt", table.upper(), spec, limit, {k.upper(): v for k, v in (exprs or {}).items()}), None

    def fetch_iter(self, sql, params=None):
        _, table, spec, limit, exprs = sql
        self.reads.append((table, spec, limit))
        return iter(self._rows(table, spec, limit, exprs, norm=True))

    def set_read_only(self):
        self.read_only = True


PUB = [("ID", "NUMBER"), ("NAME", "VARCHAR2")]


def _tables(name="Arcadia Books"):
    return {"PUBLISHERS": {"cols": PUB, "pk": ["ID"],
                           "rows": [(2, "Astral Publishing"), (1, name)]},
            "LOGS": {"cols": [("SERIES", "VARCHAR2"), ("V", "NUMBER")],
                     "pk": ["SERIES"], "rows": [("b", 1), ("A", 2)]}}


@pytest.fixture()
def run_compare(tmp_path, monkeypatch):
    mig = tmp_path / "migrations"
    monkeypatch.setenv("DBMIG_MIGRATIONS_DIR", str(mig))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    holder = {}

    def _run(src_tables, tgt_tables, *, testing=None, values=None, target_cls=None,
             rules=None, redact=False, partition_size=None, code=0):
        cfg = tmp_path / "migration-config.yaml"
        t = dict(testing or {})
        eq = dict(t.get("equivalence") or {})
        eq.setdefault("values", {})
        eq["values"] = dict({"workers": 1}, **eq["values"])
        t["equivalence"] = eq
        cfg.write_text(yaml.safe_dump({"project": "p1", "testing": t}))
        monkeypatch.setenv("MIGRATION_CONFIG", str(cfg))
        vdir = mig / "p1" / "03-validation"
        vdir.mkdir(parents=True, exist_ok=True)
        rp = vdir / "value-rules-APP.yaml"
        if rules is not None:
            rp.write_text(yaml.safe_dump({"rules": rules}))
        elif rp.exists():
            rp.unlink()
        src = _FakeSource(src_tables)
        tgt = (target_cls or _FakeTarget)(tgt_tables)
        holder.update(src=src, tgt=tgt)
        monkeypatch.setattr(compare, "load_pair", lambda: {"source": {}, "target": {}})
        monkeypatch.setattr(compare.engines, "get_source_engine", lambda pair: src)
        monkeypatch.setattr(compare.engines, "get_target_engine", lambda pair: tgt)

        class A:
            schema, project, tables, target_schema, mode = "APP", "p1", None, None, None
        A.values, A.redact, A.partition_size, A.workers = values, redact, partition_size, None
        assert compare.run(A()) == code
        if code:
            return None
        rep = vdir / "reconcile_report-APP.yaml"
        return {r["table"]: r for r in yaml.safe_load(rep.read_text())["results"]}

    _run.engines = holder
    return _run


ON = {"equivalence": {"column_checksums": "full"}}


def test_compare_reports_changed_value_as_mismatch(run_compare, tmp_path):
    res = run_compare(_tables(), _tables("Arcadia Bookz"), testing=ON)
    pub = res["PUBLISHERS"]
    assert pub["status"] == "mismatch" and pub["source_rows"] == pub["target_rows"] == 2
    assert pub["values"]["first"]["key"] == [1] and pub["values"]["first"]["column"] == "NAME"
    assert pub["values"]["strategy"] == "range" and "records" not in pub["values"]
    assert res["LOGS"]["status"] == "match" and res["LOGS"]["values"]["strategy"] == "keyset"
    details = yaml.safe_load((tmp_path / "migrations/p1/03-validation/value-mismatches-APP.yaml")
                             .read_text())
    assert details["tables"]["PUBLISHERS"][0]["source"] == "Arcadia Books"
    assert details["tables"]["PUBLISHERS"][0]["target"] == "Arcadia Bookz"


def test_compare_matches_identical_data_and_records_sql(run_compare, tmp_path):
    res = run_compare(_tables(), _tables(), testing=ON)
    assert all(r["status"] == "match" for r in res.values())
    assert res["PUBLISHERS"]["values"]["rows_compared"] == 2
    sql = tmp_path / "migrations/p1/03-validation/value-checks/APP/PUBLISHERS.sql"
    text = sql.read_text()
    assert "strategy: range (primary key: ID)" in text and "-- SOURCE" in text
    assert not (tmp_path / "migrations/p1/03-validation/value-mismatches-APP.yaml").exists()


def test_compare_defaults_to_auto_when_setting_absent(run_compare):
    res = run_compare(_tables(), _tables("Arcadia Bookz"))
    v = res["PUBLISHERS"]["values"]
    assert res["PUBLISHERS"]["status"] == "mismatch"
    assert v["auto"] is True and v["checked"] == "full"


def test_values_flag_overrides_config(run_compare):
    assert run_compare(_tables(), _tables("Arcadia Bookz"), values="full")["PUBLISHERS"]["status"] \
        == "mismatch"
    res = run_compare(_tables(), _tables("Arcadia Bookz"), testing=ON, values="off")
    assert res["PUBLISHERS"]["status"] == "match" and "values" not in res["PUBLISHERS"]


def _big(n, change=None, name="n"):
    rows = [(i, f"{name}{i}") for i in range(1, n + 1)]
    if change:
        rows = [(i, "changed" if i == change else v) for i, v in rows]
    return {"PUBLISHERS": {"cols": PUB, "pk": ["ID"], "rows": rows}}


def test_range_partitions_bound_each_read(run_compare):
    res = run_compare(_big(95), _big(95, change=57), testing=ON, partition_size=10)
    v = res["PUBLISHERS"]["values"]
    assert v["partitions"] == 10 and v["partitions_checked"] == 10
    assert v["status"] == "mismatch" and v["first"]["key"] == [57] and v["mismatched_rows"] == 1
    reads = [spec for _, spec, _ in run_compare.engines["src"].reads]
    ranges = [s for s in reads if s[0] == "range"]
    assert len(ranges) == 10 and all(s[2] - s[1] <= 10 for s in ranges)
    assert [s[0] for s in reads if s[0] != "range"] == ["keys"]      # the retry re-read


def test_keyset_partitions_read_target_by_source_keys(run_compare):
    rows = [(f"k{i:03d}", i) for i in range(1, 46)]
    tabs = {"LOGS": {"cols": [("SERIES", "VARCHAR2"), ("V", "NUMBER")], "pk": ["SERIES"],
                     "rows": rows}}
    bad = {"LOGS": dict(tabs["LOGS"], rows=[(k, 99 if k == "k030" else v) for k, v in rows])}
    res = run_compare(tabs, bad, testing=ON, partition_size=10)
    v = res["LOGS"]["values"]
    assert v["strategy"] == "keyset" and v["partitions"] == 5
    assert v["first"]["key"] == ["k030"] and v["mismatched_rows"] == 1
    tgt_reads = run_compare.engines["tgt"].reads
    assert tgt_reads and all(spec[0] == "keys" for _, spec, _ in tgt_reads)


def test_composite_key_uses_keyset(run_compare):
    cols = [("A", "VARCHAR2"), ("B", "NUMBER"), ("V", "VARCHAR2")]
    rows = [(a, b, f"{a}{b}") for a in ("x", "y") for b in range(1, 8)]
    tabs = {"T": {"cols": cols, "pk": ["A", "B"], "rows": rows}}
    bad = {"T": dict(tabs["T"], rows=[r if r[:2] != ("y", 3) else ("y", 3, "zzz") for r in rows])}
    v = run_compare(tabs, bad, testing=ON, partition_size=4)["T"]["values"]
    assert v["strategy"] == "keyset" and v["first"]["key"] == ["y", 3]


def test_missing_target_row_with_equal_counts_is_found(run_compare):
    src = _big(30)
    tgt = _big(30)
    tgt["PUBLISHERS"]["rows"] = [r for r in tgt["PUBLISHERS"]["rows"] if r[0] != 12] + [(99, "x")]
    v = run_compare(src, tgt, testing=ON, partition_size=10)["PUBLISHERS"]["values"]
    kinds = {r for r in [v["first"]["kind"]]}
    assert v["status"] == "mismatch" and "missing_in_target" in kinds
    # The extra target row (key 99) lies outside the source key range, so it is not
    # read; with equal counts it must exist and is counted.
    assert v["extra_in_target_not_located"] == 1 and v["mismatched_rows"] == 2


def test_sample_spreads_partitions_across_the_key_range(run_compare):
    res = run_compare(_big(1000), _big(1000), testing={"sample_rows_per_table": 50,
                                                       **ON}, values="sample", partition_size=100)
    v = res["PUBLISHERS"]["values"]
    assert v["checked"] == "sample" and v["partitions"] == 10 and v["partitions_checked"] == 10
    assert v["rows_compared"] == 50
    reads = [s for _, s, _ in run_compare.engines["src"].reads]
    assert reads[0][1] == 1 and reads[-1][1] >= 900          # first and last partitions


def test_auto_samples_tables_above_the_limit(run_compare):
    testing = {"sample_rows_per_table": 5,
               "equivalence": {"column_checksums": "auto", "values": {"auto_full_max_rows": 10}}}
    v = run_compare(_big(20), _big(20), testing=testing)["PUBLISHERS"]["values"]
    assert v["checked"] == "sample" and v["auto"] is True
    testing["equivalence"]["values"]["auto_full_max_rows"] = 20
    assert run_compare(_big(20), _big(20), testing=testing)["PUBLISHERS"]["values"]["checked"] \
        == "full"


def test_table_failure_limit_suspends_the_table(run_compare):
    src = _big(100)
    tgt = _big(100, name="m")                      # every row differs
    testing = {"equivalence": {"column_checksums": "full", "values": {"table_failure_max": 15}}}
    v = run_compare(src, tgt, testing=testing, partition_size=10)["PUBLISHERS"]["values"]
    assert v["suspended"] is True and v["partitions_checked"] < 10


def test_run_failure_limit_stops_value_checking(run_compare):
    tabs = {"A": _big(50)["PUBLISHERS"], "B": _big(50)["PUBLISHERS"]}
    bad = {"A": _big(50, name="m")["PUBLISHERS"], "B": _big(50, name="m")["PUBLISHERS"]}
    testing = {"equivalence": {"column_checksums": "full", "values": {"failure_max": 20}}}
    res = run_compare(tabs, bad, testing=testing, partition_size=10)
    assert any(r["values"].get("suspended") for r in res.values())


class _FlakyTarget(_FakeTarget):
    """The first read of a key range returns a stale value; a re-read is correct."""
    def __init__(self, tables):
        super().__init__(tables)
        self.n = 0

    def fetch_iter(self, sql, params=None):
        self.n += 1
        rows = list(super().fetch_iter(sql, params))
        if self.n == 1:
            rows = [(i, "stale") if i == 1 else (i, v) for i, v in rows]
        return iter(rows)


def test_retry_drops_differences_that_go_away(run_compare):
    v = run_compare(_tables(), _tables(), testing=ON, target_cls=_FlakyTarget)["PUBLISHERS"]["values"]
    assert v["status"] == "match" and v["retried"] == 1 and v["resolved_on_retry"] == 1


def test_unique_key_is_used_when_there_is_no_primary_key(run_compare):
    t = {"T": {"cols": [("CODE", "VARCHAR2"), ("V", "NUMBER")], "pk": [], "uk": ["CODE"],
               "rows": [("a", 1), ("b", 2)]}}
    v = run_compare(t, t, testing=ON)["T"]["values"]
    assert v["status"] == "match" and v["key"] == "unique key"


def test_no_usable_key_is_skipped_and_warned(run_compare):
    t = {"T": {"cols": [("CODE", "VARCHAR2")], "pk": [], "rows": [("a",)]}}
    v = run_compare(t, t, testing=ON)["T"]["values"]
    assert v["status"] == "skipped" and "no primary key" in v["reason"]


def test_missing_target_column_skips_values_not_passed(run_compare):
    t2 = _tables()
    t2["PUBLISHERS"] = dict(t2["PUBLISHERS"], cols=[("ID", "NUMBER"), ("TITLE", "VARCHAR2")])
    pub = run_compare(_tables(), t2, testing=ON)["PUBLISHERS"]
    assert pub["status"] == "match" and pub["values"]["status"] == "skipped"
    assert "column mapping" in pub["values"]["reason"] and "name" in pub["values"]["reason"]


def test_json_column_uses_target_types(run_compare):
    cols = [("ID", "NUMBER"), ("DOC", "CLOB")]
    src = {"DOCS": {"cols": cols, "pk": ["ID"], "rows": [(1, '{"a":1}')]}}
    tgt = {"DOCS": {"cols": cols, "pk": ["ID"], "rows": [(1, '{"a": 1}')],
                    "ttypes": {"id": "numeric", "doc": "json"}}}
    assert run_compare(src, tgt, testing=ON)["DOCS"]["status"] == "match"


def test_lob_skip_reports_the_column_as_not_compared(run_compare):
    cols = [("ID", "NUMBER"), ("BODY", "CLOB")]
    src = {"D": {"cols": cols, "pk": ["ID"], "rows": [(1, "aaa")]}}
    tgt = {"D": {"cols": cols, "pk": ["ID"], "rows": [(1, "bbb")]}}
    testing = {"equivalence": {"column_checksums": "full", "values": {"lob": "skip"}}}
    v = run_compare(src, tgt, testing=testing)["D"]["values"]
    assert v["status"] == "match" and v["not_checked_columns"] == ["BODY"]


def test_rule_comparator_accepts_known_truncation(run_compare):
    cols = [("ID", "NUMBER"), ("TS", "TIMESTAMP(9)")]
    src = {"O": {"cols": cols, "pk": ["ID"],
                 "rows": [(1, dt.datetime(2026, 1, 1, 0, 0, 0, 123456))]}}
    tgt = {"O": {"cols": cols, "pk": ["ID"],
                 "rows": [(1, dt.datetime(2026, 1, 1, 0, 0, 0, 123000))]}}
    assert run_compare(src, tgt, testing=ON)["O"]["status"] == "mismatch"
    rules = [{"id": "ts3", "match": {"table": "O", "column": "TS"},
              "compare": {"timestamp_precision": 3}, "reason": "target keeps ms"}]
    v = run_compare(src, tgt, testing=ON, rules=rules)["O"]["values"]
    assert v["status"] == "match" and v["rules"] == ["ts3"]


def test_sql_rule_is_pushed_into_both_selects(run_compare):
    cols = [("ID", "NUMBER"), ("TS", "TIMESTAMP")]
    src_expr = "to_char(${column}, 'YYYY')"
    tgt_expr = "date_format(${column}, '%Y')"
    src = {"O": {"cols": cols, "pk": ["ID"], "rows": [(1, dt.datetime(2026, 5, 1))],
                 "expr_funcs": {src_expr: lambda v: str(v.year)}}}
    tgt = {"O": {"cols": cols, "pk": ["ID"], "rows": [(1, dt.datetime(2026, 9, 9))],
                 "expr_funcs": {tgt_expr: lambda v: str(v.year)}}}
    rules = [{"id": "year-only", "match": {"table": "O", "column": "TS"},
              "source": src_expr, "target": tgt_expr}]
    v = run_compare(src, tgt, testing=ON, rules=rules)["O"]["values"]
    assert v["status"] == "match" and v["rules"] == ["year-only"]


def test_rule_on_a_key_column_is_rejected(run_compare):
    rules = [{"id": "k", "match": {"table": "PUBLISHERS", "column": "ID"}, "compare": "ignore"}]
    pub = run_compare(_tables(), _tables(), testing=ON, rules=rules)["PUBLISHERS"]
    assert pub["status"] == "error" and "key column" in pub["error"]


def test_invalid_rules_file_stops_compare(run_compare):
    run_compare(_tables(), _tables(), testing=ON,
                rules=[{"id": "x", "match": {"column": "A"}, "source": "${column};",
                        "target": "${column}"}],
                code=2)


def test_proposed_rules_are_written_not_applied(run_compare, tmp_path):
    cols = [("ID", "NUMBER"), ("NAME", "VARCHAR2")]
    src = {"C": {"cols": cols, "pk": ["ID"], "rows": [(1, None)]}}
    tgt = {"C": {"cols": cols, "pk": ["ID"], "rows": [(1, "")]}}
    res = run_compare(src, tgt, testing=ON)
    assert res["C"]["status"] == "mismatch"
    prop = tmp_path / "migrations/p1/03-validation/value-rules-APP.proposed.yaml"
    data = yaml.safe_load(prop.read_text())
    assert data["rules"][0]["compare"] == {"empty_string_as_null": True}
    assert not (tmp_path / "migrations/p1/03-validation/value-rules-APP.yaml").exists()


def test_redact_flag_removes_values_from_report_and_details(run_compare, tmp_path):
    res = run_compare(_tables(), _tables("Arcadia Bookz"), testing=ON, redact=True)
    first = res["PUBLISHERS"]["values"]["first"]
    assert "source" not in first and "target" not in first
    d = (tmp_path / "migrations/p1/03-validation/value-mismatches-APP.yaml").read_text()
    assert "Arcadia" not in d


def test_target_session_is_read_only(run_compare):
    run_compare(_tables(), _tables(), testing=ON)
    assert run_compare.engines["tgt"].read_only is True


class _Broken(_FakeTarget):
    def fetch_iter(self, sql, params=None):
        if sql[1] == "PUBLISHERS":
            raise RuntimeError("boom")
        return super().fetch_iter(sql, params)


def test_error_rolls_back_so_the_next_table_runs(run_compare):
    res = run_compare(_tables(), _tables(), testing=ON, target_cls=_Broken)
    assert res["PUBLISHERS"]["status"] == "error" and res["LOGS"]["status"] == "match"


# ---- modes -------------------------------------------------------------------------

def _run_raw(tmp_path, monkeypatch, equivalence, values=None):
    mig = tmp_path / "migrations"
    monkeypatch.setenv("DBMIG_MIGRATIONS_DIR", str(mig))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    cfg = tmp_path / "migration-config.yaml"
    cfg.write_text("project: p1\ntesting:\n  equivalence:\n" + equivalence
                   + "    values: {workers: 1}\n")
    monkeypatch.setenv("MIGRATION_CONFIG", str(cfg))
    monkeypatch.setattr(compare, "load_pair", lambda: {"source": {}, "target": {}})
    monkeypatch.setattr(compare.engines, "get_source_engine", lambda pair: _FakeSource(_tables()))
    monkeypatch.setattr(compare.engines, "get_target_engine", lambda pair: _FakeTarget(_tables()))

    class A:
        schema, project, tables, target_schema, mode = "APP", "p1", None, None, None
        redact, partition_size, workers = False, None, None
    A.values = values
    return compare.run(A())


@pytest.mark.parametrize("text,code", [
    ("    column_checksums: true\n", 2),
    ("    column_checksums: maybe\n", 2),
    ("    column_checksums: auto\n", 0),
    ("    column_checksums: sample\n", 0),
    ("    column_checksums: off\n", 0),      # YAML reads unquoted off as false
    ("    column_checksums: 'off'\n", 0),
])
def test_column_checksums_accepts_only_the_four_modes(tmp_path, monkeypatch, text, code):
    assert _run_raw(tmp_path, monkeypatch, text) == code


def test_values_mode_resolution():
    class A:
        values = None
    assert compare.values_mode(A, {}) == "auto"
    assert compare.values_mode(A, {"testing": {"equivalence": {"column_checksums": False}}}) == "off"
    A.values = "sample"
    assert compare.values_mode(A, {"testing": {"equivalence": {"column_checksums": "off"}}}) == "sample"


# ---- follow-ups and gates -----------------------------------------------------------

def _followups(tmp_path):
    p = tmp_path / "migrations" / "p1" / "follow-up.yaml"
    data = yaml.safe_load(p.read_text()) if p.exists() else []
    items = data.get("items", data) if isinstance(data, dict) else data
    return {(i["kind"], i["status"]) for i in items}


def test_value_mismatch_closes_only_on_a_full_value_match(run_compare, tmp_path):
    run_compare(_big(5), _big(5, change=5), testing=ON)
    assert ("value_mismatch", "open") in _followups(tmp_path)
    run_compare(_big(5), _big(5, change=5), testing={**ON, "sample_rows_per_table": 1},
                values="sample")
    run_compare(_big(5), _big(5, change=5), values="off")
    assert ("value_mismatch", "open") in _followups(tmp_path)
    run_compare(_big(5), _big(5), testing=ON)
    assert ("value_mismatch", "resolved") in _followups(tmp_path)


def _gate_ws(tmp_path, monkeypatch, results):
    mig = tmp_path / "migrations"
    monkeypatch.setenv("DBMIG_MIGRATIONS_DIR", str(mig))
    cfg = tmp_path / "migration-config.yaml"
    cfg.write_text(yaml.safe_dump({"project": "p1", "scope": {"schemas": ["APP"]},
                                   "strategy": {"mode": "full"}}))
    monkeypatch.setenv("MIGRATION_CONFIG", str(cfg))
    ws = mig / "p1"
    (ws / "03-validation").mkdir(parents=True)
    (ws / "01-assessment").mkdir(parents=True)
    (ws / "03-validation" / "reconcile_report-APP.yaml").write_text(
        yaml.safe_dump({"results": results}))
    return load(ws)


def test_gate_counts_a_value_mismatch(tmp_path, monkeypatch):
    proj = _gate_ws(tmp_path, monkeypatch, [
        {"table": "PUBLISHERS", "source_rows": 2, "target_rows": 2, "status": "mismatch",
         "values": {"status": "mismatch", "mismatched_rows": 1}}])
    assert gates.acknowledgements(proj, "validation").get("data_mismatch") == 1


def test_gate_warns_on_skipped_value_checks(tmp_path, monkeypatch):
    proj = _gate_ws(tmp_path, monkeypatch, [
        {"table": "AUDIT_LOG", "source_rows": 2, "target_rows": 2, "status": "match",
         "values": {"status": "skipped", "reason": "no primary key"}}])
    w = gates.warnings(proj, "validation")
    assert any("AUDIT_LOG" in x and "row counts only" in x for x in w), w


def test_gate_warns_on_sample_only_and_unchecked_columns(tmp_path, monkeypatch):
    proj = _gate_ws(tmp_path, monkeypatch, [
        {"table": "BIG", "source_rows": 9, "target_rows": 9, "status": "match",
         "values": {"status": "match", "checked": "sample"}},
        {"table": "DOCS", "source_rows": 1, "target_rows": 1, "status": "match",
         "values": {"status": "match", "checked": "full", "not_checked_columns": ["BODY"]}}])
    w = gates.warnings(proj, "validation")
    assert any("SAMPLE only" in x and "BIG" in x for x in w), w
    assert any("not compared" in x and "DOCS (BODY)" in x for x in w), w


# ---- streaming and memory -------------------------------------------------------------

def test_merge_path_memory_does_not_grow_with_rows():
    import tracemalloc
    n = 300_000

    def rows():
        for i in range(n):
            yield (i, f"name-{i}", Decimal(i) / 100)

    tracemalloc.start()
    r = rv.compare_rows(rows(), rows(), columns=["ID", "NAME", "PRICE"], key_idx=[0],
                        orderable=True)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert r["status"] == rv.MATCH and r["rows_compared"] == n
    assert peak < 2 * 1024 * 1024, peak


class _Cur:
    def __init__(self, rows, log):
        self.rows, self.log, self.i = list(rows), log, 0

    def execute(self, sql, params=None):
        self.log.append(("execute", sql))

    def fetchmany(self, n):
        out = self.rows[self.i:self.i + n]
        self.i += n
        return out

    def close(self):
        self.log.append(("close",))


def test_postgresql_fetch_iter_uses_a_named_cursor():
    from dbmig.engines.postgresql import PostgreSQLEngine
    log = []

    class Conn:
        def cursor(self, name=None):
            log.append(("cursor", name))
            return _Cur([(1,), (2,), (3,)], log)

    eng = PostgreSQLEngine(None)
    eng._conn = Conn()
    assert list(eng.fetch_iter("SELECT 1", arraysize=2)) == [(1,), (2,), (3,)]
    assert log[0][0] == "cursor" and str(log[0][1]).startswith("dbmig_stream_")
    assert log[-1] == ("close",)


def test_mysql_fetch_iter_uses_an_unbuffered_cursor():
    import pymysql.cursors
    from dbmig.engines.mysql import MySQLEngine
    log = []

    class Conn:
        def cursor(self, cls=None):
            log.append(("cursor", cls))
            return _Cur([(1,), (2,)], log)

    eng = MySQLEngine(None)
    eng._conn = Conn()
    assert list(eng.fetch_iter("SELECT 1", arraysize=1)) == [(1,), (2,)]
    assert log[0] == ("cursor", pymysql.cursors.SSCursor) and log[-1] == ("close",)


def test_progress_is_reported():
    seen = []
    t = rv.Tally(["ID"], [rv.ColumnOpts()], 1e-9, progress=seen.append, every_rows=10,
                 every_secs=3600)
    for i in range(35):
        t.rows((i,), (i,), (i,))
    assert seen == [10, 20, 30]


def test_spread_picks_first_and_last():
    assert vc._spread(100, 10)[0] == 0 and vc._spread(100, 10)[-1] == 99
    assert vc._spread(3, 10) == [0, 1, 2] and vc._spread(50, 1) == [0]


def test_build_value_select_without_binds_keeps_percent():
    sql, p = build_value_select('"t"', ["(date_format(c, '%Y')) AS c"], [], None, None,
                                style="format", limit_style="limit", rule_terms=[0])
    assert "'%Y'" in sql and p is None


# ---- Oracle data types found on the test environment --------------------------------

def test_long_and_long_raw_are_lob_types():
    assert rv.is_lob_type("LONG RAW") and rv.is_lob_type("LONG") and rv.is_lob_type("CLOB")
    assert not rv.is_lob_type("RAW(16)") and not rv.is_lob_type("VARCHAR2(10)")
    assert rv.is_lob_type("nvarchar(max)")


def test_numbers_keep_all_38_digits():
    a = rv.normalise(Decimal("123.45678901234567890123456789"))
    b = rv.normalise(Decimal("123.45678901234567890123456799"))
    assert rv.compare_values(a, b, 1e-9) == "value"     # default Decimal context would round


def test_infinities_match():
    inf = float("inf")
    assert rv.compare_values(inf, inf, 1e-9) is None
    assert rv.compare_values(-inf, -inf, 1e-9) is None
    assert rv.compare_values(inf, -inf, 1e-9) == "value"


def test_intervals_compare_months_and_microseconds():
    class IntervalYM:                       # python-oracledb's year-month interval
        def __init__(self, years, months):
            self.years, self.months = years, months
    o = rv.ColumnOpts(interval=True)
    assert rv.normalise(IntervalYM(3, 7), opts=o) == "43,0"
    assert rv.normalise(dt.timedelta(days=2, hours=3, microseconds=5), opts=o) == "0,183600000005"
    assert rv.normalise("43,0", opts=o) == "43,0"          # target text from INTERVAL_PG


def test_long_text_difference_position_is_reported():
    src, tgt = "x" * 500, "x" * 300 + "y" + "x" * 199
    r = rv.compare_rows([(1, src)], [(1, tgt)], columns=["ID", "T"], key_idx=[0], orderable=True)
    assert r["first"]["differs_at"] == 301


def test_binary_and_decimal_keys_are_shown_readably():
    assert rv.plain(b"\x0a\x0b") == "0a0b"
    assert rv.plain(Decimal("1E+1")) == 10 and rv.show(Decimal("1E+1")) == "10"
    assert rv.show(("digest", "abc")) == "digest:abc"


def test_adapt_value_for_loaders():
    from dbmig.engines._common import adapt_value

    class IntervalYM:
        def __init__(self, years, months):
            self.years, self.months = years, months
    assert adapt_value({"a": Decimal("2.50"), "b": [1]}) == '{"a": 2.5, "b": [1]}'
    assert adapt_value(IntervalYM(-1, -2)) == "P-1Y-2M"
    assert adapt_value(5) == 5


def test_lob_prefix_is_reported_on_the_table_and_gate(run_compare, tmp_path, monkeypatch):
    cols = [("ID", "NUMBER"), ("DATA", "LONG RAW")]
    src = {"L": {"cols": cols, "pk": ["ID"], "rows": [(1, b"a" * 3000 + b"x")]}}
    tgt = {"L": {"cols": cols, "pk": ["ID"], "rows": [(1, b"a" * 3000 + b"y")]}}
    testing = {"equivalence": {"column_checksums": "full", "values": {"lob": "prefix:1"}}}
    v = run_compare(src, tgt, testing=testing)["L"]["values"]
    assert v["status"] == "match"                                   # change is past 1 KB
    assert v["prefix_only_columns"] == {"columns": ["DATA"], "first_kb": 1}
    v = run_compare(src, tgt, testing=ON)["L"]["values"]
    assert v["status"] == "mismatch" and v["first"]["column"] == "DATA"


def test_computed_columns_are_compared_too(run_compare):
    """A source computed column is not loaded by migrate-data (the target generates
    it). If the conversion made it a plain column, the target holds NULLs."""
    cols = [("ID", "int"), ("NET", "decimal"), ("TAX", "decimal")]
    src = {"INV": {"cols": cols, "pk": ["ID"], "virtual": ["TAX"],
                   "rows": [(1, Decimal("10"), Decimal("1.00"))]}}
    ok = {"INV": {"cols": cols, "pk": ["ID"], "rows": [(1, Decimal("10"), Decimal("1"))]}}
    bad = {"INV": {"cols": cols, "pk": ["ID"], "rows": [(1, Decimal("10"), None)]}}
    assert run_compare(src, ok, testing=ON)["INV"]["status"] == "match"
    v = run_compare(src, bad, testing=ON)["INV"]["values"]
    assert v["status"] == "mismatch" and v["first"]["column"] == "TAX"


def test_oracle_time_zone_columns_are_read_as_utc():
    from dbmig.engines.oracle import read_term
    assert read_term("TSTZ", "TIMESTAMP(6) WITH TIME ZONE") == \
        "FROM_TZ(CAST(SYS_EXTRACT_UTC(\"TSTZ\") AS TIMESTAMP(6)), '+00:00') AS \"TSTZ\""
    assert "TIMESTAMP(3)" in read_term("L", "TIMESTAMP(3) WITH LOCAL TIME ZONE")
    assert read_term("D", "DATE") == '"D"' and read_term("T", "TIMESTAMP(9)") == '"T"'
