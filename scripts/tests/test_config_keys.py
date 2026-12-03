"""Config keys: every documented key is implemented, unknown keys are reported, and the
target-schema mapping and scope filters behave as the templates describe."""
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from dbmig import config, console
from dbmig import questionnaire as qn

ROOT = Path(__file__).resolve().parents[2]
PAIRS = ["oracle-to-postgresql", "oracle-to-mysql", "sqlserver-to-postgresql",
         "sqlserver-to-mysql"]


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """Write a migration-config.yaml in tmp and point dbmig at it."""
    def _write(data):
        p = tmp_path / "migration-config.yaml"
        p.write_text(yaml.safe_dump(data))
        monkeypatch.setenv("MIGRATION_CONFIG", str(p))
        monkeypatch.setenv("DBMIG_MIGRATIONS_DIR", str(tmp_path / "migrations"))
        config._warned_paths.discard(str(p.resolve()))
        return p
    return _write


# ---- documented keys are known keys ------------------------------------------

def test_template_keys_are_all_implemented():
    data = yaml.safe_load((ROOT / "templates/migration-config.example.yaml").read_text())
    assert config.unknown_keys(data, config.MIGRATION_CONFIG_KEYS) == []
    for sample in sorted(ROOT.glob("sample-run-*/sample_migration-config.yaml")):
        d = yaml.safe_load(sample.read_text())
        assert config.unknown_keys(d, config.MIGRATION_CONFIG_KEYS) == [], sample.parent.name
    conn = yaml.safe_load((ROOT / "templates/connections.example.yaml").read_text())
    for side in ("source", "target"):
        assert set(conn[side]) <= config.CONNECTION_KEYS, side


@pytest.mark.parametrize("pair", PAIRS)
def test_questionnaire_writes_only_known_keys(pair):
    known_conn = {s: {k: None for k in config.CONNECTION_KEYS} for s in ("source", "target")}
    for _, q in qn._questions(qn.load_sections(pair)):
        for w in q.get("writes_to") or []:
            if w.startswith("config:"):
                tree, path = config.MIGRATION_CONFIG_KEYS, w[7:]
            elif w.startswith("connections:"):
                tree, path = known_conn, w[12:]
            else:
                continue
            d: dict = {}
            cur = d
            parts = path.split(".")
            for part in parts[:-1]:
                cur = cur.setdefault(part, {})
            cur[parts[-1]] = "x"
            assert config.unknown_keys(d, tree) == [], f"{q['id']} writes unknown {w}"


@pytest.mark.parametrize("pair", PAIRS)
def test_questionnaire_options_parse_cleanly(pair):
    # An unquoted comma in a flow-mapping label ("label: Schema, code and data") silently
    # becomes an extra key and truncates the label.
    allowed = {"id", "value", "label", "recommended", "guidance", "resolves"}
    for _, q in qn._questions(qn.load_sections(pair)):
        for o in q.get("options") or []:
            assert set(o) <= allowed, f"{q['id']} option {o.get('id')}: {set(o) - allowed}"


def test_unknown_and_removed_keys_warn(cfg, capsys):
    cfg({"scope": {"schemas": ["APP"], "object_types": ["tables"]},
         "testing": {"data_volume": "sample", "typo_key": 1}})
    config.load_migration_config()
    out = capsys.readouterr().out
    assert "not supported, no effect — remove: scope.object_types (" in out
    assert "; testing.data_volume (" in out
    assert "unknown key(s) ignored: testing.typo_key" in out
    config.load_migration_config()                       # warned once per run
    assert "not supported" not in capsys.readouterr().out


def test_target_schemas_is_free_form():
    data = {"scope": {"target_schemas": {"APP": "app_v2", "BILLING": "bill"}}}
    assert config.unknown_keys(data, config.MIGRATION_CONFIG_KEYS) == []


# ---- target schema mapping -------------------------------------------------------

def test_target_schema_precedence(cfg, tmp_path):
    cfg({"scope": {"schemas": ["APP", "HR"], "target_schemas": {"app": "App_V2"}}})
    a = SimpleNamespace(schema="APP", project="p", target_schema=None)
    assert config.resolve_target_schema(a) == "app_v2"           # config mapping
    a.target_schema = "Override"
    assert config.resolve_target_schema(a) == "override"         # --target-schema wins
    assert config.resolve_target_schema(SimpleNamespace(schema="HR", project="p",
                                                        target_schema=None)) == "hr"


def test_target_schema_mapping_reaches_the_conversion_prompt(cfg):
    from dbmig.conversion import prompt_builder as pb
    cfg({"scope": {"target_schemas": {"APP": "app_v2"}}})
    text = pb._instruction("Oracle", "postgresql",
                           target_schema=config.target_schema_for("APP"))
    assert "`app_v2`" in text


def test_questionnaire_map_answer():
    q = {"id": "Q4.5", "key": "target_schemas", "type": "map", "optional": True,
         "default": {}}
    assert qn.interpret(q, "app=app_v2, HR = people", {})["value"] == {"APP": "app_v2",
                                                                       "HR": "people"}
    assert qn.interpret(q, "", {})["value"] == {}
    assert qn.interpret(q, "app", {})["status"] == "invalid"


# ---- scope include / exclude ------------------------------------------------------

def test_scope_filter_like_patterns():
    sf = config.ScopeFilter(include=["ORD%", "cust_"], exclude=["%_TMP", "%BAK"])
    assert sf.active
    assert sf.match("ORDERS") and sf.match("orders")             # case-insensitive
    assert sf.match("CUST1") and not sf.match("CUSTOMERS")       # _ = one character
    assert not sf.match("ORDERS_TMP") and not sf.match("ORD_BAK")
    assert not sf.match("EMP")
    kept, dropped = sf.split([("FUNCTION", "ORD_TOTAL"), ("PACKAGE", "PKG_X")])
    assert kept == [("FUNCTION", "ORD_TOTAL")] and dropped == [("PACKAGE", "PKG_X")]
    assert not config.ScopeFilter().active and config.ScopeFilter().match("ANY")


def test_scope_filter_reads_config(cfg):
    cfg({"scope": {"include": [], "exclude": ["%_TMP"]}})
    sf = config.scope_filter()
    assert sf.match("ORDERS") and not sf.match("ORDERS_TMP")


def test_inventory_drops_out_of_scope_objects(cfg, monkeypatch):
    from dbmig.commands import inventory
    monkeypatch.setattr(console, "info", lambda *a, **k: None)
    cfg({"scope": {"exclude": ["%_TMP"]}})
    data = {
        "object_counts": {"TABLE": 3},
        "tables": [{"name": "ORDERS"}, {"name": "ORDERS_TMP"}, {"name": "CUSTOMERS"}],
        "code_units": [{"type": "PROCEDURE", "name": "LOAD_TMP"}],
        "domain_indexes": [{"table": "ORDERS_TMP", "index": "IX"}],
        "decision_items": [{"object": "APP.ORDERS_TMP", "kind": "oracle_text"},
                           {"object": "APP.CUSTOMERS", "kind": "oracle_text"}],
    }
    inventory._apply_scope(data)
    assert [t["name"] for t in data["tables"]] == ["ORDERS", "CUSTOMERS"]
    assert data["code_units"] == []
    assert data["domain_indexes"] == []
    assert [d["object"] for d in data["decision_items"]] == ["APP.CUSTOMERS"]
    assert data["scope"]["out_of_scope"] == {"tables": ["ORDERS_TMP"],
                                             "code_units": ["LOAD_TMP"]}
    assert data["object_counts"] == {"TABLE": 3}                 # source totals kept
