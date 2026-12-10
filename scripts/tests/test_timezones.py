"""Time zone alignment check (dbmig.timezones) and the engine hooks it uses."""
from __future__ import annotations

import datetime as dt
import sys

import pytest
import yaml

from dbmig import decisions as dec, timezones as tz
from dbmig.conversion.prompt_builder import detect_constructs
from dbmig.engines.mysql import MySQLEngine
from dbmig.engines.oracle import OracleEngine
from dbmig.engines.postgresql import PostgreSQLEngine
from dbmig.engines.sqlserver import SQLServerEngine
from dbmig.project import load

JAN = dt.datetime(2026, 1, 15, 12, tzinfo=dt.timezone.utc)
JUL = dt.datetime(2026, 7, 15, 12, tzinfo=dt.timezone.utc)


def _src(off, hint=None):
    return {"name": None, "offset_minutes": off, "hint": hint}


def _tgt(name, off):
    return {"name": name, "offset_minutes": off}


def test_offsets_for_names_fixed_offsets_and_unknown():
    assert tz.offset_minutes("UTC") == 0
    assert tz.offset_minutes("+10:00") == 600
    assert tz.offset_minutes("-03:30") == -210
    assert tz.offset_minutes("Australia/Sydney", JAN) == 660
    assert tz.offset_minutes("Australia/Sydney", JUL) == 600
    assert tz.offset_minutes("Mars/Olympus") is None
    assert tz.fmt_offset(-210) == "UTC-03:30" and tz.fmt_offset(None) == "unknown offset"


def test_daylight_saving_comparison():
    assert tz.differs_during_year("Australia/Sydney", "Australia/Melbourne", JAN) == []
    assert tz.differs_during_year("UTC", "Etc/UTC", JAN) == []
    assert tz.differs_during_year("Australia/Sydney", "Australia/Brisbane", JAN)


def test_same_offset_without_a_source_name_is_only_aligned_now():
    r = tz.assess(_src(0), _tgt("UTC", 0), {}, target_engine="postgresql", now=JAN)
    assert r["status"] == "aligned_now"
    assert any("JDBC" in n for n in r["notes"])         # client zone unknown, PG note


def test_named_zones_that_keep_the_same_clock_are_aligned():
    r = tz.assess(_src(660), _tgt("Australia/Melbourne", 660),
                  {"source": "Australia/Sydney", "client": "Australia/Sydney"}, now=JAN)
    assert r["status"] == "aligned" and r["notes"] == []


def test_offset_difference_is_a_mismatch():
    r = tz.assess(_src(600), _tgt("UTC", 0), {}, target_engine="mysql", now=JAN)
    assert r["status"] == "mismatch"
    assert "UTC+10:00" in r["checks"][0]["message"]


def test_daylight_saving_only_difference_is_found_with_names():
    # In July Sydney and Brisbane are both +10:00; Sydney moves to +11:00 in October.
    r = tz.assess(_src(600), _tgt("Australia/Brisbane", 600),
                  {"source": "Australia/Sydney"}, now=JUL)
    assert r["status"] == "mismatch"
    assert "daylight saving" in r["checks"][0]["message"]


def test_client_zone_is_compared_with_the_source_server():
    # GitHub issue #6: both servers in UTC, the session in Sydney.
    r = tz.assess(_src(0), _tgt("UTC", 0), {"source": "UTC", "client": "Australia/Sydney"},
                  now=JAN)
    assert r["status"] == "mismatch"
    assert [c["pair"] for c in r["checks"] if c["status"] == "mismatch"] == ["source-client"]


def test_wrong_or_unknown_configured_names_fall_back_to_the_offset():
    r = tz.assess(_src(0), _tgt("UTC", 0), {"source": "Australia/Sydney"}, now=JAN)
    assert r["source"]["name"] is None and "server reports UTC+00:00" in r["notes"][0]
    assert r["status"] == "aligned_now"
    r = tz.assess(_src(0), _tgt("UTC", 0), {"source": "Nowhere/Land"}, now=JAN)
    assert "not a known time zone" in r["notes"][0]


def test_unknown_offset_is_reported_as_unknown():
    r = tz.assess(_src(None), _tgt("UTC", 0), {}, now=JAN)
    assert r["status"] == "unknown"


def test_decision_options_carry_the_zone_per_target():
    r = tz.assess(_src(660), _tgt("UTC", 0), {"source": "Australia/Sydney"}, now=JAN)
    pg = {o["id"]: o["label"] for o in tz.decision_options(r, "postgresql")}
    my = {o["id"]: o["label"] for o in tz.decision_options(r, "mysql")}
    assert list(pg) == ["align", "utc", "explicit", "accept"]
    assert "timezone parameter to Australia/Sydney" in pg["align"]
    assert "AT TIME ZONE 'Australia/Sydney'" in pg["explicit"]
    assert "CONVERT_TZ" in my["explicit"] and "AT TIME ZONE" not in my["explicit"]
    # Standard kind options keep the same ids, so questionnaire policies resolve either.
    assert [o["id"] for o in dec.standard(tz.KIND)["options"]] == list(pg)


def test_safe_zone_name():
    assert tz.safe_zone_name(" America/New_York ") == "America/New_York"
    assert tz.safe_zone_name("+05:30") == "+05:30"
    for bad in ("UTC'; DROP TABLE t; --", "", "a b"):
        with pytest.raises(ValueError):
            tz.safe_zone_name(bad)


# ---- recording the decision ---------------------------------------------------------

@pytest.fixture()
def env(tmp_path, monkeypatch):
    mig = tmp_path / "migrations"
    monkeypatch.setenv("DBMIG_MIGRATIONS_DIR", str(mig))
    monkeypatch.setenv("CONN_FILE", str(tmp_path / "none-connections.yaml"))
    cfg = tmp_path / "migration-config.yaml"
    cfg.write_text(yaml.safe_dump({"project": "p1", "scope": {"schemas": ["APP"]}}))
    monkeypatch.setenv("MIGRATION_CONFIG", str(cfg))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    ws = mig / "p1"
    (ws / "01-assessment").mkdir(parents=True)
    return ws


def test_mismatch_raises_then_alignment_withdraws(env):
    bad = tz.assess(_src(600), _tgt("UTC", 0), {}, target_engine="postgresql", now=JAN)
    d = tz.record("p1", bad, "postgresql")
    assert d["kind"] == tz.KIND and d["status"] == "open" and d["phase"] == "inception"
    assert "UTC+10:00" in d["detail"]
    assert tz.record("p1", bad, "postgresql")["id"] == d["id"]          # no duplicate
    good = tz.assess(_src(0), _tgt("UTC", 0), {}, now=JAN)
    assert tz.record("p1", good, "postgresql") is None
    proj = load(env)
    assert [x["status"] for x in proj.decisions] == ["withdrawn"]


def test_questionnaire_policy_answers_the_decision(env):
    proj = load(env)
    proj.data["policies"] = {"time_zone_handling": {
        "choice": "A", "resolves": {tz.KIND: "align"}, "by": "Sam", "via": "questionnaire"}}
    proj.save()
    bad = tz.assess(_src(600), _tgt("UTC", 0), {}, now=JAN)
    d = tz.record("p1", bad, "postgresql")
    assert d["status"] == "decided" and d["choice"] == "align" and d["via"] == "questionnaire"


# ---- engine hooks ---------------------------------------------------------------------

class _Rec:
    """Stands in for an adapter's connection-level helpers."""

    def __init__(self, scalars=None, rows=None):
        self.sql, self.scalars, self.rows = [], list(scalars or []), rows or []

    def scalar(self, sql, params=None):
        self.sql.append((sql, params))
        return self.scalars.pop(0) if self.scalars else None

    def execute(self, sql, params=None):
        self.sql.append((sql, params))

    def fetch(self, sql, params=None):
        self.sql.append((sql, params))
        return ["a", "b", "c"], self.rows

    def commit(self):
        self.sql.append(("COMMIT", None))

    def rollback(self):
        pass


def _eng(cls, rec, **extra):
    e = object.__new__(cls)
    for name in ("scalar", "execute", "fetch", "commit", "rollback"):
        setattr(e, name, getattr(rec, name))
    for k, v in extra.items():
        setattr(e, k, v)
    return e


def test_oracle_reads_systimestamp_offset_and_validates_session_zone():
    rec = _Rec(scalars=[-210])
    e = _eng(OracleEngine, rec)
    assert e.server_time_zone()["offset_minutes"] == -210
    assert "SYSTIMESTAMP" in rec.sql[0][0]
    assert e.set_session_time_zone("Australia/Sydney")
    sql, params = rec.sql[-1]
    assert "DBMS_ASSERT.ENQUOTE_LITERAL(:z)" in sql and params == {"z": "Australia/Sydney"}
    with pytest.raises(ValueError):
        e.set_session_time_zone("x'; DROP USER y")


def test_sqlserver_offset_and_version_gated_zone_name():
    rec = _Rec(scalars=[600, "(UTC+10:00) Canberra, Melbourne, Sydney"])
    e = _eng(SQLServerEngine, rec, major_version=lambda: 16)
    r = e.server_time_zone()
    assert r["offset_minutes"] == 600 and "Canberra" in r["hint"]
    rec = _Rec(scalars=[600])
    e = _eng(SQLServerEngine, rec, major_version=lambda: 10)       # SQL Server 2008
    e.server_time_zone()
    assert len(rec.sql) == 1 and "SYSDATETIMEOFFSET" in rec.sql[0][0]
    assert e.set_session_time_zone("UTC") is False                 # no session zone


def test_postgresql_reads_reset_zone_and_binds_the_session_zone():
    rec = _Rec(scalars=["Australia/Sydney", 660])
    e = _eng(PostgreSQLEngine, rec)
    r = e.server_time_zone()
    assert r == {**r, "name": "Australia/Sydney", "offset_minutes": 660}
    assert rec.sql[1][1] == {"z": "Australia/Sydney"}
    e.set_session_time_zone("America/New_York")
    assert rec.sql[-2] == ("SELECT set_config('TimeZone', %(z)s, false)", {"z": "America/New_York"})
    assert rec.sql[-1][0] == "COMMIT"


def test_mysql_system_zone_and_bound_session_zone():
    e = _eng(MySQLEngine, _Rec(rows=[("SYSTEM", "UTC", 0)]))
    assert e.server_time_zone()["name"] == "UTC"
    rec = _Rec(rows=[("Australia/Sydney", "UTC", 660)])
    e = _eng(MySQLEngine, rec)
    assert e.server_time_zone()["name"] == "Australia/Sydney"
    e.set_session_time_zone("+10:00")
    assert rec.sql[-1] == ("SET time_zone = %(z)s", {"z": "+10:00"})


def test_server_time_construct_hints():
    pg = detect_constructs("v := SYSDATE - 1;", "oracle-to-postgresql")
    my = detect_constructs("v := SYSDATE - 1;", "oracle-to-mysql")
    assert any("statement_timestamp()::timestamp(0)" in h and "clock_timestamp" in h for h in pg)
    assert any("never MySQL SYSDATE()" in h for h in my)
    assert any("statement_timestamp()::timestamp(3)" in h
               for h in detect_constructs("SET @d = GETDATE()", "sqlserver-to-postgresql"))
