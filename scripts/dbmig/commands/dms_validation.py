"""``dbmig dms-validation`` — AWS DMS validation-only task as a second value check.

The toolkit's own check is ``dbmig compare`` (partitioned, parallel, no AWS
resources). This command is for users who already run AWS DMS: DMS compares the
rows itself and the toolkit only prepares the task and reads the result back. The
toolkit makes **no AWS API calls**; the user runs the ``aws dms`` commands.

``prepare`` writes ``03-validation/dms-validation/<S>/``:

* ``task-settings.json`` — ``ValidationOnly`` full-load task (``TargetTablePrepMode:
  DO_NOTHING``), tuned from the same ``testing.equivalence.values`` block as
  ``compare`` (``PartitionSize``, ``ThreadCount``, ``TableFailureMaxCount``,
  ``FailureMaxCount``, LOB settings), ``HandleCollationDiff`` on, control tables in
  ``awsdms_control``;
* ``table-mappings.json`` — one selection rule per table in scope, a rename of the
  source schema to the target schema and ``convert-lowercase`` for tables and
  columns (a ``DO_NOTHING`` task otherwise looks for upper-case Oracle names on the
  target and validates nothing), plus every SQL rule from ``value-rules-<S>.yaml``
  as an ``override-validation-function`` rule;
* ``README.md`` — prerequisites and the exact ``aws dms`` commands, and what DMS
  cannot check here (LONG columns, tables without a key, comparator rules).

``import`` reads the exported ``describe-table-statistics`` JSON and the task's rows
in ``awsdms_validation_failures_v1`` on the target (read-only, through the toolkit's
own target connection), and writes them into ``reconcile_report-<S>.yaml`` as the
``values`` block with ``strategy: dms`` — so the validation gate, the follow-up log
and the review site treat both checks the same.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from .. import config, console, engines, followup as fu
from .. import reconcile_values as rv
from .. import value_check as vc
from .. import value_rules as vr
from ..connections import load_pair

CONTROL_SCHEMA = "awsdms_control"
# DMS 3.6.1+ writes awsdms_validation_failures_v2 (all tasks, with resync columns);
# earlier versions awsdms_validation_failures_v1. Both are read, v2 first.
FAILURES_TABLES = ("awsdms_validation_failures_v2", "awsdms_validation_failures_v1")
SCOPE_FILE = "dms-scope.json"
# Source column types DMS validation cannot compare (LONG is documented; LONG RAW
# ended in "Table error: Validation query execution failure" on DMS 3.6.1).
_DMS_NO_VALUE_TYPES = ("LONG", "LONG RAW")
# Key column types DMS does not accept as a validation key (it reports "No primary key").
_DMS_NO_KEY_TYPES = ("CLOB", "NCLOB", "BLOB", "RAW", "LONG RAW", "BINARY", "VARBINARY", "IMAGE")

# describe-table-statistics ValidationState -> the values-block status.
_STATE = {
    "validated": rv.MATCH,
    "mismatched records": rv.MISMATCH,
    "suspended records": rv.MISMATCH,
    "no primary key": rv.SKIPPED,
    "not enabled": rv.SKIPPED,
    "table error": "error",
    "error": "error",
}
_KIND = {"RECORD_DIFF": "value", "MISSING_TARGET": "missing_in_target",
         "MISSING_SOURCE": "extra_in_target", "TABLE_WARNING": "table_warning"}


def out_dir(project: str, schema: str) -> Path:
    return config.workspace_dir(project) / "03-validation" / "dms-validation" / schema.upper()


def task_id(project: str, schema: str) -> str:
    """Replication task identifier: letters, digits and hyphens, starts with a
    letter, at most 255 characters, no double hyphen or trailing hyphen."""
    raw = f"dbmig-val-{project}-{schema}".lower()
    out = "".join(c if c.isalnum() else "-" for c in raw)
    while "--" in out:
        out = out.replace("--", "-")
    return out.strip("-")[:255]


# ---- prepare -------------------------------------------------------------------

def task_settings(s: vc.Settings) -> Dict[str, Any]:
    vs: Dict[str, Any] = {
        "EnableValidation": True,
        "ValidationOnly": True,
        "ThreadCount": s.workers,
        "PartitionSize": s.partition_size,
        "TableFailureMaxCount": s.table_failure_max,
        "FailureMaxCount": s.failure_max,
        "HandleCollationDiff": True,
    }
    if s.lob == "skip":
        vs["SkipLobColumns"] = True
    elif s.lob_prefix:
        vs["ValidationPartialLobSize"] = s.lob_prefix // 1024
    return {
        "TargetMetadata": {"TargetSchema": ""},
        "FullLoadSettings": {"TargetTablePrepMode": "DO_NOTHING"},
        "ControlTablesSettings": {"ControlSchema": CONTROL_SCHEMA},
        "Logging": {"EnableLogging": True},
        "ValidationSettings": vs,
    }


def table_mappings(src_schema: str, tgt_schema: str, tables: List[str],
                   rules: List[vr.Rule], columns: Dict[str, List[str]],
                   keys: Dict[str, List[str]]) -> Tuple[Dict[str, Any], List[str]]:
    """Selection + transformation + validation rules, and notes on rules DMS
    cannot express. ``columns`` / ``keys`` are the source columns / key columns
    per table (rules are matched against them as ``compare`` does)."""
    out: List[Dict[str, Any]] = []
    notes: List[str] = []
    n = 0

    def add(rule: Dict[str, Any]) -> None:
        nonlocal n
        n += 1
        out.append({"rule-type": rule.pop("rule-type"), "rule-id": str(n),
                    "rule-name": str(n), **rule})

    for t in tables:
        add({"rule-type": "selection",
             "object-locator": {"schema-name": src_schema, "table-name": t},
             "rule-action": "include"})
    add({"rule-type": "transformation", "rule-target": "schema",
         "object-locator": {"schema-name": src_schema},
         "rule-action": "rename", "value": tgt_schema})
    add({"rule-type": "transformation", "rule-target": "table",
         "object-locator": {"schema-name": src_schema, "table-name": "%"},
         "rule-action": "convert-lowercase"})
    add({"rule-type": "transformation", "rule-target": "column",
         "object-locator": {"schema-name": src_schema, "table-name": "%", "column-name": "%"},
         "rule-action": "convert-lowercase"})
    for t in tables:
        for c in columns.get(t, []):
            rule = vr.rule_for(rules, t, c)
            if rule is None:
                continue
            if c.upper() in {k.upper() for k in keys.get(t, [])}:
                notes.append(f"{t}.{c}: rule {rule.id!r} is on a key column; neither check "
                             "applies it")
                continue
            if rule.source is not None:
                # DMS names the placeholder ${column-name}.
                add({"rule-type": "validation", "rule-target": "column",
                     "object-locator": {"schema-name": src_schema, "table-name": t,
                                        "column-name": c},
                     "rule-action": "override-validation-function",
                     "source-function": rule.source.replace("${column}", "${column-name}"),
                     "target-function": rule.target.replace("${column}", "${column-name}")})
            if rule.compare or rule.ignore:
                what = "compare: ignore" if rule.ignore else \
                    "compare: " + ", ".join(f"{k}={v}" for k, v in rule.compare.items())
                notes.append(f"{t}.{c}: rule {rule.id!r} ({what}) has no DMS equivalent; DMS "
                             "compares this column as is. Write it as source/target SQL to "
                             "have both checks apply it.")
    return {"rules": out}, notes


def _readme(project: str, src_schema: str, tgt_schema: str, tid: str, tables: List[str],
            notes: List[str], pair: str) -> str:
    d = f"migrations/{project}/03-validation/dms-validation/{src_schema}"
    lines = [
        f"# AWS DMS validation-only task — {src_schema} → {tgt_schema}",
        "",
        "Generated by `./dbmig dms-validation prepare`. DMS compares every row of the "
        f"{len(tables)} table(s) below between the source and the target; nothing is "
        "migrated. The toolkit makes no AWS calls: run the commands yourself, then import "
        "the result. **AI-generated; review before use, and run it in a non-production "
        "environment first.**",
        "",
        "## Before you run it",
        "",
        "- A DMS replication instance (engine 3.5.4 or later) that reaches both databases, "
        "and a source and a target endpoint (credentials in AWS Secrets Manager).",
        "- **The task writes to the target:** DMS creates the schema "
        f"`{CONTROL_SCHEMA}` and its control tables there. Treat it as a gated target "
        "write; the target endpoint user needs CREATE on the database.",
    ]
    if pair.startswith("oracle"):
        lines.append("- Oracle source: `GRANT EXECUTE ON SYS.DBMS_CRYPTO TO <endpoint user>;` "
                     "(DMS hashes LOBs with it).")
    if pair.endswith("postgresql"):
        lines.append("- PostgreSQL target: `CREATE EXTENSION IF NOT EXISTS pgcrypto;` in the "
                     "target database (DMS 3.5.4+ group-level validation for Oracle / SQL "
                     "Server → PostgreSQL uses it).")
    lines += [
        "- Run it when nothing writes to the source or target tables: a full-load "
        "validation-only task reports rows changed during the run as failures.",
        "",
        "## Commands",
        "",
        "```bash",
        f"cd {d}",
        "RI=<replication-instance-arn>; SRC=<source-endpoint-arn>; TGT=<target-endpoint-arn>",
        f"aws dms create-replication-task --replication-task-identifier {tid} \\",
        "    --migration-type full-load --replication-instance-arn $RI \\",
        "    --source-endpoint-arn $SRC --target-endpoint-arn $TGT \\",
        "    --replication-task-settings file://task-settings.json \\",
        "    --table-mappings file://table-mappings.json",
        f"TASK=$(aws dms describe-replication-tasks --filters Name=replication-task-id,Values={tid} \\",
        "    --query 'ReplicationTasks[0].ReplicationTaskArn' --output text)",
        "aws dms wait replication-task-ready --filters Name=replication-task-arn,Values=$TASK",
        "aws dms start-replication-task --replication-task-arn $TASK "
        "--start-replication-task-type start-replication",
        "# wait until it stops (the replication-task-stopped waiter fails on 'starting')",
        "until [ \"$(aws dms describe-replication-tasks --filters "
        "Name=replication-task-arn,Values=$TASK --query 'ReplicationTasks[0].Status' "
        "--output text)\" = stopped ]; do sleep 15; done",
        "aws dms describe-table-statistics --replication-task-arn $TASK --output json "
        "> table-statistics.json",
        "cd - && ./dbmig dms-validation import --schema " + src_schema
        + f" --project {project} --stats {d}/table-statistics.json --task-id \"${{TASK##*:}}\"",
        "```",
        "",
        "Re-running: delete the task (`aws dms delete-replication-task --replication-task-arn "
        "$TASK`) and create it again; `ValidationOnly` cannot be changed on an existing task.",
        "",
        "## What DMS does not check here",
        "",
        "- Oracle `LONG` columns (not supported by DMS validation); `dbmig compare` checks them.",
        "- Tables without a primary key or NOT NULL unique key (`No primary key`).",
        "- Key columns of type CLOB/BLOB, or unbounded text keys.",
    ]
    lines += [f"- {n}" for n in notes]
    lines += ["", "## Tables", ""] + [f"- {t}" for t in tables] + [""]
    return "\n".join(lines)


def prepare(args) -> int:
    try:
        mig = config.load_migration_config()
        ws = config.workspace_dir(args.project) / "03-validation"
        rules = vr.load_rules(ws, args.schema)
        s = vc.settings_from(mig, args, rules)
        pair = load_pair()
        source = engines.get_source_engine(pair)
    except (config.ConfigError, vr.RuleError, ValueError) as exc:
        console.err(str(exc))
        return 2
    src_schema = args.schema.upper()
    tgt_schema = config.resolve_target_schema(args)
    only = [t.strip() for t in args.tables.split(",")] if getattr(args, "tables", None) else None
    columns: Dict[str, List[str]] = {}
    keys: Dict[str, List[str]] = {}
    unsupported: Dict[str, str] = {}
    json_cols: List[str] = []
    try:
        tables = source.list_tables(args.schema, only=only)
        if not only:                         # --tables (explicit) wins over scope filters
            sf = config.scope_filter()
            tables, dropped = sf.split(tables)
            config.note_scope(sf, dropped, "table")
        for t in tables:
            typed = source.table_columns(src_schema, t)
            types = {c.upper(): str(ty).upper() for c, ty in typed}
            columns[t] = [c for c, _ in typed]
            keys[t] = source.primary_key_columns(src_schema, t) or \
                (getattr(source, "unique_key_columns", lambda *_: [])(src_schema, t))
            why = [f"{c} is {ty}" for c, ty in typed if str(ty).upper() in _DMS_NO_VALUE_TYPES]
            why += [f"key {k} is {types.get(k.upper())}" for k in keys[t]
                    if types.get(k.upper(), "").split("(")[0] in _DMS_NO_KEY_TYPES]
            if not keys[t]:
                why.append("no primary key or NOT NULL unique key")
            if why:
                unsupported[t] = "; ".join(why)
    finally:
        source.close()
    if not tables:
        console.warn("no tables in scope")
        return 0
    try:
        target = engines.get_target_engine(pair)
        try:
            for t in tables:
                for c, ty in target.column_data_types(tgt_schema, t.lower()).items():
                    if ty in ("json", "jsonb"):
                        json_cols.append(f"{t}.{c.upper()}")
        finally:
            target.close()
    except Exception as exc:  # noqa: BLE001
        console.warn(f"could not read target column types ({exc}); JSON columns not listed")
    mappings, notes = table_mappings(src_schema, tgt_schema, tables, rules, columns, keys)
    if json_cols:
        notes.insert(0, "JSON column(s) on the target: DMS compares them as text, so key "
                        "order or spacing differences (jsonb reorders keys) are reported as "
                        "RECORD_DIFF although the JSON is equal; dbmig compare normalises "
                        "JSON: " + ", ".join(json_cols))
    for t, why in unsupported.items():
        notes.insert(0, f"{t}: DMS will not validate it ({why}); dbmig compare does")
    d = out_dir(args.project, args.schema)
    d.mkdir(parents=True, exist_ok=True)
    tid = task_id(args.project, args.schema)
    (d / "task-settings.json").write_text(json.dumps(task_settings(s), indent=2) + "\n")
    (d / "table-mappings.json").write_text(json.dumps(mappings, indent=2) + "\n")
    (d / SCOPE_FILE).write_text(json.dumps({"task_id": tid, "unsupported": unsupported,
                                            "json_columns": json_cols}, indent=2) + "\n")
    (d / "README.md").write_text(_readme(args.project, src_schema, tgt_schema, tid, tables,
                                         notes, _pair_name(pair)))
    n_val = sum(1 for r in mappings["rules"] if r["rule-type"] == "validation")
    console.ok(f"DMS validation-only task files for {len(tables)} table(s) "
               f"({n_val} override rule(s)) → {d}")
    for n in notes:
        console.warn(n)
    console.info(f"next: follow {d / 'README.md'} (task id {tid}); the task creates "
                 f"{CONTROL_SCHEMA} on the target")
    return 0


def _pair_name(pair) -> str:
    """``oracle-to-postgresql`` style name from the loaded connection pair."""
    def eng(side: str) -> str:
        c = pair.get(side) if isinstance(pair, dict) else None
        e = getattr(c, "engine", None) or (c.get("engine") if isinstance(c, dict) else "")
        return str(e or "").lower()
    return f"{eng('source')}-to-{eng('target')}"


# ---- import --------------------------------------------------------------------

def parse_key(text: Any) -> List[Any]:
    """``{"key": ["3451491"]}`` -> ``["3451491"]`` (DMS writes the key as JSON)."""
    try:
        v = json.loads(text) if isinstance(text, str) else text
    except ValueError:
        return [text]
    if isinstance(v, dict):
        v = v.get("key", v)
    return list(v) if isinstance(v, (list, tuple)) else [v]


def parse_details(text: Any) -> List[Tuple[str, Any, Any]]:
    """``[[{'COL': 'src'}, {'COL': 'tgt'}],]`` -> ``[(COL, src, tgt), ...]``. DMS
    writes Python-literal text, not strict JSON; anything unparsable gives []."""
    if not text:
        return []
    try:
        v = ast.literal_eval(str(text).strip())
    except (ValueError, SyntaxError):
        try:
            v = json.loads(text)
        except ValueError:
            return []
    out: List[Tuple[str, Any, Any]] = []
    for pair in v if isinstance(v, (list, tuple)) else []:
        if isinstance(pair, (list, tuple)) and len(pair) == 2 \
                and isinstance(pair[0], dict) and isinstance(pair[1], dict):
            # One column per pair; the two sides name it in their own case (source
            # 'V', target 'v' after convert-lowercase), so pair them by position.
            for (sc, sv), (_tc, tv) in zip(pair[0].items(), pair[1].items()):
                out.append((str(sc), sv, tv))
    return out


def failures(target, task: str) -> List[Dict[str, Any]]:
    """The task's rows in the DMS failures table, read-only. The table and column
    name case depends on the engine, so both are looked up."""
    _, found = target.fetch(
        "SELECT table_schema, table_name FROM information_schema.tables "
        "WHERE lower(table_name) IN (%s, %s)", FAILURES_TABLES)
    if not found:
        return []
    found = sorted(found, key=lambda r: FAILURES_TABLES.index(str(r[1]).lower()))
    sch, tab = found[0]
    q = (lambda x: '"' + str(x).replace('"', '""') + '"') \
        if type(target).__name__.startswith("PostgreSQL") else \
        (lambda x: "`" + str(x).replace("`", "``") + "`")
    cols, rows = target.fetch(f"SELECT * FROM {q(sch)}.{q(tab)}")  # nosec B608
    names = [str(c).lower() for c in cols]
    out = []
    for r in rows:
        d = dict(zip(names, r))
        if str(d.get("task_name") or "") == task:
            out.append(d)
    return out


def values_from_dms(stat: Dict[str, Any], fails: List[Dict[str, Any]], task: str,
                    redact: bool, keep: int, unsupported: Optional[str] = None) -> Dict[str, Any]:
    """The values block for one table. ``unsupported`` (from ``prepare``) explains
    why DMS cannot check this table; its error / no-key states then mean "not
    checked by DMS" (skipped, with the reason) instead of an error."""
    state = str(stat.get("ValidationState") or "").strip()
    status = _STATE.get(state.lower())
    v: Dict[str, Any] = {"strategy": "dms", "checked": "full", "dms_task": task,
                         "dms_state": state}
    if unsupported and status in ("error", rv.SKIPPED):
        v.update(status=rv.SKIPPED, reason=f"DMS cannot validate it: {unsupported} "
                                           f"(DMS state: {state}); use dbmig compare")
        return v
    if status is None:
        v.update(status="error", error=f"DMS validation not finished (state: {state or 'none'})")
        return v
    v["status"] = status
    if status == rv.SKIPPED:
        v["reason"] = f"DMS: {state}"
    if status == "error":
        v["error"] = f"DMS validation state: {state}"
    failed = int(stat.get("ValidationFailedRecords") or 0)
    suspended = int(stat.get("ValidationSuspendedRecords") or 0)
    v["mismatched_rows"] = failed + suspended
    if suspended or state.lower() == "suspended records":
        v["suspended"] = True
    kinds: Dict[str, int] = {}
    records: List[Dict[str, Any]] = []
    warnings = [str(f.get("details") or "").strip("'\" ") for f in fails
                if str(f.get("failure_type") or "").upper() == "TABLE_WARNING"]
    if warnings:
        v["dms_warnings"] = sorted(set(warnings))
    for f in fails:
        if str(f.get("failure_type") or "").upper() == "TABLE_WARNING":
            continue
        kind = _KIND.get(str(f.get("failure_type") or "").upper(), "value")
        kinds[kind] = kinds.get(kind, 0) + 1
        if len(records) >= keep:
            continue
        rec: Dict[str, Any] = {"key": parse_key(f.get("key")), "kind": kind}
        diffs = parse_details(f.get("details"))
        rec["column"] = diffs[0][0] if diffs else None
        if diffs and not redact:
            rec["source"], rec["target"] = rv.show(diffs[0][1]), rv.show(diffs[0][2])
            if len(diffs) > 1:
                rec["also"] = [d[0] for d in diffs[1:]]
        records.append(rec)
    if kinds:
        v["kinds"] = kinds
    if status == rv.MATCH and (failed or suspended or records):
        v["status"] = rv.MISMATCH
    if records:
        v["first"] = records[0]
        v["records"] = records
    return v


def _stat_for(stats: List[Dict[str, Any]], table: str, src: str, tgt: str):
    for st in stats:
        if str(st.get("TableName", "")).lower() == table.lower() and \
                str(st.get("SchemaName", "")).lower() in (src.lower(), tgt.lower()):
            return st
    return None


def import_(args) -> int:
    ws = config.workspace_dir(args.project) / "03-validation"
    src_schema = args.schema.upper()
    rep_path = ws / config.manifest_file("reconcile_report", args.schema)
    if not rep_path.exists():
        console.err(f"{rep_path.name} not found: run ./dbmig compare --schema {args.schema} "
                    f"--project {args.project} --values off first (row counts)")
        return 2
    try:
        data = json.loads(Path(args.stats).expanduser().read_text())
    except (OSError, ValueError) as exc:
        console.err(f"cannot read {args.stats}: {exc}")
        return 2
    stats = data.get("TableStatistics") or []
    task = (getattr(args, "task_id", None) or "").strip() or \
        str(data.get("ReplicationTaskArn") or "").rsplit(":", 1)[-1]
    if not task:
        console.err("pass --task-id: the task's resource id, the last part of its ARN "
                    "(describe-table-statistics output does not include it)")
        return 2
    mig = config.load_migration_config()
    mode = fu.resolve_mode(args, mig)
    keep = int((((mig.get("testing") or {}).get("equivalence") or {}).get("values") or {})
               .get("table_failure_max") or 1000)
    redact = bool(getattr(args, "redact", False))
    tgt_schema = config.resolve_target_schema(args)
    target = engines.get_target_engine(load_pair())
    try:
        fails = failures(target, task)
    finally:
        target.close()
    scope_p = out_dir(args.project, args.schema) / SCOPE_FILE
    scope = json.loads(scope_p.read_text()) if scope_p.exists() else {}
    report = yaml.safe_load(rep_path.read_text()) or {}
    followup = fu.FollowUp(args.project)
    vresults: Dict[str, Dict[str, Any]] = {}
    for entry in report.get("results") or []:
        t = str(entry.get("table"))
        st = _stat_for(stats, t, src_schema, tgt_schema)
        if st is None:
            continue
        mine = [f for f in fails if str(f.get("table_name") or "").lower() == t.lower()]
        v = values_from_dms(st, mine, task, redact, keep,
                            unsupported=(scope.get("unsupported") or {}).get(t))
        vresults[t] = v
        entry["values"] = {k: x for k, x in v.items() if k != "records"}
        counts_ok = entry.get("source_rows") == entry.get("target_rows")
        if v["status"] == rv.MISMATCH:
            entry["status"] = "mismatch"
            fu.handle_failure(mode, followup, phase="validation", kind="value_mismatch",
                              obj=t, detail=f"DMS: {v.get('mismatched_rows')} row(s) failed "
                                            f"validation ({v.get('dms_state')})")
            console.err(f"{t}: DMS {v['dms_state']}: {v.get('mismatched_rows')} row(s)")
        elif v["status"] == "error":
            entry["status"] = "error"
            entry["error"] = v.get("error")
            console.err(f"{t}: {v['error']}")
        else:
            entry["status"] = "match" if counts_ok else entry.get("status", "mismatch")
            (console.item_ok if v["status"] == rv.MATCH else console.warn)(
                f"{t}: DMS {v['dms_state']}")
    missing = [str(e.get("table")) for e in report.get("results") or []
               if str(e.get("table")) not in vresults]
    report["values"] = "dms"
    report["dms_task"] = task
    rep_path.write_text(yaml.safe_dump(report, sort_keys=False))
    vc.write_details(ws / f"value-mismatches-{src_schema}.yaml", vresults)
    ok = [t for t, v in vresults.items() if v["status"] == rv.MATCH]
    n = followup.resolve("value_mismatch", ok, note="DMS validated the table")
    console.flush_items("03-validation/reconcile_report-<SCHEMA>.yaml")
    console.heading("DMS validation import")
    console.ok(f"{len(ok)}/{len(vresults)} table(s) validated by DMS task {task}"
               + (f"; {n} follow-up item(s) resolved" if n else ""))
    if missing:
        console.warn("no DMS statistics for: " + ", ".join(missing)
                     + " (not in the task, or the task did not reach them)")
    if any(v["status"] != rv.MATCH for v in vresults.values()) and mode == fu.INTERACTIVE:
        return 1
    return 0


def run(args) -> int:
    if args.dms_action == "prepare":
        return prepare(args)
    return import_(args)
