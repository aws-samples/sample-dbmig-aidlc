"""Value-level reconciliation in ``dbmig compare`` (issue #3).

Row counts alone report "match" when a value changed in transit and the count did
not. These tests pin down the value check: a changed value is reported with its key
and column, engine-representation differences are normalised, the documented
honesty cases (NULL vs '', no primary key, text key over the cap) are reported
rather than passed, and the gate counts a value mismatch.
"""
from __future__ import annotations

import datetime as dt
import sys
from decimal import Decimal

import pytest
import yaml

from dbmig import gates, reconcile_values as rv
from dbmig.commands import compare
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
    # Oracle NUMBER(10,2) 10.50 vs PostgreSQL numeric 10.5; CHAR padding; int vs Decimal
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
    src = [(1, None, Decimal("1"), "AB")]
    tgt = [(1, "", Decimal("1"), "AB")]
    r = _cmp(src, tgt)
    assert r["status"] == rv.MISMATCH
    assert r["first"]["kind"] == "empty_string_vs_null" and r["first"]["column"] == "NAME"


def test_large_integers_are_compared_exactly():
    # 17-digit keys/values must not collapse through float conversion.
    cols = ["ID", "V"]
    r = rv.compare_rows([(1, 12345678901234567)], [(1, 12345678901234568)],
                        columns=cols, key_idx=[0], orderable=True)
    assert r["status"] == rv.MISMATCH


def test_missing_and_extra_keys():
    src = [(1, "a", None, None), (2, "b", None, None)]
    tgt = [(2, "b", None, None), (3, "c", None, None)]
    r = _cmp(src, tgt)
    assert r["status"] == rv.MISMATCH and r["mismatched_rows"] == 2
    assert r["first"] == {"key": [1], "column": None, "kind": "missing_in_target",
                          "source": None, "target": None}


def test_no_primary_key_is_skipped_never_passed():
    r = _cmp([(1, "a", None, None)], [(1, "a", None, None)], key_idx=[])
    assert r["status"] == rv.SKIPPED and r["reason"] == "no primary key"


def test_text_key_uses_map_so_engine_sort_order_does_not_matter():
    cols = ["SERIES", "V"]
    src = [("A", 1), ("b", 2), ("B", 3)]           # Oracle binary order
    tgt = [("A", 1), ("B", 3), ("b", 2)]           # a collation-ordered target
    r = rv.compare_rows(src, tgt, columns=cols, key_idx=[0], orderable=False)
    assert r["status"] == rv.MATCH and r["strategy"] == "map"


def test_text_key_over_cap_is_skipped():
    cols = ["SERIES", "V"]
    rows = [(str(i), i) for i in range(5)]
    r = rv.compare_rows(rows, rows, columns=cols, key_idx=[0], orderable=False, map_cap=3)
    assert r["status"] == rv.SKIPPED and "over cap" in r["reason"]


def test_sampled_merge_does_not_report_rows_beyond_the_window():
    src = [(1, "a", None, None), (2, "b", None, None)]
    tgt = [(1, "a", None, None), (2, "b", None, None), (3, "c", None, None)]
    assert _cmp(src, tgt[:2], sampled=True)["status"] == rv.MATCH
    assert _cmp(src[:1], tgt[:2], sampled=True)["status"] == rv.MATCH


@pytest.mark.parametrize("types,expected", [
    (["NUMBER"], True), (["bigint"], True), (["DATE"], True),
    (["TIMESTAMP(6) WITH TIME ZONE"], True), (["NUMBER", "DATE"], True),
    (["VARCHAR2"], False), (["NUMBER", "VARCHAR2"], False), ([], False)])
def test_orderable_key_types(types, expected):
    assert rv.is_orderable_key(types) is expected


# ---- compare command, with fake engines ---------------------------------------

class _FakeSource:
    def __init__(self, tables):
        self.tables = tables

    def list_tables(self, schema, only=None):
        return [t for t in self.tables if not only or t in only]

    def count_rows(self, schema, table):
        return len(self.tables[table]["rows"])

    def data_columns(self, schema, table):
        return self.tables[table]["cols"]

    def primary_key_columns(self, schema, table):
        return self.tables[table]["pk"]

    def ordered_select_sql(self, schema, table, typed_cols, order_by, limit=None):
        return ("src", table, limit)

    def fetch_iter(self, sql, params=None):
        _, table, limit = sql
        t = self.tables[table]
        rows = list(t["rows"])
        if t["pk"]:
            i = [c for c, _ in t["cols"]].index(t["pk"][0])
            rows.sort(key=lambda r: r[i])
        return iter(rows[:limit] if limit else rows)

    def close(self):
        pass


class _FakeTarget(_FakeSource):
    def get_row_count(self, schema, table):
        return len(self.tables[table.upper()]["rows"])

    def target_columns(self, schema, table):
        return [c.lower() for c, _ in self.tables[table.upper()]["cols"]]

    def ordered_select_sql(self, schema, table, cols, order_by, limit=None):
        return ("tgt", table.upper(), limit)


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

    def _run(src_tables, tgt_tables, *, testing=None, values=None, target_cls=None):
        cfg = tmp_path / "migration-config.yaml"
        cfg.write_text(yaml.safe_dump({"project": "p1", "testing": testing or {}}))
        monkeypatch.setenv("MIGRATION_CONFIG", str(cfg))
        monkeypatch.setattr(compare, "load_pair", lambda: {"source": {}, "target": {}})
        monkeypatch.setattr(compare.engines, "get_source_engine",
                            lambda pair: _FakeSource(src_tables))
        monkeypatch.setattr(compare.engines, "get_target_engine",
                            lambda pair: (target_cls or _FakeTarget)(tgt_tables))

        class A:
            schema, project, tables, target_schema, mode = "APP", "p1", None, None, None
        A.values = values
        assert compare.run(A()) == 0
        rep = mig / "p1" / "03-validation" / "reconcile_report-APP.yaml"
        return {r["table"]: r for r in yaml.safe_load(rep.read_text())["results"]}

    return _run


ON = {"equivalence": {"column_checksums": True}}


def test_compare_reports_changed_value_as_mismatch(run_compare):
    res = run_compare(_tables(), _tables("Arcadia Bookz"), testing=ON)
    pub = res["PUBLISHERS"]
    assert pub["status"] == "mismatch" and pub["source_rows"] == pub["target_rows"] == 2
    assert pub["values"]["first"]["key"] == [1] and pub["values"]["first"]["column"] == "NAME"
    assert res["LOGS"]["status"] == "match" and res["LOGS"]["values"]["strategy"] == "map"


def test_compare_matches_identical_data(run_compare):
    res = run_compare(_tables(), _tables(), testing=ON)
    assert all(r["status"] == "match" for r in res.values())
    assert res["PUBLISHERS"]["values"]["rows_compared"] == 2


def test_compare_values_off_when_setting_absent(run_compare):
    res = run_compare(_tables(), _tables("Arcadia Bookz"))
    assert res["PUBLISHERS"]["status"] == "match" and "values" not in res["PUBLISHERS"]


def test_values_flag_overrides_config(run_compare):
    res = run_compare(_tables(), _tables("Arcadia Bookz"), values="full")
    assert res["PUBLISHERS"]["status"] == "mismatch"
    res = run_compare(_tables(), _tables("Arcadia Bookz"), testing=ON, values="off")
    assert res["PUBLISHERS"]["status"] == "match"


def test_sample_mode_checks_first_rows_by_key(run_compare):
    t2 = _tables()
    t2["PUBLISHERS"]["rows"] = [(2, "Astral Publishing CHANGED"), (1, "Arcadia Books")]
    res = run_compare(_tables(), t2, testing={**ON, "sample_rows_per_table": 1},
                      values="sample")
    assert res["PUBLISHERS"]["status"] == "match"            # row 2 is outside the sample
    assert res["PUBLISHERS"]["values"]["checked"] == "sample"
    res = run_compare(_tables(), t2, testing={**ON, "sample_rows_per_table": 2},
                      values="sample")
    assert res["PUBLISHERS"]["status"] == "mismatch"


def test_missing_target_column_is_an_error_not_a_pass(run_compare):
    t2 = _tables()
    t2["PUBLISHERS"] = dict(t2["PUBLISHERS"], cols=[("ID", "NUMBER"), ("TITLE", "VARCHAR2")])
    res = run_compare(_tables(), t2, testing=ON)
    assert res["PUBLISHERS"]["status"] == "error"
    assert "name" in res["PUBLISHERS"]["values"]["error"]


def test_gate_counts_a_value_mismatch(tmp_path, monkeypatch):
    mig = tmp_path / "migrations"
    monkeypatch.setenv("DBMIG_MIGRATIONS_DIR", str(mig))
    cfg = tmp_path / "migration-config.yaml"
    cfg.write_text(yaml.safe_dump({"project": "p1", "scope": {"schemas": ["APP"]},
                                   "strategy": {"mode": "full"}}))
    monkeypatch.setenv("MIGRATION_CONFIG", str(cfg))
    ws = mig / "p1"
    (ws / "03-validation").mkdir(parents=True)
    (ws / "01-assessment").mkdir(parents=True)
    (ws / "03-validation" / "reconcile_report-APP.yaml").write_text(yaml.safe_dump(
        {"results": [{"table": "PUBLISHERS", "source_rows": 2, "target_rows": 2,
                      "status": "mismatch",
                      "values": {"status": "mismatch", "mismatched_rows": 1}}]}))
    assert gates.acknowledgements(load(ws), "validation").get("data_mismatch") == 1


# ---- ordered reads per engine (pure SQL builders) ------------------------------

def test_ordered_select_sql_per_engine():
    from dbmig.engines.mysql import MySQLEngine
    from dbmig.engines.oracle import OracleEngine
    from dbmig.engines.postgresql import PostgreSQLEngine
    from dbmig.engines.sqlserver import SQLServerEngine
    typed = [("ID", "NUMBER"), ("NAME", "VARCHAR2")]
    ora = OracleEngine.ordered_select_sql(None, "DEMO", "PUBLISHERS", typed, ["ID"])
    assert ora == 'SELECT "ID", "NAME" FROM DEMO.PUBLISHERS ORDER BY "ID"'
    ora_n = OracleEngine.ordered_select_sql(None, "DEMO", "PUBLISHERS", typed, ["ID"], 5)
    assert ora_n.startswith("SELECT * FROM (SELECT") and ora_n.endswith("WHERE ROWNUM <= 5")
    ss = SQLServerEngine.ordered_select_sql(None, "dbo", "T", [("id", "int"), ("n", "nvarchar")],
                                            ["id"], 5)
    assert ss.startswith("SELECT TOP 5 ") and ss.endswith("ORDER BY [id]")
    pg = PostgreSQLEngine.ordered_select_sql(None, "demo", "publishers", ["id", "name"], ["id"], 5)
    assert pg == 'SELECT "id", "name" FROM "demo"."publishers" ORDER BY "id" LIMIT 5'
    my = MySQLEngine.ordered_select_sql(None, "demo", "publishers", ["id", "name"], ["id"])
    assert my == "SELECT `id`, `name` FROM `demo`.`publishers` ORDER BY `id`"
    with pytest.raises(ValueError):
        OracleEngine.ordered_select_sql(None, "DEMO", "T; DROP", typed, ["ID"])


# ---- review fixes ---------------------------------------------------------------

def test_fixed_char_key_padding_is_ignored_when_matching_keys():
    cols = ["CODE", "V"]
    r = rv.compare_rows([("AB  ", 1)], [("AB", 1)], columns=cols, key_idx=[0],
                        orderable=False, fixed_char=[True, False])
    assert r["status"] == rv.MATCH


def test_nan_equals_nan():
    r = rv.compare_rows([(1, float("nan"))], [(1, float("nan"))], columns=["ID", "F"],
                        key_idx=[0], orderable=True)
    assert r["status"] == rv.MATCH


class _CollatedTarget(_FakeTarget):
    """Target that sorts text keys case-insensitively, as a PostgreSQL collation does."""
    def fetch_iter(self, sql, params=None):
        _, table, limit = sql
        t = self.tables[table]
        i = [c for c, _ in t["cols"]].index(t["pk"][0])
        rows = sorted(t["rows"], key=lambda r: str(r[i]).lower())
        return iter(rows[:limit] if limit else rows)


def test_sample_mode_with_text_key_does_not_cut_the_target(run_compare):
    tabs = {"LOGS": {"cols": [("SERIES", "VARCHAR2"), ("V", "NUMBER")], "pk": ["SERIES"],
                     "rows": [("B", 1), ("Z", 2), ("a", 3)]}}
    # Source binary order B, Z, a; target collated order a, B, Z. The first two differ,
    # so cutting both sides to 2 rows would report Z as missing. Only the source is cut.
    res = run_compare(tabs, tabs, testing={**ON, "sample_rows_per_table": 2},
                      values="sample", target_cls=_CollatedTarget)
    assert res["LOGS"]["status"] == "match", res["LOGS"]
    assert res["LOGS"]["values"]["strategy"] == "map"
    assert res["LOGS"]["values"]["rows_compared"] == 2


def _followups(tmp_path):
    p = tmp_path / "migrations" / "p1" / "follow-up.yaml"
    data = yaml.safe_load(p.read_text()) if p.exists() else []
    items = data.get("items", data) if isinstance(data, dict) else data
    return {(i["kind"], i["status"]) for i in items}


def test_value_mismatch_closes_only_on_a_full_value_match(run_compare, tmp_path):
    big = {"PUBLISHERS": {"cols": PUB, "pk": ["ID"],
                          "rows": [(i, f"n{i}") for i in range(1, 6)]}}
    bad = {"PUBLISHERS": dict(big["PUBLISHERS"],
                              rows=[(i, f"n{i}") for i in range(1, 5)] + [(5, "changed")])}
    run_compare(big, bad, testing=ON)
    assert ("value_mismatch", "open") in _followups(tmp_path)
    # A sample that does not reach row 5, and a counts-only run, must not close it.
    run_compare(big, bad, testing={**ON, "sample_rows_per_table": 2}, values="sample")
    run_compare(big, bad, values="off")
    assert ("value_mismatch", "open") in _followups(tmp_path)
    run_compare(big, big, testing=ON)
    assert ("value_mismatch", "resolved") in _followups(tmp_path)


def test_gate_warns_on_skipped_value_checks(tmp_path, monkeypatch):
    mig = tmp_path / "migrations"
    monkeypatch.setenv("DBMIG_MIGRATIONS_DIR", str(mig))
    cfg = tmp_path / "migration-config.yaml"
    cfg.write_text(yaml.safe_dump({"project": "p1", "scope": {"schemas": ["APP"]},
                                   "strategy": {"mode": "full"}}))
    monkeypatch.setenv("MIGRATION_CONFIG", str(cfg))
    ws = mig / "p1"
    (ws / "03-validation").mkdir(parents=True)
    (ws / "01-assessment").mkdir(parents=True)
    (ws / "03-validation" / "reconcile_report-APP.yaml").write_text(yaml.safe_dump(
        {"results": [{"table": "AUDIT_LOG", "source_rows": 2, "target_rows": 2,
                      "status": "match",
                      "values": {"status": "skipped", "reason": "no primary key"}}]}))
    w = gates.warnings(load(ws), "validation")
    assert any("AUDIT_LOG" in x and "row counts only" in x for x in w), w
