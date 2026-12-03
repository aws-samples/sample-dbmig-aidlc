"""``dbmig compare`` — reconcile source vs target via adapters.

Counts rows per table on both engines and, when value checking is on, also
compares the VALUES of every row keyed by the primary key (or a NOT NULL unique
key). Row counts alone report a match when a value changed and the count did not.

Value checking follows ``testing.equivalence.column_checksums`` in
migration-config.yaml, one of ``auto | full | sample | off`` (default ``auto``);
``--values`` overrides it for one run. ``auto`` checks every row of a table with at
most ``testing.equivalence.values.auto_full_max_rows`` rows (default 5,000,000) and
a sample of larger tables. A sample reads ``testing.sample_rows_per_table`` rows
spread over up to 10 partitions across the key range.

The check is partitioned and parallel (``dbmig.value_check``): tables are split into
partitions of ``values.partition_size`` rows (default 10,000) and compared by
``values.workers`` processes (default 5), like AWS DMS data validation. How a column
is compared can be changed per column in ``03-validation/value-rules-<S>.yaml``
(``dbmig.value_rules``). Outputs in ``03-validation/``:

* ``reconcile_report-<S>.yaml`` — counts and the value result per table;
* ``value-mismatches-<S>.yaml`` — the mismatched rows (key, column, kind, values;
  ``--redact`` keeps key, column and kind only);
* ``value-rules-<S>.proposed.yaml`` — suggested rules for known patterns (never
  applied by themselves);
* ``value-checks/<S>/<TABLE>.sql`` — the SQL each table's check runs.

Failures are handled per run-mode: silent (default) logs to follow-up and
continues; interactive surfaces via non-zero exit. Richer equivalence tests
(function / procedure parity) are driven by ``dbmig run-tests``.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import yaml

from .. import config, console, engines, followup as fu
from .. import reconcile_values as rv
from .. import value_check as vc
from .. import value_rules as vr
from ..connections import load_pair

AUTO, FULL, SAMPLE, OFF = "auto", "full", "sample", "off"
MODES = (AUTO, FULL, SAMPLE, OFF)
_DEFAULT_AUTO_FULL_MAX_ROWS = 5_000_000


def _equivalence(mig: Dict[str, Any]) -> Dict[str, Any]:
    return ((mig.get("testing") or {}).get("equivalence") or {})


def values_mode(args, mig: Dict[str, Any]) -> str:
    """The value-check mode: ``--values`` if given, else
    ``testing.equivalence.column_checksums`` (default ``auto``).

    Raises ``config.ConfigError`` for anything other than the four modes. YAML reads
    an unquoted ``off`` as boolean false, so ``False`` is accepted as ``off``;
    ``true`` is rejected because it does not say which mode is meant.
    """
    flag = (getattr(args, "values", None) or "").strip().lower()
    if flag:
        if flag not in MODES:
            raise config.ConfigError(f"--values must be one of {', '.join(MODES)}")
        return flag
    raw = _equivalence(mig).get("column_checksums", AUTO)
    if raw is False:
        return OFF
    val = str(raw).strip().lower() if isinstance(raw, str) else None
    if val not in MODES:
        raise config.ConfigError(
            f"testing.equivalence.column_checksums must be one of {', '.join(MODES)} "
            f"(got {raw!r})")
    return val


def auto_full_max_rows(mig: Dict[str, Any]) -> int:
    v = (_equivalence(mig).get("values") or {}).get("auto_full_max_rows")
    return int(v) if v is not None else _DEFAULT_AUTO_FULL_MAX_ROWS


def table_mode(vmode: str, source_rows: int, full_max: int) -> str:
    """Resolve ``auto`` for one table from its (exact) source row count."""
    if vmode != AUTO:
        return vmode
    return FULL if source_rows <= full_max else SAMPLE


def plan_table(source, target, src_schema: str, tgt_schema: str, table: str, *,
               mode: str, source_rows: int, s: vc.Settings) -> Any:
    """A ``value_check.TablePlan``, or a ``{"status": "skipped"/"error", ...}`` dict."""
    # All columns, including computed / virtual ones: migrate-data does not load them
    # (the target generates them), so comparing them checks the target's generation
    # expression, and catches a computed column that became a plain, unloaded one.
    typed = source.table_columns(src_schema, table)
    keys = source.primary_key_columns(src_schema, table)
    key_source = "primary key"
    if not keys:
        uk = getattr(source, "unique_key_columns", None)
        keys = uk(src_schema, table) if uk else []
        key_source = "unique key"
    if not keys:
        return {"status": rv.SKIPPED, "reason": "no primary key or NOT NULL unique key"}
    tgt_table = table.lower()
    _src_cols, tgt_cols, key_idx, _fixed, missing = rv.plan_columns(
        typed, keys, target.target_columns(tgt_schema, tgt_table))
    if missing:
        # Columns are matched by lower-cased name, as migrate-data loads them. A
        # renamed column cannot be paired, so values are not checked (reported and
        # shown as a gate warning), rather than failing the whole table.
        return {"status": rv.SKIPPED,
                "reason": f"column mapping: target has no column(s) {', '.join(missing)}"}
    if not key_idx:
        return {"status": rv.SKIPPED, "reason": "key column not among the data columns"}
    opts, src_exprs, tgt_exprs, used, not_checked = vc.column_options(
        table, typed, target.column_data_types(tgt_schema, tgt_table), s)
    for i in key_idx:
        if opts[i].ignore or opts[i].as_text:
            return {"status": "error",
                    "error": f"a rule cannot change or ignore key column {typed[i][0]}"}
    types = {c.upper(): t for c, t in typed}
    strategy = (vc.RANGE if len(keys) == 1 and vc._is_numeric_type(types.get(keys[0].upper()))
                else vc.KEYSET)
    plan = vc.TablePlan(table=table, src_schema=src_schema, tgt_schema=tgt_schema,
                        tgt_table=tgt_table, typed=typed, tgt_cols=tgt_cols, keys=keys,
                        key_idx=key_idx, opts=opts, src_exprs=src_exprs, tgt_exprs=tgt_exprs,
                        strategy=strategy, mode=mode, key_source=key_source,
                        rules_used=used, not_checked=not_checked)
    vc.plan_partitions(source, plan, source_rows, s)
    return plan


def _values_note(v: Dict[str, Any]) -> str:
    st = v.get("status")
    if st == rv.MATCH:
        how = (f", sample of {v.get('rows_compared', 0):,}" if v.get("checked") == SAMPLE
               else "")
        return (f"values match ({v.get('rows_compared', 0):,} row(s) compared in "
                f"{v.get('partitions_checked', 0):,} partition(s){how})")
    if st == rv.SKIPPED:
        return f"values skipped ({v.get('reason')})"
    if st == "error":
        return f"value check failed: {v.get('error')}"
    f = v.get("first") or {}
    where = f"key {f.get('key')}" + (f", column {f.get('column')}" if f.get("column") else "")
    vals = ""
    if "source" in f or "target" in f:
        vals = f": source={f.get('source')!r} target={f.get('target')!r}"
        if f.get("differs_at"):
            vals += f", first difference at character {f['differs_at']:,}"
    sus = "; check suspended at the failure limit" if v.get("suspended") else ""
    kinds = v.get("kinds") or {}
    if v.get("extra_in_target_not_located"):
        kinds = dict(kinds, extra_in_target=kinds.get("extra_in_target", 0)
                     + v["extra_in_target_not_located"])
    how = ", ".join(f"{k} {n}" for k, n in sorted(kinds.items()) if n)
    return (f"values MISMATCH: {v.get('mismatched_rows')} row(s)"
            + (f" ({how})" if how else "")
            + f"; first at {where} ({f.get('kind')}{vals}){sus}")


def run(args) -> int:
    ws_dir = config.workspace_dir(args.project) / "03-validation"
    try:
        mig = config.load_migration_config()
        vmode = values_mode(args, mig)
        rules = vr.load_rules(ws_dir, args.schema) if vmode != OFF else []
        settings = vc.settings_from(mig, args, rules)
        pair = load_pair()
        source = engines.get_source_engine(pair)
        target = engines.get_target_engine(pair)
    except (config.ConfigError, vr.RuleError, ValueError) as exc:
        console.err(str(exc))
        return 2

    mode = fu.resolve_mode(args, mig)
    followup = fu.FollowUp(args.project)
    full_max = auto_full_max_rows(mig)
    sample_n = settings.sample_n

    tables: Optional[List[str]] = None
    if getattr(args, "tables", None):
        tables = [t.strip() for t in args.tables.split(",") if t.strip()]

    tgt_schema = config.resolve_target_schema(args)
    src_schema = args.schema.upper()
    failures = 0
    results: List[Dict] = []
    plans: List[vc.TablePlan] = []
    vresults: Dict[str, Dict[str, Any]] = {}
    try:
        names = source.list_tables(args.schema, only=tables)
        if not tables:                       # --tables (explicit) wins over scope filters
            sf = config.scope_filter()
            names, dropped = sf.split(names)
            config.note_scope(sf, dropped, "table")
        if not names:
            console.warn("no tables to compare")
            return 0
        what = {OFF: "row counts",
                FULL: "row counts + values (every row)",
                SAMPLE: f"row counts + values (sample of {sample_n:,} rows per table)",
                AUTO: (f"row counts + values (every row up to {full_max:,} rows, "
                       f"a sample of {sample_n:,} above)")}[vmode]
        console.heading(f"Reconciliation — {len(names)} table(s), {what}")
        if vmode != OFF:
            console.info(f"value check: partitions of {settings.partition_size:,} row(s), "
                         f"{settings.workers} worker(s)"
                         + (f", {len(rules)} rule(s)" if rules else ""))
        for table in names:
            try:
                sc = source.count_rows(src_schema, table)
                tc = target.get_row_count(tgt_schema, table.lower())
            except Exception as exc:  # noqa: BLE001
                console.err(f"{table}: count failed: {exc}")
                results.append({"table": table, "status": "error",
                                "error": str(exc).strip()})
                fu.handle_failure(mode, followup, phase="validation",
                                  kind="reconcile_error", obj=table,
                                  detail=str(exc).strip())
                continue
            entry: Dict[str, Any] = {"table": table, "source_rows": sc, "target_rows": tc,
                                     "status": "match" if sc == tc else "mismatch"}
            results.append(entry)
            if sc != tc:
                console.err(f"{table}: source={sc:,} target={tc:,} MISMATCH")
                fu.handle_failure(mode, followup, phase="validation",
                                  kind="data_mismatch", obj=table,
                                  detail=f"source={sc} target={tc}")
                continue
            if vmode == OFF:
                console.item_ok(f"{table}: {sc:,} rows match")
                continue
            tmode = table_mode(vmode, sc, full_max)
            try:
                p = plan_table(source, target, src_schema, tgt_schema, table,
                               mode=tmode, source_rows=sc, s=settings)
            except Exception as exc:  # noqa: BLE001
                for eng in (target, source):
                    if hasattr(eng, "rollback"):
                        eng.rollback()
                p = {"status": "error", "error": str(exc).strip()}
            if isinstance(p, dict):
                vresults[table] = p
            else:
                plans.append(p)
                try:
                    vc.record_sql(source, target, p, ws_dir / "value-checks" / src_schema,
                                  settings)
                except Exception as exc:  # noqa: BLE001
                    console.warn(f"{table}: could not record the check SQL ({exc})")
        if plans:
            n = sum(len(p.partitions) for p in plans)
            console.info(f"value check: {len(plans)} table(s), {n:,} partition(s)")
            vresults.update(vc.run_tables(source, target, plans, settings))
    finally:
        source.close()
        target.close()

    # Merge the value results into the report entries.
    for entry in results:
        v = vresults.get(entry["table"])
        if v is None:
            continue
        if vmode == AUTO:
            v["auto"] = True
        report_v = {k: val for k, val in v.items() if k != "records"}
        entry["values"] = report_v
        table, sc = entry["table"], entry["source_rows"]
        if v["status"] == rv.MISMATCH:
            entry["status"] = "mismatch"
            console.err(f"{table}: {sc:,} rows; {_values_note(report_v)}")
            fu.handle_failure(mode, followup, phase="validation", kind="value_mismatch",
                              obj=table, detail=_values_note(report_v))
        elif v["status"] == "error":
            entry["status"] = "error"
            entry["error"] = v.get("error")
            console.err(f"{table}: {_values_note(report_v)}")
            fu.handle_failure(mode, followup, phase="validation", kind="reconcile_error",
                              obj=table, detail=_values_note(report_v))
        elif v["status"] == rv.SKIPPED:
            console.warn(f"{table}: {sc:,} rows match; {_values_note(report_v)}")
        else:
            console.item_ok(f"{table}: {sc:,} rows match; {_values_note(report_v)}")
    failures = sum(1 for r in results if r.get("status") != "match")

    console.flush_items("03-validation/reconcile_report-<SCHEMA>.yaml")
    # Close earlier ledger items only with evidence of the same strength: a count
    # mismatch when counts now agree; a value mismatch only when a FULL value
    # check now matches (a sample, skip or --values off proves nothing about it).
    ok_tables = [r["table"] for r in results if r.get("status") == "match"]
    counts_ok = [r["table"] for r in results if "source_rows" in r
                 and r.get("source_rows") == r.get("target_rows")]
    values_ok = [r["table"] for r in results
                 if (r.get("values") or {}).get("status") == rv.MATCH
                 and (r.get("values") or {}).get("checked") == FULL
                 and not (r.get("values") or {}).get("not_checked_columns")]
    n_resolved = followup.resolve("data_mismatch", counts_ok,
                                  note="row counts matched on compare re-run")
    n_resolved += followup.resolve("value_mismatch", values_ok,
                                   note="values matched on a full compare re-run")
    n_resolved += followup.resolve("reconcile_error", ok_tables,
                                   note="matched on compare re-run")
    if n_resolved:
        console.ok(f"{n_resolved} previously-open follow-up item(s) auto-resolved")

    ws_dir.mkdir(parents=True, exist_ok=True)
    report_path = ws_dir / config.manifest_file("reconcile_report", args.schema)
    report_path.write_text(
        yaml.safe_dump({"schema": src_schema, "mode": mode, "values": vmode,
                        "results": results}, sort_keys=False))
    if vmode != OFF:
        details = vc.write_details(ws_dir / f"value-mismatches-{src_schema}.yaml", vresults)
        proposals = vc.write_proposals(ws_dir / f"value-rules-{src_schema}.proposed.yaml",
                                       plans, vresults)
        if details:
            console.info(f"mismatched rows: {details}")
        if proposals:
            console.warn(f"suggested comparison rules (not applied): {proposals} — review "
                         f"and copy the ones you accept into value-rules-{src_schema}.yaml")

    matches = sum(1 for r in results if r.get("status") == "match")
    console.heading("Reconciliation summary")
    console.ok(f"{matches}/{len(results)} table(s) match ({what})")
    skipped = [r["table"] for r in results
               if (r.get("values") or {}).get("status") == rv.SKIPPED]
    if skipped:
        console.warn(f"{len(skipped)} of those matched on row counts only; value check "
                     "skipped (shown as a warning on the validation gate): "
                     + ", ".join(skipped))
    sampled = [r["table"] for r in results
               if (r.get("values") or {}).get("checked") == SAMPLE
               and (r.get("values") or {}).get("status") == rv.MATCH]
    if sampled:
        console.warn(f"{len(sampled)} table(s) matched on a sample only "
                     "(run with --values full to check every row): " + ", ".join(sampled))
    partial = [r["table"] for r in results if (r.get("values") or {}).get("not_checked_columns")]
    if partial:
        console.warn("column(s) not compared (rule `ignore` or lob: skip): "
                     + "; ".join(f"{r['table']}: {', '.join(r['values']['not_checked_columns'])}"
                                 for r in results if r["table"] in partial))
    prefix = [r for r in results if (r.get("values") or {}).get("prefix_only_columns")]
    if prefix:
        console.warn("large-object column(s) compared on their first "
                     f"{prefix[0]['values']['prefix_only_columns']['first_kb']:,} KB only "
                     "(testing.equivalence.values.lob): "
                     + "; ".join(f"{r['table']}: "
                                 f"{', '.join(r['values']['prefix_only_columns']['columns'])}"
                                 for r in prefix))
    if failures:
        console.warn(f"{failures} table(s) mismatch/error — recorded for follow-up "
                     f"({followup.open_count()} open); see {report_path}")
        if mode == fu.INTERACTIVE:
            return 1
        console.info("silent mode: continuing without blocking")
    return 0
