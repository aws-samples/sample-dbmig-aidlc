"""``dbmig dms-validation``: AWS DMS validation-only task files and result import."""
from __future__ import annotations

import json
import sys

import pytest
import yaml

from dbmig import value_check as vc, value_rules as vr
from dbmig.commands import dms_validation as dv


def test_task_settings_from_the_values_block():
    s = vc.Settings(partition_size=5000, workers=8, table_failure_max=50, failure_max=500,
                    lob="prefix:32")
    t = dv.task_settings(s)
    v = t["ValidationSettings"]
    assert v["EnableValidation"] and v["ValidationOnly"] and v["HandleCollationDiff"]
    assert (v["PartitionSize"], v["ThreadCount"], v["TableFailureMaxCount"],
            v["FailureMaxCount"], v["ValidationPartialLobSize"]) == (5000, 8, 50, 500, 32)
    assert t["FullLoadSettings"]["TargetTablePrepMode"] == "DO_NOTHING"
    assert t["ControlTablesSettings"]["ControlSchema"] == "awsdms_control"
    assert dv.task_settings(vc.Settings(lob="skip"))["ValidationSettings"]["SkipLobColumns"]


def test_table_mappings_rename_lowercase_and_rules():
    rules = vr.parse_rules({"rules": [
        {"id": "ts", "match": {"table": "ORDERS", "column": "CREATED"},
         "source": "to_char(${column}, 'YYYY')", "target": "to_char(${column}, 'YYYY')"},
        {"id": "amt", "match": {"table": "ORDERS", "column": "AMOUNT"},
         "compare": {"numeric_scale": 2}},
        {"id": "key", "match": {"table": "ORDERS", "column": "ID"}, "compare": "ignore"}]})
    m, notes = dv.table_mappings("APP", "app", ["ORDERS", "DEPT"], rules,
                                 {"ORDERS": ["ID", "CREATED", "AMOUNT"], "DEPT": ["ID"]},
                                 {"ORDERS": ["ID"], "DEPT": ["ID"]})
    rs = m["rules"]
    assert [r["rule-id"] for r in rs] == [str(i) for i in range(1, len(rs) + 1)]
    sel = [r for r in rs if r["rule-type"] == "selection"]
    assert [r["object-locator"]["table-name"] for r in sel] == ["ORDERS", "DEPT"]
    tr = {(r["rule-target"], r["rule-action"]) for r in rs if r["rule-type"] == "transformation"}
    assert tr == {("schema", "rename"), ("table", "convert-lowercase"),
                  ("column", "convert-lowercase")}
    assert next(r for r in rs if r.get("rule-action") == "rename")["value"] == "app"
    ov = [r for r in rs if r["rule-type"] == "validation"]
    assert len(ov) == 1 and ov[0]["source-function"] == "to_char(${column-name}, 'YYYY')"
    assert ov[0]["object-locator"] == {"schema-name": "APP", "table-name": "ORDERS",
                                       "column-name": "CREATED"}
    assert any("'amt'" in n and "no DMS equivalent" in n for n in notes)
    assert any("'key'" in n and "key column" in n for n in notes)


def test_task_id_is_a_valid_dms_identifier():
    t = dv.task_id("qa_types.2", "DBMIG_TYPES")
    assert t == "dbmig-val-qa-types-2-dbmig-types"
    assert "--" not in t and not t.endswith("-")


@pytest.mark.parametrize("text,expected", [
    ('{"key":  ["3451491"]}', ["3451491"]),
    ('{"key": ["x", "2"]}', ["x", "2"]),
    ("plain", ["plain"]),
])
def test_parse_key(text, expected):
    assert dv.parse_key(text) == expected


def test_parse_details_reads_the_python_literal_dms_writes():
    d = dv.parse_details("[[{'MYREAL': '+1.10106036e-01'}, {'MYREAL': '+1.10106044e-01'}],]")
    assert d == [("MYREAL", "+1.10106036e-01", "+1.10106044e-01")]
    assert dv.parse_details("not parsable [") == [] and dv.parse_details(None) == []


@pytest.mark.parametrize("state,status", [
    ("Validated", "match"), ("Mismatched records", "mismatch"),
    ("Suspended records", "mismatch"), ("No primary key", "skipped"),
    ("Table error", "error"), ("Pending records", "error"),
])
def test_validation_state_mapping(state, status):
    v = dv.values_from_dms({"ValidationState": state}, [], "T1", False, 10)
    assert v["status"] == status and v["strategy"] == "dms"


def test_failures_become_records():
    fails = [{"failure_type": "RECORD_DIFF", "key": '{"key": ["7"]}',
              "details": "[[{'NAME': 'a'}, {'NAME': 'b'}], [{'V': 1}, {'V': 2}]]"},
             {"failure_type": "MISSING_TARGET", "key": '{"key": ["9"]}', "details": ""}]
    v = dv.values_from_dms({"ValidationState": "Mismatched records",
                            "ValidationFailedRecords": 2}, fails, "T1", False, 10)
    assert v["mismatched_rows"] == 2
    assert v["kinds"] == {"value": 1, "missing_in_target": 1}
    assert v["first"]["key"] == ["7"] and v["first"]["column"] in ("NAME", "V")
    assert v["first"]["source"] is not None and "also" in v["first"]
    red = dv.values_from_dms({"ValidationState": "Mismatched records"}, fails, "T1", True, 10)
    assert "source" not in red["first"]


class _Src:
    def __init__(self, tables):
        self.tables = tables

    def list_tables(self, schema, only=None):
        return [t for t in self.tables if not only or t in only]

    def table_columns(self, schema, table):
        return self.tables[table]["cols"]

    def primary_key_columns(self, schema, table):
        return self.tables[table].get("pk", [])

    def unique_key_columns(self, schema, table):
        return []

    def close(self):
        pass


class _Tgt:
    def __init__(self, fails):
        self.fails = fails

    def fetch(self, sql, params=None):
        if "information_schema.tables" in sql:
            return ["table_schema", "table_name"], [("awsdms_control", "awsdms_validation_failures_v1")]
        return (["TASK_NAME", "TABLE_OWNER", "TABLE_NAME", "FAILURE_TIME", "KEY_TYPE", "KEY",
                 "FAILURE_TYPE", "DETAILS"], self.fails)

    def close(self):
        pass


@pytest.fixture()
def ws(tmp_path, monkeypatch):
    mig = tmp_path / "migrations"
    monkeypatch.setenv("DBMIG_MIGRATIONS_DIR", str(mig))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    cfg = tmp_path / "migration-config.yaml"
    cfg.write_text(yaml.safe_dump({"project": "p1"}))
    monkeypatch.setenv("MIGRATION_CONFIG", str(cfg))
    monkeypatch.setattr(dv, "load_pair", lambda: {"source": {"engine": "oracle"},
                                                  "target": {"engine": "postgresql"}})
    return mig / "p1"


class _A:
    schema, project, tables, target_schema, mode = "APP", "p1", None, None, None
    partition_size = workers = None
    redact = False
    task_id = None


def test_prepare_writes_the_three_files(ws, monkeypatch):
    src = _Src({"T": {"cols": [("ID", "NUMBER"), ("TXT", "LONG")], "pk": ["ID"]},
                "NOKEY": {"cols": [("A", "VARCHAR2")]}})
    monkeypatch.setattr(dv.engines, "get_source_engine", lambda pair: src)

    class _T:
        def column_data_types(self, schema, table):
            return {"id": "numeric", "doc": "jsonb"} if table == "t" else {}

        def close(self):
            pass
    monkeypatch.setattr(dv.engines, "get_target_engine", lambda pair: _T())
    assert dv.prepare(_A()) == 0
    d = ws / "03-validation" / "dms-validation" / "APP"
    settings = json.loads((d / "task-settings.json").read_text())
    assert settings["ValidationSettings"]["ValidationOnly"] is True
    m = json.loads((d / "table-mappings.json").read_text())
    assert {r["object-locator"]["table-name"] for r in m["rules"]
            if r["rule-type"] == "selection"} == {"T", "NOKEY"}
    readme = (d / "README.md").read_text()
    assert "aws dms create-replication-task" in readme and "DBMS_CRYPTO" in readme
    assert "pgcrypto" in readme and "TXT is LONG" in readme and "NOKEY" in readme
    assert "awsdms_control" in readme and "T.DOC" in readme
    scope = json.loads((d / "dms-scope.json").read_text())
    assert set(scope["unsupported"]) == {"T", "NOKEY"} and scope["json_columns"] == ["T.DOC"]


def test_import_writes_values_and_details(ws, monkeypatch, tmp_path):
    v = ws / "03-validation"
    v.mkdir(parents=True)
    (v / "reconcile_report-APP.yaml").write_text(yaml.safe_dump({"schema": "APP", "results": [
        {"table": "A", "source_rows": 2, "target_rows": 2, "status": "match"},
        {"table": "B", "source_rows": 5, "target_rows": 5, "status": "match"},
        {"table": "C", "source_rows": 1, "target_rows": 1, "status": "match"}]}))
    stats = tmp_path / "stats.json"
    stats.write_text(json.dumps({
        "ReplicationTaskArn": "arn:aws:dms:ap-southeast-2:1:task:ABC123",
        "TableStatistics": [
            {"SchemaName": "app", "TableName": "a", "ValidationState": "Validated"},
            {"SchemaName": "APP", "TableName": "B", "ValidationState": "Mismatched records",
             "ValidationFailedRecords": 1}]}))
    fails = [("ABC123", "app", "b", None, "Row", '{"key": ["4"]}', "RECORD_DIFF",
              "[[{'V': '1'}, {'V': '2'}],]"),
             ("OTHER", "app", "b", None, "Row", '{"key": ["5"]}', "RECORD_DIFF", "")]
    monkeypatch.setattr(dv.engines, "get_target_engine", lambda pair: _Tgt(fails))
    a = _A()
    a.stats = str(stats)
    assert dv.import_(a) == 0
    rep = {r["table"]: r for r in yaml.safe_load((v / "reconcile_report-APP.yaml").read_text())["results"]}
    assert rep["A"]["status"] == "match" and rep["A"]["values"]["strategy"] == "dms"
    assert rep["B"]["status"] == "mismatch" and rep["B"]["values"]["first"]["key"] == ["4"]
    assert rep["B"]["values"]["mismatched_rows"] == 1            # the OTHER task's row ignored
    assert "values" not in rep["C"]
    d = yaml.safe_load((v / "value-mismatches-APP.yaml").read_text())
    assert d["tables"]["B"][0]["source"] == "1"


def test_import_needs_a_reconcile_report_first(ws, tmp_path):
    a = _A()
    a.stats = str(tmp_path / "missing.json")
    assert dv.import_(a) == 2


def test_unsupported_tables_import_as_skipped_not_error():
    v = dv.values_from_dms({"ValidationState": "Table error"}, [], "T1", False, 10,
                           unsupported="DATA is LONG RAW")
    assert v["status"] == "skipped" and "LONG RAW" in v["reason"]
    v = dv.values_from_dms({"ValidationState": "Table error"}, [], "T1", False, 10)
    assert v["status"] == "error"


def test_details_pair_columns_by_position_and_warnings_are_notes():
    d = dv.parse_details("[[{'V': '1'}, {'v': '99.000000'}],[{'NAME': 'a'}, {'name': 'b'}],]")
    assert d == [("V", "1", "99.000000"), ("NAME", "a", "b")]
    fails = [{"failure_type": "TABLE_WARNING", "key": "",
              "details": "'Detected LOB column ... treat NULL and EMPTY LOBs as equal.'"},
             {"failure_type": "RECORD_DIFF", "key": '{"key": ["1"]}',
              "details": "[[{'V': '1'}, {'v': '2'}],]"}]
    v = dv.values_from_dms({"ValidationState": "Mismatched records",
                            "ValidationFailedRecords": 1}, fails, "T", False, 10)
    assert v["kinds"] == {"value": 1} and len(v["records"]) == 1
    assert v["first"] == {"key": ["1"], "kind": "value", "column": "V", "source": "1",
                          "target": "2"}
    assert v["dms_warnings"] and "LOB" in v["dms_warnings"][0]
