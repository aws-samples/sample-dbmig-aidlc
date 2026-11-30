"""``dbmig compare`` — reconcile source vs target via adapters.

Counts rows per table on both engines and, when value checking is on, also
compares the VALUES of every row keyed by the primary key (see
``dbmig.reconcile_values``). Row counts alone report a match when a value changed
and the count did not.

Value checking: ``--values full|sample|off``; without the flag it follows
``testing.equivalence.column_checksums`` in migration-config.yaml (on when true,
off when the key is absent). ``sample`` checks the first
``testing.sample_rows_per_table`` rows by key.

Failures are handled per run-mode: silent (default) logs to follow-up and
continues; interactive surfaces via non-zero exit. Richer equivalence tests
(function / procedure parity) are driven by ``dbmig run-tests``.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import yaml

from .. import config, console, engines, followup as fu
from .. import reconcile_values as rv
from ..connections import load_pair

FULL, SAMPLE, OFF = "full", "sample", "off"
_DEFAULT_SAMPLE = 1000


def values_mode(args, mig: Dict[str, Any]) -> str:
    """``--values`` wins; else on (full) when ``column_checksums`` is true."""
    flag = (getattr(args, "values", None) or "").strip().lower()
    if flag in (FULL, SAMPLE, OFF):
        return flag
    eq = ((mig.get("testing") or {}).get("equivalence") or {})
    return FULL if eq.get("column_checksums") is True else OFF


def check_values(source, target, src_schema: str, tgt_schema: str, table: str, *,
                 mode: str, sample_n: int, tol: float,
                 map_cap: int = rv.DEFAULT_MAP_CAP) -> Dict[str, Any]:
    """Value comparison for one table. Never raises: errors come back as
    ``{"status": "error", "error": ...}``."""
    try:
        typed = source.data_columns(src_schema, table)
        pk = source.primary_key_columns(src_schema, table)
        if not pk:
            return {"status": rv.SKIPPED, "reason": "no primary key"}
        tgt_actual = target.target_columns(tgt_schema, table.lower())
        _src_cols, tgt_cols, key_idx, fixed, missing = rv.plan_columns(
            typed, pk, tgt_actual)
        if missing:
            return {"status": "error",
                    "error": f"target missing column(s): {', '.join(missing)}"}
        types = {c.upper(): t for c, t in typed}
        orderable = rv.is_orderable_key([types.get(p.upper()) for p in pk])
        limit = sample_n if mode == SAMPLE else None
        # A text key sorts differently on each engine, so "first N by key" is a
        # different set of rows on each side: cut only the source and look its
        # rows up in the whole target (map path, capped).
        tgt_limit = limit if orderable else None
        src_sql = source.ordered_select_sql(src_schema, table, typed, pk, limit)
        tgt_sql = target.ordered_select_sql(tgt_schema, table.lower(), tgt_cols,
                                            [p.lower() for p in pk], tgt_limit)
        # Exact numbers where the driver offers them (Oracle NUMBER as Decimal).
        src_rows = getattr(source, "fetch_iter_exact", source.fetch_iter)(src_sql)
        res = rv.compare_rows(
            src_rows, target.fetch_iter(tgt_sql),
            columns=[c for c, _ in typed], key_idx=key_idx, orderable=orderable,
            fixed_char=fixed, tol=tol, map_cap=map_cap, sampled=(mode == SAMPLE))
        res["checked"] = mode
        return res
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "error": str(exc).strip()}


def _values_note(v: Dict[str, Any]) -> str:
    st = v.get("status")
    if st == rv.MATCH:
        return f"values match ({v.get('rows_compared', 0):,} row(s) compared)"
    if st == rv.SKIPPED:
        return f"values skipped ({v.get('reason')})"
    if st == "error":
        return f"value check failed: {v.get('error')}"
    f = v.get("first") or {}
    where = f"key {f.get('key')}" + (f", column {f.get('column')}" if f.get("column") else "")
    return (f"values MISMATCH: {v.get('mismatched_rows')} row(s); first at {where} "
            f"({f.get('kind')}: source={f.get('source')!r} target={f.get('target')!r})")


def run(args) -> int:
    try:
        pair = load_pair()
        source = engines.get_source_engine(pair)
        target = engines.get_target_engine(pair)
    except config.ConfigError as exc:
        console.err(str(exc))
        return 2

    mig = config.load_migration_config()
    mode = fu.resolve_mode(args, mig)
    followup = fu.FollowUp(args.project)
    vmode = values_mode(args, mig)
    testing = mig.get("testing") or {}
    tol = float(((testing.get("equivalence") or {}).get("float_tolerance")) or 1e-9)
    sample_n = int(testing.get("sample_rows_per_table") or _DEFAULT_SAMPLE)

    tables: Optional[List[str]] = None
    if getattr(args, "tables", None):
        tables = [t.strip() for t in args.tables.split(",") if t.strip()]

    tgt_schema = config.resolve_target_schema(args)
    failures = 0
    results: List[Dict] = []
    try:
        names = source.list_tables(args.schema, only=tables)
        if not names:
            console.warn("no tables to compare")
            return 0
        what = "row counts + values" if vmode != OFF else "row counts"
        if vmode == SAMPLE:
            what += f" (first {sample_n:,} rows by key)"
        console.heading(f"Reconciliation — {len(names)} table(s), {what}")
        for table in names:
            try:
                sc = source.count_rows(args.schema.upper(), table)
                tc = target.get_row_count(tgt_schema, table.lower())
            except Exception as exc:  # noqa: BLE001
                console.err(f"{table}: count failed: {exc}")
                results.append({"table": table, "status": "error",
                                "error": str(exc).strip()})
                failures += 1
                fu.handle_failure(mode, followup, phase="validation",
                                  kind="reconcile_error", obj=table,
                                  detail=str(exc).strip())
                continue
            entry: Dict[str, Any] = {"table": table, "source_rows": sc,
                                     "target_rows": tc}
            status = "match" if sc == tc else "mismatch"
            if status == "mismatch":
                console.err(f"{table}: source={sc:,} target={tc:,} MISMATCH")
                fu.handle_failure(mode, followup, phase="validation",
                                  kind="data_mismatch", obj=table,
                                  detail=f"source={sc} target={tc}")
            elif vmode != OFF:
                v = check_values(source, target, args.schema.upper(), tgt_schema,
                                 table, mode=vmode, sample_n=sample_n, tol=tol)
                entry["values"] = v
                if v["status"] == rv.MISMATCH:
                    status = "mismatch"
                    console.err(f"{table}: {sc:,} rows; {_values_note(v)}")
                    fu.handle_failure(mode, followup, phase="validation",
                                      kind="value_mismatch", obj=table,
                                      detail=_values_note(v))
                elif v["status"] == "error":
                    status = "error"
                    entry["error"] = v.get("error")
                    console.err(f"{table}: {_values_note(v)}")
                    fu.handle_failure(mode, followup, phase="validation",
                                      kind="reconcile_error", obj=table,
                                      detail=_values_note(v))
                elif v["status"] == rv.SKIPPED:
                    console.warn(f"{table}: {sc:,} rows match; {_values_note(v)}")
                else:
                    console.item_ok(f"{table}: {sc:,} rows match; {_values_note(v)}")
            else:
                console.item_ok(f"{table}: {sc:,} rows match")
            if status != "match":
                failures += 1
            entry["status"] = status
            results.append(entry)
    finally:
        source.close()
        target.close()

    console.flush_items("03-validation/reconcile_report-<SCHEMA>.yaml")
    # Close earlier ledger items only with evidence of the same strength: a count
    # mismatch when counts now agree; a value mismatch only when a FULL value
    # check now matches (a sample, skip or --values off proves nothing about it).
    ok_tables = [r["table"] for r in results if r.get("status") == "match"]
    counts_ok = [r["table"] for r in results if "source_rows" in r
                 and r.get("source_rows") == r.get("target_rows")]
    values_ok = [r["table"] for r in results
                 if (r.get("values") or {}).get("status") == rv.MATCH
                 and (r.get("values") or {}).get("checked") == FULL]
    n_resolved = followup.resolve("data_mismatch", counts_ok,
                                  note="row counts matched on compare re-run")
    n_resolved += followup.resolve("value_mismatch", values_ok,
                                   note="values matched on a full compare re-run")
    n_resolved += followup.resolve("reconcile_error", ok_tables,
                                   note="matched on compare re-run")
    if n_resolved:
        console.ok(f"{n_resolved} previously-open follow-up item(s) auto-resolved")

    outdir = config.workspace_dir(args.project) / "03-validation"
    outdir.mkdir(parents=True, exist_ok=True)
    report_path = outdir / config.manifest_file("reconcile_report", args.schema)
    report_path.write_text(
        yaml.safe_dump({"schema": args.schema.upper(), "mode": mode, "values": vmode,
                        "results": results}, sort_keys=False))

    matches = sum(1 for r in results if r.get("status") == "match")
    console.heading("Reconciliation summary")
    console.ok(f"{matches}/{len(results)} table(s) match ({what})")
    skipped = [r["table"] for r in results
               if (r.get("values") or {}).get("status") == rv.SKIPPED]
    if skipped:
        console.warn(f"{len(skipped)} of those matched on row counts only; value check "
                     "skipped (shown as a warning on the validation gate): "
                     + ", ".join(skipped))
    if failures:
        console.warn(f"{failures} table(s) mismatch/error — recorded for follow-up "
                     f"({followup.open_count()} open); see {report_path}")
        if mode == fu.INTERACTIVE:
            return 1
        console.info("silent mode: continuing without blocking")
    return 0
