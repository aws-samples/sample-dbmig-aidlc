"""Value-level reconciliation for ``dbmig compare`` (one table at a time).

Row counts alone report "match" when a value changed in transit and the count did
not. This module compares the VALUES of every row, keyed by the primary key, after
normalising engine differences (decimal scale, date vs timestamp, LOBs, fixed-CHAR
padding). It is pure logic over two row iterators, so it is engine-neutral and
unit-testable without a database; ``compare`` supplies the iterators.

Two strategies, chosen by the key's type:

* **merge** (numeric / date keys): both sides are streamed in key order and walked
  together. Memory stays constant. Numbers and dates sort the same on every engine.
* **map** (text or other keys): text sorts differently across engines (Oracle binary
  vs PostgreSQL collation), so an ordered walk could pair the wrong rows. The target
  is loaded into a ``key -> row`` map (up to ``map_cap`` rows) and the source is
  streamed against it. Above the cap the table is reported skipped, never passed.

Result: ``{"status": "match" | "mismatch" | "skipped", "strategy", "rows_compared",
"mismatched_rows", "first": {...}, "reason"}``. ``first`` names the first differing
key and column and the kind of difference:

* ``value`` - the normalised values differ.
* ``empty_string_vs_null`` - one side has ``''`` and the other NULL. Oracle stores
  ``''`` as NULL, so a target ``''`` is a real behavioural difference (``IS NULL``
  queries stop matching); it is reported, not normalised away.
* ``missing_in_target`` / ``extra_in_target`` - a key exists on one side only.
"""
from __future__ import annotations

import datetime as dt
import decimal
import hashlib
import math
import numbers
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

MATCH, MISMATCH, SKIPPED = "match", "mismatch", "skipped"
DEFAULT_MAP_CAP = 1_000_000

# Source data types whose values sort identically on every supported engine, so
# both sides can be walked in key order (merge). Anything else uses the map.
_ORDERABLE_TYPES = (
    "NUMBER", "INTEGER", "INT", "SMALLINT", "TINYINT", "BIGINT", "DECIMAL", "NUMERIC",
    "FLOAT", "REAL", "DOUBLE", "BINARY_FLOAT", "BINARY_DOUBLE", "MONEY", "SMALLMONEY",
    "DATE", "TIMESTAMP", "DATETIME", "DATETIME2", "SMALLDATETIME", "DATETIMEOFFSET",
)
# Fixed-width character types: the database pads them with spaces, and engines
# disagree on whether the padding is returned, so trailing spaces are ignored.
_FIXED_CHAR_TYPES = ("CHAR", "NCHAR", "CHARACTER")


def _base_type(data_type: Optional[str]) -> str:
    t = str(data_type or "").upper().strip()
    return t.split("(", 1)[0].strip()


def is_orderable_key(key_types: Sequence[Optional[str]]) -> bool:
    """True when every key column is numeric or a date/time type."""
    if not key_types:
        return False
    for t in key_types:
        base = _base_type(t)
        if not any(base == o or base.startswith(o + " ") for o in _ORDERABLE_TYPES):
            # 'TIMESTAMP(6) WITH TIME ZONE' etc. reduce to 'TIMESTAMP' above.
            return False
    return True


def is_fixed_char(data_type: Optional[str]) -> bool:
    return _base_type(data_type) in _FIXED_CHAR_TYPES


def normalise(value: Any, fixed_char: bool = False) -> Any:
    """Engine-neutral form of one value. Numbers become ``Decimal`` (exact) or
    ``float`` (kept for tolerance); dates become naive ``datetime``; binary and LOB
    content becomes an md5 marker; fixed CHAR loses trailing spaces."""
    if value is None:
        return None
    if hasattr(value, "read") and not isinstance(value, (str, bytes, bytearray)):
        return normalise(value.read(), fixed_char)          # Oracle LOB locator
    if isinstance(value, (bytes, bytearray, memoryview)):
        return ("md5", hashlib.md5(bytes(value)).hexdigest())  # nosec B324 - equality only
    if isinstance(value, bool):
        return decimal.Decimal(int(value))
    if isinstance(value, float):
        return value
    if isinstance(value, decimal.Decimal):
        return value.normalize() if value.is_finite() else value
    if isinstance(value, numbers.Integral):
        return decimal.Decimal(int(value))
    if isinstance(value, dt.datetime):
        if value.tzinfo is not None:
            value = value.astimezone(dt.timezone.utc).replace(tzinfo=None)
        return value
    if isinstance(value, dt.date):
        return dt.datetime(value.year, value.month, value.day)
    if isinstance(value, str):
        return value.rstrip(" ") if fixed_char else value
    return str(value)


def compare_values(a: Any, b: Any, tol: float) -> Optional[str]:
    """None when the two NORMALISED values are equal, else the kind of difference."""
    if a is None and b is None:
        return None
    if (a is None and b == "") or (a == "" and b is None):
        return "empty_string_vs_null"
    if a is None or b is None:
        return "value"
    num = (decimal.Decimal, float)
    if isinstance(a, num) and isinstance(b, num):
        if isinstance(a, float) or isinstance(b, float):
            fa, fb = float(a), float(b)
            if math.isnan(fa) or math.isnan(fb):
                return None if math.isnan(fa) and math.isnan(fb) else "value"
            return None if abs(fa - fb) <= tol else "value"
        return None if a == b else "value"
    return None if a == b else "value"


def _key(row: Sequence[Any], key_idx: Sequence[int],
         fixed: Optional[Sequence[bool]] = None) -> tuple:
    return tuple(normalise(row[i], bool(fixed and fixed[i])) for i in key_idx)


class _Tally:
    def __init__(self, columns: Sequence[str], fixed: Sequence[bool], tol: float):
        self.columns, self.fixed, self.tol = list(columns), list(fixed), tol
        self.rows_compared = 0
        self.mismatched_rows = 0
        self.first: Optional[Dict[str, Any]] = None

    def _record(self, key, column, kind, src=None, tgt=None):
        self.mismatched_rows += 1
        if self.first is None:
            self.first = {"key": [_plain(k) for k in key], "column": column, "kind": kind,
                          "source": _show(src), "target": _show(tgt)}

    def rows(self, key, srow, trow) -> None:
        self.rows_compared += 1
        for i, col in enumerate(self.columns):
            a = normalise(srow[i], self.fixed[i])
            b = normalise(trow[i], self.fixed[i])
            kind = compare_values(a, b, self.tol)
            if kind:
                self._record(key, col, kind, a, b)
                return  # one row counts once; the first column is reported

    def missing(self, key, side: str) -> None:
        self._record(key, None, "missing_in_target" if side == "source" else "extra_in_target")

    def result(self, strategy: str) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "status": MISMATCH if self.mismatched_rows else MATCH,
            "strategy": strategy, "rows_compared": self.rows_compared,
            "mismatched_rows": self.mismatched_rows}
        if self.first:
            out["first"] = self.first
        return out


def _plain(v: Any) -> Any:
    """A key value safe for YAML/JSON reports (no Decimal or datetime objects)."""
    if isinstance(v, decimal.Decimal):
        return int(v) if v == v.to_integral_value() else str(v)
    if isinstance(v, (dt.datetime, dt.date)):
        return v.isoformat()
    if isinstance(v, tuple):
        return str(v)
    return v


def _show(v: Any) -> Optional[str]:
    if v is None:
        return None
    s = str(v)
    return s if len(s) <= 80 else s[:77] + "..."


def compare_rows(source_rows: Iterable[Sequence[Any]],
                 target_rows: Iterable[Sequence[Any]], *,
                 columns: Sequence[str], key_idx: Sequence[int],
                 orderable: bool, fixed_char: Optional[Sequence[bool]] = None,
                 tol: float = 1e-9, map_cap: int = DEFAULT_MAP_CAP,
                 sampled: bool = False) -> Dict[str, Any]:
    """Compare two row streams with identical column order.

    ``key_idx`` are the positions of the primary-key columns. When ``orderable`` is
    true both streams MUST already be sorted by the key (``ORDER BY`` on numeric /
    date keys sorts the same on every engine). ``sampled`` means each side was cut
    to its first N rows, so rows past the shorter side's last key are not reported
    as missing or extra (they were simply not read).
    """
    if not key_idx:
        return {"status": SKIPPED, "reason": "no primary key"}
    fixed = list(fixed_char or [False] * len(columns))
    tally = _Tally(columns, fixed, tol)
    if orderable:
        _merge(iter(source_rows), iter(target_rows), key_idx, tally, sampled)
        return tally.result("merge")
    return _map(source_rows, target_rows, key_idx, tally, map_cap, sampled)


def _merge(src: Iterator, tgt: Iterator, key_idx, tally: _Tally, sampled: bool) -> None:
    s, t = next(src, None), next(tgt, None)
    while s is not None and t is not None:
        ks, kt = _key(s, key_idx, tally.fixed), _key(t, key_idx, tally.fixed)
        if ks == kt:
            tally.rows(ks, s, t)
            s, t = next(src, None), next(tgt, None)
        elif ks < kt:
            tally.missing(ks, "source")
            s = next(src, None)
        else:
            tally.missing(kt, "target")
            t = next(tgt, None)
    if sampled:
        return
    while s is not None:
        tally.missing(_key(s, key_idx, tally.fixed), "source")
        s = next(src, None)
    while t is not None:
        tally.missing(_key(t, key_idx, tally.fixed), "target")
        t = next(tgt, None)


def _map(source_rows, target_rows, key_idx, tally: _Tally, cap: int,
         sampled: bool) -> Dict[str, Any]:
    by_key: Dict[tuple, Sequence[Any]] = {}
    for n, row in enumerate(target_rows, 1):
        if n > cap:
            return {"status": SKIPPED, "strategy": "map",
                    "reason": f"text key over cap ({cap:,} rows)"}
        by_key[_key(row, key_idx, tally.fixed)] = row
    for row in source_rows:
        k = _key(row, key_idx, tally.fixed)
        trow = by_key.pop(k, None)
        if trow is None:
            tally.missing(k, "source")
        else:
            tally.rows(k, row, trow)
    if not sampled:
        for k in by_key:
            tally.missing(k, "target")
    return tally.result("map")


def plan_columns(source_typed: Sequence[Tuple[str, str]], pk: Sequence[str],
                 target_cols: Optional[Sequence[str]] = None
                 ) -> Tuple[List[str], List[str], List[int], List[bool], List[str]]:
    """Columns to compare and where the key sits.

    Returns ``(source_cols, target_cols, key_idx, fixed_char, missing_on_target)``.
    Target names are the source names lower-cased, as the data loader writes them.
    """
    src_cols = [c for c, _ in source_typed]
    tgt = [c.lower() for c in src_cols]
    missing = [c for c in tgt if target_cols is not None and c not in set(target_cols)]
    upper = [c.upper() for c in src_cols]
    key_idx = [upper.index(p.upper()) for p in pk if p.upper() in upper]
    if len(key_idx) != len(pk):
        key_idx = []
    fixed = [is_fixed_char(t) for _, t in source_typed]
    return src_cols, tgt, key_idx, fixed, missing
