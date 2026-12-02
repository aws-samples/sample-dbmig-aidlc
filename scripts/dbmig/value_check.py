"""Partitioned, parallel value check for ``dbmig compare`` (DMS-validation style).

Each table is split into partitions of about ``partition_size`` rows and the
partitions are compared by a pool of ``workers`` processes, like AWS DMS data
validation (``PartitionSize`` 10,000, ``ThreadCount`` 5):

* **range** (a single numeric key): partition = key range ``lo <= k < hi``. Both
  databases read the same range in key order and are walked together. Numbers sort
  the same on every engine.
* **keyset** (text, date or composite key): the source keys are scanned once in
  source order and cut every ``partition_size`` keys. Each partition reads its source
  rows by key range (source order), then reads exactly those keys from the target.
  The target's sort order is never used, so collation differences cannot pair the
  wrong rows.

Row counts are compared first (``compare``). With equal counts, every source key
found on the target means the target has no extra rows (keys are unique), so the
target is never scanned in full on the keyset path.

Memory is bounded by ``partition_size x 2 x workers`` rows, independent of table
size. Mismatched keys are re-read once from both sides at the end (a row changed
while it was being read is not a lasting difference). A table stops being checked
after ``table_failure_max`` mismatched rows (``suspended``) and the run stops value
checking after ``failure_max`` in total.
"""
from __future__ import annotations

import math
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import yaml

from . import console
from . import reconcile_values as rv
from . import value_rules as vr

FULL, SAMPLE = "full", "sample"
RANGE, KEYSET = "range", "keyset"
SUSPENDED = "suspended"
_LOOKUP_BATCH = 500           # keys per target lookup query (Oracle IN-list limit 1,000)
_SAMPLE_SLICES = 10           # a sample is spread over up to this many partitions
_NUMERIC_KEY_TYPES = ("NUMBER", "INTEGER", "INT", "SMALLINT", "TINYINT", "BIGINT",
                      "DECIMAL", "NUMERIC")


@dataclass
class Settings:
    partition_size: int = 10_000
    workers: int = 5
    table_failure_max: int = 1_000
    failure_max: int = 10_000
    lob: str = "full"                 # full | skip | prefix:<KB>
    redact: bool = False
    sample_n: int = 1_000
    tol: float = 1e-9
    rules: List[vr.Rule] = field(default_factory=list)

    @property
    def lob_prefix(self) -> Optional[int]:
        if self.lob.startswith("prefix:"):
            return int(self.lob.split(":", 1)[1]) * 1024
        return None


def settings_from(mig: Dict[str, Any], args, rules: List[vr.Rule]) -> Settings:
    testing = mig.get("testing") or {}
    eq = testing.get("equivalence") or {}
    v = eq.get("values") or {}
    s = Settings(
        partition_size=int(getattr(args, "partition_size", None) or v.get("partition_size") or 10_000),
        workers=int(getattr(args, "workers", None) or v.get("workers") or 5),
        table_failure_max=int(v.get("table_failure_max") or 1_000),
        failure_max=int(v.get("failure_max") or 10_000),
        lob=str(v.get("lob") or "full").strip().lower(),
        redact=bool(getattr(args, "redact", False) or v.get("redact")),
        sample_n=int(testing.get("sample_rows_per_table") or 1_000),
        tol=float(eq.get("float_tolerance") or 1e-9),
        rules=rules)
    if s.lob not in ("full", "skip") and not (s.lob.startswith("prefix:")
                                               and s.lob.split(":", 1)[1].isdigit()):
        raise ValueError("testing.equivalence.values.lob must be full, skip or prefix:<KB>")
    if s.partition_size < 1 or s.workers < 1:
        raise ValueError("partition_size and workers must be at least 1")
    return s


# ---- planning ----------------------------------------------------------------------

@dataclass
class TablePlan:
    table: str
    src_schema: str
    tgt_schema: str
    tgt_table: str
    typed: List[Tuple[str, str]]
    tgt_cols: List[str]
    keys: List[str]
    key_idx: List[int]
    opts: List[rv.ColumnOpts]
    src_exprs: Dict[str, str]
    tgt_exprs: Dict[str, str]
    strategy: str
    mode: str
    key_source: str                                   # primary key | unique key
    partitions: List[tuple] = field(default_factory=list)   # specs
    total_partitions: int = 0
    limit: Optional[int] = None
    rules_used: List[str] = field(default_factory=list)
    not_checked: List[str] = field(default_factory=list)

    @property
    def tgt_keys(self) -> List[str]:
        return [k.lower() for k in self.keys]


def _is_numeric_type(t: str) -> bool:
    base = str(t or "").upper().split("(", 1)[0].strip()
    return base in _NUMERIC_KEY_TYPES


def column_options(table: str, typed: Sequence[Tuple[str, str]], tgt_types: Dict[str, str],
                   s: Settings) -> Tuple[List[rv.ColumnOpts], Dict[str, str], Dict[str, str],
                                         List[str], List[str]]:
    opts, src_exprs, tgt_exprs, used, not_checked = [], {}, {}, [], []
    for c, t in typed:
        ttype = tgt_types.get(c.lower())
        o = rv.ColumnOpts(fixed_char=rv.is_fixed_char(t), json=rv.is_json_type(ttype))
        if rv.is_lob_type(t):
            if s.lob == "skip":
                o.ignore = True
            o.lob_prefix = s.lob_prefix
        if str(ttype or "").lower() == "interval":
            o.interval = True
            tgt_exprs[c.lower()] = rv.INTERVAL_PG
        rule = vr.rule_for(s.rules, table, c)
        o = vr.apply_rule(o, rule)
        if rule is not None:
            used.append(rule.id)
            if rule.source is not None:
                o.interval = False
                src_exprs[c] = rule.source
                tgt_exprs[c.lower()] = rule.target
        if o.ignore:
            not_checked.append(c)
        opts.append(o)
    return opts, src_exprs, tgt_exprs, sorted(set(used)), not_checked


def _spread(n_total: int, k: int) -> List[int]:
    """``k`` partition indexes spread evenly over ``n_total`` (deterministic)."""
    if k >= n_total:
        return list(range(n_total))
    return sorted({round(i * (n_total - 1) / (k - 1)) for i in range(k)}) if k > 1 else [0]


def plan_partitions(source, plan: TablePlan, source_rows: int, s: Settings) -> None:
    """Fill ``plan.partitions`` (and ``limit`` for samples)."""
    ps = s.partition_size
    specs: List[tuple] = []
    if plan.strategy == RANGE:
        bounds = source.numeric_pk_bounds(plan.src_schema, plan.table, plan.keys[0])
        if bounds is not None:
            lo, hi = bounds
            step = source._adaptive_chunk_step(lo, hi, ps, source_rows)
            a = lo
            while a <= hi:
                specs.append(("range", a, min(a + step, hi + 1)))
                a += step
    else:
        sql = source.key_scan_sql(plan.src_schema, plan.table, plan.keys)
        cuts: List[tuple] = []
        n = 0
        for row in _exact(source)(sql):
            n += 1
            if n % ps == 0:
                cuts.append(tuple(row))
        prev = None
        for c in cuts:
            specs.append(("between", prev, c))
            prev = c
        specs.append(("between", prev, None))     # the tail (or the whole table)
    plan.total_partitions = len(specs)
    if plan.mode == SAMPLE and specs:
        k = max(1, min(len(specs), _SAMPLE_SLICES, s.sample_n))
        idx = _spread(len(specs), k)
        plan.partitions = [specs[i] for i in idx]
        plan.limit = max(1, math.ceil(s.sample_n / len(idx)))
    else:
        plan.partitions = specs


def _exact(source):
    return getattr(source, "fetch_iter_exact", source.fetch_iter)


# ---- one partition -------------------------------------------------------------------

def _fetch_target_by_keys(target, plan: TablePlan, keys: List[tuple]) -> List[tuple]:
    rows: List[tuple] = []
    for i in range(0, len(keys), _LOOKUP_BATCH):
        sql, params = target.value_select(plan.tgt_schema, plan.tgt_table, plan.tgt_cols,
                                          plan.tgt_keys, ("keys", keys[i:i + _LOOKUP_BATCH]),
                                          exprs=plan.tgt_exprs)
        rows.extend(target.fetch_iter(sql, params))
    return rows


def run_partition(source, target, plan: TablePlan, spec: tuple, s: Settings,
                  keep: int) -> Dict[str, Any]:
    cols = [c for c, _ in plan.typed]
    sampled = plan.mode == SAMPLE
    src_sql, src_params = source.value_select(plan.src_schema, plan.table, plan.typed,
                                              plan.keys, spec, plan.limit, exprs=plan.src_exprs)
    if plan.strategy == RANGE and not sampled:
        tgt_sql, tgt_params = target.value_select(plan.tgt_schema, plan.tgt_table, plan.tgt_cols,
                                                  plan.tgt_keys, spec, exprs=plan.tgt_exprs)
        return rv.compare_rows(_exact(source)(src_sql, src_params),
                               target.fetch_iter(tgt_sql, tgt_params),
                               columns=cols, key_idx=plan.key_idx, orderable=True,
                               opts=plan.opts, tol=s.tol, keep=keep, redact=s.redact)
    src_rows = list(_exact(source)(src_sql, src_params))
    keys = [tuple(r[i] for i in plan.key_idx) for r in src_rows]
    tgt_rows = _fetch_target_by_keys(target, plan, keys) if keys else []
    # Only these keys were read from the target, so no target row is "extra" here.
    return rv.compare_rows(src_rows, tgt_rows, columns=cols, key_idx=plan.key_idx,
                           orderable=False, opts=plan.opts, tol=s.tol, sampled=True,
                           keep=keep, redact=s.redact)


# Worker processes keep one connection pair for all the partitions they run.
_W: Dict[str, Any] = {}


def _worker_init() -> None:
    from . import engines
    from .connections import load_pair
    pair = load_pair()
    _W["source"] = engines.get_source_engine(pair)
    _W["target"] = engines.get_target_engine(pair)
    _read_only(_W["target"])


def _read_only(target) -> None:
    fn = getattr(target, "set_read_only", None)
    if fn:
        fn()


def _worker_run(plan: TablePlan, spec: tuple, s: Settings, keep: int) -> Dict[str, Any]:
    try:
        return run_partition(_W["source"], _W["target"], plan, spec, s, keep)
    except Exception as exc:  # noqa: BLE001
        for eng in (_W.get("target"), _W.get("source")):
            if eng is not None and hasattr(eng, "rollback"):
                eng.rollback()
        return {"status": "error", "error": str(exc).strip()}


# ---- a whole run ---------------------------------------------------------------------

@dataclass
class _Acc:
    plan: TablePlan
    pending: int = 0
    rows_compared: int = 0
    mismatched_rows: int = 0
    kinds: Dict[str, int] = field(default_factory=dict)
    records: List[Dict[str, Any]] = field(default_factory=list)
    error: Optional[str] = None
    suspended: bool = False
    done: int = 0


def run_tables(source, target, plans: List[TablePlan], s: Settings,
               progress_secs: float = 5.0) -> Dict[str, Dict[str, Any]]:
    """Run every planned partition; returns ``{table: values-result}``."""
    accs = {p.table: _Acc(p, pending=len(p.partitions)) for p in plans}
    units = [(p, spec) for p in sorted(plans, key=lambda p: -len(p.partitions))
             for spec in p.partitions]
    total = len(units)
    keep = s.table_failure_max
    done = 0
    stop_all = False
    last = time.monotonic()

    def absorb(table: str, res: Dict[str, Any]) -> None:
        nonlocal stop_all
        a = accs[table]
        a.done += 1
        if res.get("status") == "error":
            a.error = a.error or res.get("error")
            return
        a.rows_compared += res.get("rows_compared", 0)
        a.mismatched_rows += res.get("mismatched_rows", 0)
        for k, n in (res.get("kinds") or {}).items():
            a.kinds[k] = a.kinds.get(k, 0) + n
        room = keep - len(a.records)
        if room > 0:
            a.records.extend((res.get("records") or [])[:room])
        if a.mismatched_rows >= s.table_failure_max:
            a.suspended = True
        if sum(x.mismatched_rows for x in accs.values()) >= s.failure_max:
            stop_all = True

    def tick() -> None:
        nonlocal last
        now = time.monotonic()
        if now - last >= progress_secs:
            last = now
            rows = sum(x.rows_compared for x in accs.values())
            console.info(f"values: {done:,}/{total:,} partition(s), {rows:,} row(s) compared")

    if s.workers <= 1 or total <= 1:
        _read_only(target)
        for p, spec in units:
            a = accs[p.table]
            if stop_all or a.suspended or a.error:
                continue
            try:
                res = run_partition(source, target, p, spec, s, keep)
            except Exception as exc:  # noqa: BLE001
                for eng in (target, source):
                    if hasattr(eng, "rollback"):
                        eng.rollback()
                res = {"status": "error", "error": str(exc).strip()}
            absorb(p.table, res)
            done += 1
            tick()
    else:
        with ProcessPoolExecutor(max_workers=s.workers, initializer=_worker_init) as pool:
            futs = {pool.submit(_worker_run, p, spec, s, keep): p.table for p, spec in units}
            for fut in as_completed(futs):
                if fut.cancelled():
                    continue
                table = futs[fut]
                absorb(table, fut.result())
                done += 1
                a = accs[table]
                if a.suspended or a.error or stop_all:
                    for f2, t2 in futs.items():
                        if (stop_all or t2 == table) and not f2.done():
                            f2.cancel()
                tick()

    out: Dict[str, Dict[str, Any]] = {}
    for table, a in accs.items():
        p = a.plan
        if a.error:
            out[table] = {"status": "error", "error": a.error, "strategy": p.strategy}
            continue
        res: Dict[str, Any] = {
            "status": rv.MISMATCH if a.mismatched_rows else rv.MATCH,
            "strategy": p.strategy, "checked": p.mode, "key": p.key_source,
            "partitions": p.total_partitions, "partitions_checked": a.done,
            "rows_compared": a.rows_compared, "mismatched_rows": a.mismatched_rows}
        if p.mode == SAMPLE:
            res["sample_rows"] = (p.limit or 0) * len(p.partitions)
        if p.rules_used:
            res["rules"] = p.rules_used
        if p.not_checked:
            res["not_checked_columns"] = p.not_checked
        prefix_cols = [c for (c, _), o in zip(p.typed, p.opts)
                       if o.lob_prefix is not None and not o.ignore]
        if prefix_cols:
            res["prefix_only_columns"] = {"columns": prefix_cols,
                                          "first_kb": (s.lob_prefix or 0) // 1024}
        if (a.suspended or stop_all) and a.done < len(p.partitions):
            res["suspended"] = True
        if a.records:
            res["records"] = a.records
        # Row counts are equal (values are only checked then), so every source key
        # missing from the target means one target row with a key the source does
        # not have. The keyset path never reads such rows, and a range partition only
        # reads inside the source key range, so count the ones not seen.
        missing = a.kinds.get("missing_in_target", 0)
        extra = a.kinds.get("extra_in_target", 0)
        if not res.get("suspended") and missing > extra:
            res["extra_in_target_not_located"] = missing - extra
            res["mismatched_rows"] += missing - extra
            res["status"] = rv.MISMATCH
        if a.kinds:
            res["kinds"] = dict(a.kinds)
        out[table] = res
    _retry(source, target, plans, out, s)
    for table, res in out.items():
        recs = res.get("records") or []
        if recs:
            res["first"] = {k: v for k, v in recs[0].items() if not k.startswith("_")}
        elif "first" in res:
            del res["first"]
        if res.get("status") == rv.MISMATCH and res.get("mismatched_rows", 0) <= 0:
            res["status"] = rv.MATCH
    return out


def _retry(source, target, plans: List[TablePlan], out: Dict[str, Dict[str, Any]],
           s: Settings) -> None:
    """Re-read every recorded mismatched key once from both sides; differences that
    go away were rows changing while they were read and are not counted."""
    by_table = {p.table: p for p in plans}
    for table, res in out.items():
        recs = [r for r in (res.get("records") or []) if r.get("_raw_key") is not None]
        if not recs:
            continue
        p = by_table[table]
        keys = [tuple(r["_raw_key"]) for r in recs]
        try:
            src_rows: List[tuple] = []
            for i in range(0, len(keys), _LOOKUP_BATCH):
                sql, params = source.value_select(p.src_schema, p.table, p.typed, p.keys,
                                                  ("keys", keys[i:i + _LOOKUP_BATCH]),
                                                  exprs=p.src_exprs)
                src_rows.extend(_exact(source)(sql, params))
            tgt_rows = _fetch_target_by_keys(target, p, keys)
        except Exception as exc:  # noqa: BLE001
            for eng in (target, source):
                if hasattr(eng, "rollback"):
                    eng.rollback()
            res["retry_error"] = str(exc).strip()
            continue
        cols = [c for c, _ in p.typed]
        sk = {rv.key_of(r, p.key_idx, p.opts): r for r in src_rows}
        tk = {rv.key_of(r, p.key_idx, p.opts): r for r in tgt_rows}
        still: List[Dict[str, Any]] = []
        resolved = 0
        for rec in recs:
            k = rv.key_of(rec["_raw_key"], list(range(len(p.key_idx))),
                          [p.opts[i] for i in p.key_idx])
            srow, trow = sk.get(k), tk.get(k)
            gone = (srow is None and trow is None)
            same = False
            if srow is not None and trow is not None:
                t = rv.Tally(cols, p.opts, s.tol, keep=1, redact=s.redact)
                t.rows(k, srow, trow, raw_key=rec["_raw_key"])
                same = not t.mismatched_rows
                if not same:
                    still.append(dict(t.records[0], retried=True))
                    continue
            if gone or same:
                resolved += 1
                kinds = res.get("kinds") or {}
                if kinds.get(rec["kind"]):
                    kinds[rec["kind"]] -= 1
                if rec["kind"] == "missing_in_target" and res.get("extra_in_target_not_located"):
                    res["extra_in_target_not_located"] -= 1
                    res["mismatched_rows"] = max(0, res.get("mismatched_rows", 0) - 1)
                continue
            still.append(dict(rec, retried=True))
        res["retried"] = len(recs)
        if resolved:
            res["resolved_on_retry"] = resolved
            res["mismatched_rows"] = max(0, res.get("mismatched_rows", 0) - resolved)
        res["records"] = still


# ---- recording ------------------------------------------------------------------------

def _fmt_params(params: Any, redact: bool) -> str:
    if not params:
        return "(none)"
    if redact:
        return "(redacted)"
    vals = params.values() if isinstance(params, dict) else params
    return ", ".join(repr(rv.plain(v)) for v in vals)


def record_sql(source, target, plan: TablePlan, outdir: Path, s: Settings) -> Path:
    """Write the SQL this table's check runs (first partition, with its bind values),
    the strategy and the rules applied to ``value-checks/<S>/<TABLE>.sql``."""
    outdir.mkdir(parents=True, exist_ok=True)
    spec = plan.partitions[0] if plan.partitions else None
    src_sql, src_params = source.value_select(plan.src_schema, plan.table, plan.typed,
                                              plan.keys, spec, plan.limit, exprs=plan.src_exprs)
    lines = [f"-- dbmig compare value check: {plan.src_schema}.{plan.table} -> "
             f"{plan.tgt_schema}.{plan.tgt_table}",
             "-- Generated on every run; to change how a column is compared, edit "
             f"value-rules-{plan.src_schema}.yaml.",
             f"-- strategy: {plan.strategy} ({plan.key_source}: {', '.join(plan.keys)}); "
             f"mode: {plan.mode}; partitions: {len(plan.partitions)} of {plan.total_partitions}"
             + (f"; up to {plan.limit} row(s) each" if plan.limit else ""),
             f"-- rules applied: {', '.join(plan.rules_used) or 'none'}"
             + (f"; not compared: {', '.join(plan.not_checked)}" if plan.not_checked else ""),
             "", "-- SOURCE (first partition)", f"-- binds: {_fmt_params(src_params, s.redact)}",
             f"{src_sql};", ""]
    if plan.strategy == RANGE and plan.mode != SAMPLE:
        tsql, tparams = target.value_select(plan.tgt_schema, plan.tgt_table, plan.tgt_cols,
                                            plan.tgt_keys, spec, exprs=plan.tgt_exprs)
        lines += ["-- TARGET (same key range)", f"-- binds: {_fmt_params(tparams, s.redact)}",
                  f"{tsql};"]
    else:
        tsql, _ = target.value_select(plan.tgt_schema, plan.tgt_table, plan.tgt_cols,
                                      plan.tgt_keys, ("keys", [tuple("?" for _ in plan.keys)]),
                                      exprs=plan.tgt_exprs)
        lines += ["-- TARGET (the source partition's keys, in batches of "
                  f"{_LOOKUP_BATCH}; one key shown)", f"{tsql};"]
    path = outdir / f"{plan.table}.sql"
    path.write_text("\n".join(lines) + "\n")
    return path


def write_details(path: Path, results: Dict[str, Dict[str, Any]]) -> Optional[Path]:
    data = {t: [{k: v for k, v in r.items() if not k.startswith("_")} for r in res["records"]]
            for t, res in results.items() if res.get("records")}
    if not data:
        if path.exists():
            path.unlink()
        return None
    path.write_text(yaml.safe_dump({"tables": data}, sort_keys=False, allow_unicode=True))
    return path


def write_proposals(path: Path, plans: Iterable[TablePlan],
                    results: Dict[str, Dict[str, Any]]) -> Optional[Path]:
    seen: Dict[str, Dict[str, Any]] = {}
    for p in plans:
        types = {c: t for c, t in p.typed}
        for rec in (results.get(p.table) or {}).get("records") or []:
            col = rec.get("column")
            if not col:
                continue
            prop = vr.propose(p.table, col, rec.get("kind"), rec.get("source"),
                              rec.get("target"), types.get(col))
            if prop and prop["id"] not in seen:
                seen[prop["id"]] = prop
    if not seen:
        if path.exists():
            path.unlink()
        return None
    header = ("# PROPOSED comparison rules from the last `dbmig compare` run. Nothing here takes\n"
              "# effect: review each one and copy the ones you accept into "
              f"{path.name.replace('.proposed', '')}.\n")
    path.write_text(header + yaml.safe_dump({"rules": list(seen.values())}, sort_keys=False,
                                            allow_unicode=True))
    return path
