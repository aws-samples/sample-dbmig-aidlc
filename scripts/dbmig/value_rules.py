"""User-editable comparison rules for ``dbmig compare`` value checks.

File: ``migrations/<project>/03-validation/value-rules-<SCHEMA>.yaml``. Two values
can differ only in format, or the user can accept a known loss (``TIMESTAMP(9)``
kept as ``timestamp(6)``, a NUMBER scale cut). A rule says how one column (or a
wildcard set of columns) is compared, in the spirit of AWS DMS
``override-validation-function``::

    rules:
      - id: ts-precision-orders
        match: {table: ORDERS, column: CREATED_AT}      # % wildcards, case-insensitive
        source: "to_char(cast(${column} as timestamp(6)), 'YYYY-MM-DD HH24:MI:SS.FF6')"
        target: "date_format(${column}, '%Y-%m-%d %H:%i:%s.%f')"
        reason: target keeps microseconds; nanoseconds accepted as lost
      - id: money-scale
        match: {table: '%', column: AMOUNT}
        compare: {numeric_scale: 2}
      - id: audit-ignore
        match: {table: '%', column: LAST_SYNC_TS}
        compare: ignore

* ``source`` / ``target`` (both, or neither): one SQL expression per side, with
  ``${column}`` where the column goes. It replaces the column in that side's
  SELECT; the two results are compared as text.
* ``compare``: built-in comparators that need no SQL and behave the same on every
  engine pair — ``numeric_scale``, ``timestamp_precision`` (0–6),
  ``float_tolerance``, ``trim``, ``case_insensitive``, ``empty_string_as_null`` — or
  ``ignore`` (the column is not compared and is reported as not checked).
* The most specific match wins (exact column over a wildcard column, then exact
  table over a wildcard table); ties go to the rule listed first.

Rule SQL is user input that runs on both databases, so it must be a single
expression: no ``;``, no comments, no statement keywords. The value check reads in a
read-only transaction where the engine supports it.

``compare`` never edits this file. It writes suggestions for known patterns to
``value-rules-<SCHEMA>.proposed.yaml``; accepting a loss is the user's decision.
"""
from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from .reconcile_values import ColumnOpts

COMPARATORS = {"numeric_scale": int, "timestamp_precision": int, "float_tolerance": float,
               "trim": bool, "case_insensitive": bool, "empty_string_as_null": bool}
_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|merge|drop|alter|create|truncate|grant|revoke|exec|execute|"
    r"call|commit|rollback|savepoint|begin|declare|into)\b", re.I)


class RuleError(ValueError):
    pass


@dataclass
class Rule:
    id: str
    table: str
    column: str
    source: Optional[str] = None
    target: Optional[str] = None
    compare: Dict[str, Any] = field(default_factory=dict)
    ignore: bool = False
    reason: str = ""

    def matches(self, table: str, column: str) -> bool:
        return (_like(self.table, table) and _like(self.column, column))

    @property
    def specificity(self) -> Tuple[int, int]:
        return (0 if "%" in self.column else 1, 0 if "%" in self.table else 1)


def _like(pattern: str, name: str) -> bool:
    return fnmatch.fnmatchcase(name.upper(), pattern.upper().replace("%", "*"))


def check_expression(expr: str, where: str) -> str:
    """Reject anything that is not a single SQL expression using ``${column}``."""
    if not isinstance(expr, str) or not expr.strip():
        raise RuleError(f"{where}: expression must be a non-empty string")
    if "${column}" not in expr:
        raise RuleError(f"{where}: expression must use ${{column}}")
    if ";" in expr or "--" in expr or "/*" in expr or "*/" in expr:
        raise RuleError(f"{where}: only a single expression is allowed (no ';' or comments)")
    # Keywords inside string literals (e.g. a format mask) are fine.
    bare = re.sub(r"'(?:[^']|'')*'", "''", expr)
    m = _FORBIDDEN.search(bare)
    if m:
        raise RuleError(f"{where}: '{m.group(1)}' is not allowed in a rule expression")
    return expr.strip()


def parse_rules(data: Any, origin: str = "rules") -> List[Rule]:
    if data is None:
        return []
    items = data.get("rules") if isinstance(data, dict) else None
    if items is None:
        raise RuleError(f"{origin}: expected a mapping with a 'rules:' list")
    out: List[Rule] = []
    seen = set()
    for n, raw in enumerate(items or [], 1):
        where = f"{origin} rule #{n}"
        if not isinstance(raw, dict):
            raise RuleError(f"{where}: expected a mapping")
        rid = str(raw.get("id") or "").strip()
        if not rid:
            raise RuleError(f"{where}: 'id' is required")
        if rid in seen:
            raise RuleError(f"{where}: duplicate id {rid!r}")
        seen.add(rid)
        where = f"{origin} rule {rid!r}"
        m = raw.get("match") or {}
        if not isinstance(m, dict) or not m.get("column"):
            raise RuleError(f"{where}: 'match.column' is required")
        rule = Rule(id=rid, table=str(m.get("table") or "%"), column=str(m["column"]),
                    reason=str(raw.get("reason") or ""))
        src, tgt = raw.get("source"), raw.get("target")
        if (src is None) != (tgt is None):
            raise RuleError(f"{where}: give both 'source' and 'target', or neither")
        if src is not None:
            rule.source = check_expression(src, f"{where} source")
            rule.target = check_expression(tgt, f"{where} target")
        cmp = raw.get("compare")
        if cmp == "ignore":
            rule.ignore = True
        elif isinstance(cmp, dict):
            for k, v in cmp.items():
                if k not in COMPARATORS:
                    raise RuleError(f"{where}: unknown comparator {k!r} "
                                    f"(one of {', '.join(COMPARATORS)}, or compare: ignore)")
                try:
                    rule.compare[k] = COMPARATORS[k](v)
                except (TypeError, ValueError):
                    raise RuleError(f"{where}: {k} must be {COMPARATORS[k].__name__}") from None
            tp = rule.compare.get("timestamp_precision")
            if tp is not None and not 0 <= tp <= 6:
                raise RuleError(f"{where}: timestamp_precision must be 0..6")
        elif cmp is not None:
            raise RuleError(f"{where}: 'compare' must be a mapping or 'ignore'")
        if rule.source is None and not rule.compare and not rule.ignore:
            raise RuleError(f"{where}: needs 'source'/'target' SQL, 'compare' options, or "
                            "'compare: ignore'")
        out.append(rule)
    return out


def rules_path(validation_dir: Path, schema: str) -> Path:
    return validation_dir / f"value-rules-{schema.upper()}.yaml"


def load_rules(validation_dir: Path, schema: str) -> List[Rule]:
    p = rules_path(validation_dir, schema)
    if not p.exists():
        return []
    try:
        data = yaml.safe_load(p.read_text())
    except yaml.YAMLError as exc:
        raise RuleError(f"{p.name}: not valid YAML ({exc})") from None
    return parse_rules(data, p.name)


def rule_for(rules: List[Rule], table: str, column: str) -> Optional[Rule]:
    best: Optional[Rule] = None
    for r in rules:
        if r.matches(table, column) and (best is None or r.specificity > best.specificity):
            best = r
    return best


def apply_rule(opts: ColumnOpts, rule: Optional[Rule]) -> ColumnOpts:
    """Column options with ``rule`` applied (``opts`` is not changed)."""
    if rule is None:
        return opts
    o = ColumnOpts(**vars(opts))
    o.rule = rule.id
    if rule.ignore:
        o.ignore = True
    if rule.source is not None:
        o.as_text = True
        o.json = False
    c = rule.compare
    if "numeric_scale" in c:
        o.numeric_scale = c["numeric_scale"]
    if "timestamp_precision" in c:
        o.timestamp_precision = c["timestamp_precision"]
    if "float_tolerance" in c:
        o.tolerance = c["float_tolerance"]
    for flag in ("trim", "case_insensitive", "empty_string_as_null"):
        if flag in c:
            setattr(o, flag, bool(c[flag]))
    return o


# ---- proposals -------------------------------------------------------------------

def propose(table: str, column: str, kind: str, src: Optional[str], tgt: Optional[str],
            source_type: Optional[str]) -> Optional[Dict[str, Any]]:
    """A suggested rule for a known pattern of difference, or None. Suggestions are
    written to the ``.proposed.yaml`` file only; they never take effect by themselves."""
    st = str(source_type or "").upper()
    if kind == "empty_string_vs_null":
        return {"id": f"proposed-{table}-{column}-empty-null".lower(),
                "match": {"table": table, "column": column},
                "compare": {"empty_string_as_null": True},
                "reason": "PROPOSED: source NULL vs target '' (Oracle stores '' as NULL). "
                          "Accept only if the application treats them the same."}
    if kind != "value" or src is None or tgt is None:
        return None
    if st.startswith("TIMESTAMP") or st.startswith("DATETIME") or st == "DATE" \
            or st == "DATETIMEOFFSET":
        a, b = str(src), str(tgt)
        if a[:19] == b[:19] and a != b:
            def frac(x: str) -> int:
                return len(x[20:].split("+")[0].rstrip("0")) if len(x) > 19 and x[19] == "." else 0
            p = min(frac(a), frac(b), 6)
            return {"id": f"proposed-{table}-{column}-ts-precision".lower(),
                    "match": {"table": table, "column": column},
                    "compare": {"timestamp_precision": p},
                    "reason": f"PROPOSED: values agree to the second; fractional digits "
                              f"differ (keep {p}). Precision lost in the target type?"}
    try:
        from decimal import Decimal
        da, db = Decimal(str(src)), Decimal(str(tgt))
        if da != db and abs(da - db) < 1:
            scale = max(0, -db.normalize().as_tuple().exponent)
            return {"id": f"proposed-{table}-{column}-scale".lower(),
                    "match": {"table": table, "column": column},
                    "compare": {"numeric_scale": int(scale)},
                    "reason": f"PROPOSED: numbers differ below scale {scale} "
                              "(rounding or truncation in the target type?)."}
    except Exception:  # noqa: BLE001
        pass
    if src.strip() == tgt.strip():
        return {"id": f"proposed-{table}-{column}-trim".lower(),
                "match": {"table": table, "column": column},
                "compare": {"trim": True},
                "reason": "PROPOSED: values differ only in leading/trailing spaces."}
    if src.casefold() == tgt.casefold():
        return {"id": f"proposed-{table}-{column}-case".lower(),
                "match": {"table": table, "column": column},
                "compare": {"case_insensitive": True},
                "reason": "PROPOSED: values differ only in letter case."}
    return None
