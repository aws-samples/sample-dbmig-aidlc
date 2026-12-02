"""Value-level comparison for ``dbmig compare`` (pure logic, no database).

Row counts alone report "match" when a value changed in transit and the count did
not. This module compares the VALUES of rows keyed by the primary key, after
normalising engine differences (decimal scale, date vs timestamp, LOBs, fixed-CHAR
padding, JSON formatting) and applying the user's per-column comparison rules. It
works on one bounded partition at a time; ``dbmig.value_check`` plans the partitions
and reads them from both databases.

Two ways to pair rows, chosen per partition:

* **merge**: both sides read the same numeric key range in key order and are walked
  together (numbers sort the same on every engine).
* **map**: the target rows of one partition (looked up by the source's keys) are put
  in a ``key -> row`` dict and the source rows are matched against it. Used for text,
  date and composite keys, whose sort order differs between engines.

Kinds of difference reported per row:

* ``value`` - the normalised values differ.
* ``empty_string_vs_null`` - one side has ``''`` and the other NULL. Oracle stores
  ``''`` as NULL, so a target ``''`` is a real behavioural difference (``IS NULL``
  queries stop matching); it is reported unless a rule says ``empty_string_as_null``.
* ``missing_in_target`` / ``extra_in_target`` - a key exists on one side only.
"""
from __future__ import annotations

import datetime as dt
import decimal
import hashlib
import json
import math
import numbers
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

MATCH, MISMATCH, SKIPPED = "match", "mismatch", "skipped"
# Decimal context for normalising: Oracle NUMBER holds up to 38-40 significant digits and
# PostgreSQL numeric far more; the default 28-digit context would round them.
_CTX = decimal.Context(prec=1000)

# Source data types whose values sort identically on every supported engine.
_ORDERABLE_TYPES = (
    "NUMBER", "INTEGER", "INT", "SMALLINT", "TINYINT", "BIGINT", "DECIMAL", "NUMERIC",
    "FLOAT", "REAL", "DOUBLE", "BINARY_FLOAT", "BINARY_DOUBLE", "MONEY", "SMALLMONEY",
    "DATE", "TIMESTAMP", "DATETIME", "DATETIME2", "SMALLDATETIME", "DATETIMEOFFSET",
)
# Fixed-width character types: the database pads them with spaces, and engines
# disagree on whether the padding is returned, so trailing spaces are ignored.
_FIXED_CHAR_TYPES = ("CHAR", "NCHAR", "CHARACTER")
# Target column types holding JSON (PostgreSQL returns dict/list, MySQL spaced text).
_JSON_TYPES = ("json", "jsonb")
# Source large-object types (testing.equivalence.values.lob applies to these).
_LOB_TYPES = ("CLOB", "NCLOB", "BLOB", "LONG", "LONG RAW", "TEXT", "NTEXT", "IMAGE", "XMLTYPE")
_MAX_SUFFIX = "(MAX)"

Progress = Callable[[int], None]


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
            return False
    return True


def is_fixed_char(data_type: Optional[str]) -> bool:
    return _base_type(data_type) in _FIXED_CHAR_TYPES


def is_json_type(data_type: Optional[str]) -> bool:
    return str(data_type or "").strip().lower() in _JSON_TYPES


def is_lob_type(data_type: Optional[str]) -> bool:
    t = str(data_type or "").upper()
    return _base_type(t) in _LOB_TYPES or t.replace(" ", "").endswith(_MAX_SUFFIX)


# ---- per-column comparison options ---------------------------------------------

@dataclass
class ColumnOpts:
    """How one column is compared. Built from the column types, the
    ``testing.equivalence.values.lob`` setting and the user's rules."""
    fixed_char: bool = False
    json: bool = False
    ignore: bool = False            # rule ``compare: ignore`` or ``lob: skip``
    as_text: bool = False           # a SQL rule ran on both sides: compare the text
    lob_prefix: Optional[int] = None  # compare only the first N characters / bytes
    numeric_scale: Optional[int] = None
    timestamp_precision: Optional[int] = None  # 0..6 fractional digits kept
    tolerance: Optional[float] = None
    trim: bool = False
    case_insensitive: bool = False
    empty_string_as_null: bool = False
    interval: bool = False          # compare as (months, microseconds) — see INTERVAL_PG
    rule: Optional[str] = None      # id of the rule that set these options


# A PostgreSQL ``interval`` reaches Python as ``timedelta``, with months turned into 30
# days, so ``INTERVAL '3-7' YEAR TO MONTH`` would read as 1305 days. The target reads
# intervals through this expression instead: exact months and microseconds as text.
INTERVAL_PG = ("((EXTRACT(YEAR FROM ${column}) * 12 + EXTRACT(MONTH FROM ${column}))::bigint"
               "::text || ',' || ((EXTRACT(DAY FROM ${column}) * 86400 "
               "+ EXTRACT(HOUR FROM ${column}) * 3600 + EXTRACT(MINUTE FROM ${column}) * 60 "
               "+ EXTRACT(SECOND FROM ${column})) * 1000000)::bigint::text)")


def interval_form(value: Any) -> Any:
    """``"months,microseconds"`` for an Oracle interval (``IntervalYM`` or
    ``timedelta``), matching ``INTERVAL_PG`` on the target; text passes through."""
    if isinstance(value, str):
        return value
    if isinstance(value, dt.timedelta):
        us = (value.days * 86400 + value.seconds) * 1_000_000 + value.microseconds
        return f"0,{us}"
    if hasattr(value, "years") and hasattr(value, "months"):
        return f"{int(value.years) * 12 + int(value.months)},0"
    return str(value)


# ---- JSON ----------------------------------------------------------------------

def _num_text(v: Any) -> str:
    d = v if isinstance(v, decimal.Decimal) else decimal.Decimal(repr(v))
    if not d.is_finite():
        return str(d)
    d = d.normalize(_CTX)
    return format(d, "f") if d != 0 else "0"


def canonical_json(obj: Any) -> str:
    """Deterministic text for a parsed JSON value: sorted keys, no spacing, numbers
    by value (``1.50`` == ``1.5``), so engine formatting does not matter."""
    if obj is None:
        return "null"
    if isinstance(obj, bool):
        return "true" if obj else "false"
    if isinstance(obj, (int, float, decimal.Decimal)):
        return _num_text(obj)
    if isinstance(obj, str):
        return json.dumps(obj, ensure_ascii=False)
    if isinstance(obj, dict):
        return "{" + ",".join(json.dumps(str(k), ensure_ascii=False) + ":" + canonical_json(v)
                              for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))) + "}"
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(canonical_json(v) for v in obj) + "]"
    return json.dumps(str(obj), ensure_ascii=False)


def _json_form(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value).decode("utf-8", "replace")
    if isinstance(value, str):
        try:
            value = json.loads(value, parse_float=decimal.Decimal)
        except ValueError:
            return value
    return ("json", canonical_json(value))


# ---- normalisation ---------------------------------------------------------------

def _read_lob(value: Any, prefix: Optional[int]) -> Any:
    if prefix is not None:
        try:
            return value.read(1, prefix)        # python-oracledb LOB: offset is 1-based
        except TypeError:
            return value.read()[:prefix]
    return value.read()


def normalise(value: Any, fixed_char: bool = False, json_col: bool = False,
              opts: Optional[ColumnOpts] = None) -> Any:
    """Engine-neutral form of one value. Numbers become ``Decimal`` (exact) or
    ``float`` (kept for tolerance); dates become naive ``datetime``; binary and LOB
    content becomes a content digest; fixed CHAR loses trailing spaces; JSON becomes
    canonical text. ``opts`` (from rules / LOB settings) adds rounding, trimming,
    case folding and LOB prefixes."""
    o = opts or ColumnOpts(fixed_char=fixed_char, json=json_col)
    if value is None or o.ignore:
        return None
    if hasattr(value, "read") and not isinstance(value, (str, bytes, bytearray)):
        value = _read_lob(value, o.lob_prefix)          # Oracle LOB locator
    elif o.lob_prefix is not None and isinstance(value, (str, bytes, bytearray, memoryview)):
        value = value[:o.lob_prefix]
    if o.as_text:
        v = value.decode("utf-8", "replace") if isinstance(value, (bytes, bytearray)) else str(value)
        return _text_opts(v, o)
    if o.interval:
        return interval_form(value)
    if o.json or isinstance(value, (dict, list)):
        return _json_form(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        # Equality only: a 128-bit BLAKE2b digest stands in for the bytes.
        return ("digest", hashlib.blake2b(bytes(value), digest_size=16).hexdigest())
    if isinstance(value, bool):
        return decimal.Decimal(int(value))
    if isinstance(value, float):
        if o.numeric_scale is not None and math.isfinite(value):
            return decimal.Decimal(repr(value)).quantize(
                decimal.Decimal(1).scaleb(-o.numeric_scale), rounding=decimal.ROUND_HALF_UP,
                context=_CTX).normalize(_CTX)
        return value
    if isinstance(value, decimal.Decimal):
        if not value.is_finite():
            return value
        if o.numeric_scale is not None:
            value = value.quantize(decimal.Decimal(1).scaleb(-o.numeric_scale),
                                   rounding=decimal.ROUND_HALF_UP, context=_CTX)
        return value.normalize(_CTX)
    if isinstance(value, numbers.Integral):
        return decimal.Decimal(int(value))
    if isinstance(value, dt.datetime):
        if value.tzinfo is not None:
            value = value.astimezone(dt.timezone.utc).replace(tzinfo=None)
        if o.timestamp_precision is not None:
            p = max(0, min(6, o.timestamp_precision))
            value = value.replace(microsecond=(value.microsecond // 10 ** (6 - p)) * 10 ** (6 - p))
        return value
    if isinstance(value, dt.date):
        return dt.datetime(value.year, value.month, value.day)
    if isinstance(value, str):
        if o.fixed_char:
            value = value.rstrip(" ")
        return _text_opts(value, o)
    return str(value)


def _text_opts(v: str, o: ColumnOpts) -> str:
    if o.trim:
        v = v.strip()
    if o.case_insensitive:
        v = v.casefold()
    return v


def compare_values(a: Any, b: Any, tol: float,
                   opts: Optional[ColumnOpts] = None) -> Optional[str]:
    """None when the two NORMALISED values are equal, else the kind of difference."""
    if opts is not None:
        if opts.ignore:
            return None
        if opts.empty_string_as_null:
            a = None if a == "" else a
            b = None if b == "" else b
        if opts.tolerance is not None:
            tol = opts.tolerance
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
            if fa == fb:                       # also +inf == +inf (inf - inf is NaN)
                return None
            if math.isnan(fa) or math.isnan(fb):
                return None if math.isnan(fa) and math.isnan(fb) else "value"
            return None if abs(fa - fb) <= tol else "value"
        if opts is not None and opts.tolerance is not None:
            return None if abs(a - b) <= decimal.Decimal(repr(opts.tolerance)) else "value"
        return None if a == b else "value"
    return None if a == b else "value"


def _key(row: Sequence[Any], key_idx: Sequence[int], opts: Sequence[ColumnOpts]) -> tuple:
    return tuple(normalise(row[i], opts=ColumnOpts(fixed_char=opts[i].fixed_char))
                 for i in key_idx)


def key_of(row: Sequence[Any], key_idx: Sequence[int], opts: Sequence[ColumnOpts]) -> tuple:
    """Normalised key of a row (for pairing rows and for retry lookups)."""
    return _key(row, key_idx, opts)


# ---- tally -----------------------------------------------------------------------

class Tally:
    """Counts and the first ``keep`` mismatch records of one partition (or table)."""

    def __init__(self, columns: Sequence[str], opts: Sequence[ColumnOpts], tol: float,
                 keep: int = 1000, redact: bool = False,
                 progress: Optional[Progress] = None, every_rows: int = 100_000,
                 every_secs: float = 5.0):
        self.columns, self.opts, self.tol = list(columns), list(opts), tol
        self.keep, self.redact = keep, redact
        self.rows_compared = 0
        self.mismatched_rows = 0
        self.kinds: Dict[str, int] = {}
        self.records: List[Dict[str, Any]] = []
        self._progress, self._every_rows, self._every_secs = progress, every_rows, every_secs
        self._last_rows, self._last_t = 0, time.monotonic()

    def norm_row(self, row: Sequence[Any]) -> List[Any]:
        return [normalise(row[i], opts=self.opts[i]) for i in range(len(self.columns))]

    def _record(self, key, column, kind, src=None, tgt=None, raw_key=None, rule=None):
        self.mismatched_rows += 1
        self.kinds[kind] = self.kinds.get(kind, 0) + 1
        if len(self.records) < self.keep:
            shown = raw_key if raw_key is not None else key
            rec: Dict[str, Any] = {"key": [plain(k) for k in shown], "column": column,
                                   "kind": kind}
            if not self.redact and kind not in ("missing_in_target", "extra_in_target"):
                rec["source"], rec["target"] = show(src), show(tgt)
                at = first_difference(src, tgt)
                if at is not None:
                    rec["differs_at"] = at
            if rule:
                rec["rule"] = rule
            if raw_key is not None:
                rec["_raw_key"] = list(raw_key)
            self.records.append(rec)

    def _tick(self) -> None:
        if self._progress is None:
            return
        now = time.monotonic()
        if (self.rows_compared - self._last_rows >= self._every_rows
                or now - self._last_t >= self._every_secs):
            self._last_rows, self._last_t = self.rows_compared, now
            self._progress(self.rows_compared)

    def rows(self, key, srow, trow, raw_key=None) -> None:
        self.rows_compared += 1
        a_row, b_row = self.norm_row(srow), self.norm_row(trow)
        for i, col in enumerate(self.columns):
            kind = compare_values(a_row[i], b_row[i], self.tol, self.opts[i])
            if kind:
                self._record(key, col, kind, a_row[i], b_row[i], raw_key, self.opts[i].rule)
                break  # one row counts once; the first column is reported
        self._tick()

    def missing(self, key, side: str, raw_key=None) -> None:
        self._record(key, None, "missing_in_target" if side == "source" else "extra_in_target",
                     raw_key=raw_key)

    def result(self, strategy: str) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "status": MISMATCH if self.mismatched_rows else MATCH,
            "strategy": strategy, "rows_compared": self.rows_compared,
            "mismatched_rows": self.mismatched_rows}
        if self.kinds:
            out["kinds"] = dict(self.kinds)
        if self.records:
            out["first"] = {k: v for k, v in self.records[0].items() if not k.startswith("_")}
            out["records"] = self.records
        return out


def plain(v: Any) -> Any:
    """A key value safe for YAML/JSON reports (no Decimal or datetime objects)."""
    if isinstance(v, decimal.Decimal):
        if not v.is_finite():
            return str(v)
        return int(v) if v == v.to_integral_value() else _num_text(v)
    if isinstance(v, (bytes, bytearray, memoryview)):
        return bytes(v).hex()
    if isinstance(v, (dt.datetime, dt.date)):
        return v.isoformat()
    if isinstance(v, tuple):
        return str(v[1]) if len(v) == 2 and v[0] in ("json", "digest") else str(v)
    return v


def first_difference(a: Any, b: Any) -> Optional[int]:
    """1-based position of the first differing character of two long texts (the
    shown values are cut at 80 characters, which may hide where they differ)."""
    if not (isinstance(a, str) and isinstance(b, str)) or max(len(a), len(b)) <= 80:
        return None
    n = min(len(a), len(b))
    for i in range(n):
        if a[i] != b[i]:
            return i + 1
    return n + 1


def show(v: Any) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, tuple) and len(v) == 2 and v[0] == "json":
        v = v[1]
    elif isinstance(v, tuple) and len(v) == 2 and v[0] == "digest":
        v = f"digest:{v[1]}"
    elif isinstance(v, decimal.Decimal):
        v = _num_text(v)
    s = str(v)
    return s if len(s) <= 80 else s[:77] + "..."


# ---- pairing -----------------------------------------------------------------------

def compare_rows(source_rows: Iterable[Sequence[Any]],
                 target_rows: Iterable[Sequence[Any]], *,
                 columns: Sequence[str], key_idx: Sequence[int],
                 orderable: bool, fixed_char: Optional[Sequence[bool]] = None,
                 json_cols: Optional[Sequence[bool]] = None,
                 opts: Optional[Sequence[ColumnOpts]] = None,
                 tol: float = 1e-9, sampled: bool = False, keep: int = 1000,
                 redact: bool = False, progress: Optional[Progress] = None) -> Dict[str, Any]:
    """Compare two row sets with identical column order (one partition).

    ``orderable``: both sides are sorted by a numeric key and are walked together
    (merge); otherwise the target rows are put in a dict by key (map). ``sampled``:
    the source was cut to a sample, so target keys it did not read are not extras.
    """
    if not key_idx:
        return {"status": SKIPPED, "reason": "no primary key"}
    if opts is None:
        n = len(columns)
        fx = list(fixed_char or [False] * n)
        js = list(json_cols or [False] * n)
        opts = [ColumnOpts(fixed_char=fx[i], json=js[i]) for i in range(n)]
    tally = Tally(columns, opts, tol, keep=keep, redact=redact, progress=progress)
    if orderable:
        _merge(iter(source_rows), iter(target_rows), key_idx, tally, sampled)
        return tally.result("merge")
    _map(source_rows, target_rows, key_idx, tally, sampled)
    return tally.result("map")


def _merge(src: Iterator, tgt: Iterator, key_idx, tally: Tally, sampled: bool) -> None:
    o = tally.opts
    s, t = next(src, None), next(tgt, None)
    while s is not None and t is not None:
        ks, kt = _key(s, key_idx, o), _key(t, key_idx, o)
        if ks == kt:
            tally.rows(ks, s, t, raw_key=[s[i] for i in key_idx])
            s, t = next(src, None), next(tgt, None)
        elif ks < kt:
            tally.missing(ks, "source", raw_key=[s[i] for i in key_idx])
            s = next(src, None)
        else:
            tally.missing(kt, "target", raw_key=[t[i] for i in key_idx])
            t = next(tgt, None)
    if sampled:
        return
    while s is not None:
        tally.missing(_key(s, key_idx, o), "source", raw_key=[s[i] for i in key_idx])
        s = next(src, None)
    while t is not None:
        tally.missing(_key(t, key_idx, o), "target", raw_key=[t[i] for i in key_idx])
        t = next(tgt, None)


def _map(source_rows, target_rows, key_idx, tally: Tally, sampled: bool) -> None:
    o = tally.opts
    by_key: Dict[tuple, Sequence[Any]] = {_key(r, key_idx, o): r for r in target_rows}
    for row in source_rows:
        k = _key(row, key_idx, o)
        trow = by_key.pop(k, None)
        raw = [row[i] for i in key_idx]
        if trow is None:
            tally.missing(k, "source", raw_key=raw)
        else:
            tally.rows(k, row, trow, raw_key=raw)
    if not sampled:
        for k, r in by_key.items():
            tally.missing(k, "target", raw_key=[r[i] for i in key_idx])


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
