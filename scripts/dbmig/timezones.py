"""Time zone alignment check (Inception).

Oracle ``SYSDATE``/``SYSTIMESTAMP`` and SQL Server ``GETDATE()``/``SYSDATETIME()``
return the SOURCE SERVER's local time. Converted code keeps native target functions
(PostgreSQL ``statement_timestamp()::timestamp``, MySQL ``NOW()``), which return the time in the
SESSION's zone: the target's configured zone unless the client changes it (pgJDBC
sets it to the JVM's zone). Stored DATE/datetime values were also written in the
source server's zone. So the conversion is only equivalent when three zones agree:

- the source server's zone (detected as an offset; the region name comes from
  ``time_zone.source`` in migration-config.yaml, because only a name such as
  ``Australia/Sydney`` covers daylight saving),
- the target's default session zone (detected),
- the application's session zone (``time_zone.client``; it cannot be detected).

``./dbmig test-connection --project <P>`` runs :func:`check` and records a
``time_zone_alignment`` decision when they differ, so the difference is settled at the
Inception gate instead of being handled in converted code.
"""
from __future__ import annotations

import datetime as _dt
import re
from typing import Any, Dict, List, Optional

_FIXED = re.compile(r"^(?:UTC|GMT)?\s*([+-])(\d{1,2}):?(\d{2})$", re.IGNORECASE)
_UTC_NAMES = {"utc", "gmt", "z", "etc/utc", "etc/gmt", "universal", "zulu"}

KIND = "time_zone_alignment"
OBJECT = "TIME_ZONE"


_SAFE_ZONE = re.compile(r"^[A-Za-z0-9_+\-/:]{1,64}$")


def safe_zone_name(zone: str) -> str:
    """Validate a zone name before it is written into a statement that cannot bind it
    (Oracle ALTER SESSION). Raises ValueError for anything but zone-name characters."""
    z = str(zone or "").strip()
    if not _SAFE_ZONE.match(z):
        raise ValueError(f"invalid time zone name: {zone!r}")
    return z


def fmt_offset(minutes: Optional[int]) -> str:
    if minutes is None:
        return "unknown offset"
    sign = "+" if minutes >= 0 else "-"
    m = abs(int(minutes))
    return f"UTC{sign}{m // 60:02d}:{m % 60:02d}"


def _zone(name: str):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - unknown name, or no tz database installed
        return None


def offset_minutes(name: Optional[str], when: Optional[_dt.datetime] = None) -> Optional[int]:
    """UTC offset of zone ``name`` at ``when`` (aware, default now), or None when the
    name is not a known zone. Accepts IANA names, UTC/GMT and fixed offsets (+10:00)."""
    if not name:
        return None
    s = str(name).strip()
    if s.lower() in _UTC_NAMES:
        return 0
    m = _FIXED.match(s)
    if m:
        v = int(m.group(2)) * 60 + int(m.group(3))
        return -v if m.group(1) == "-" else v
    z = _zone(s)
    if z is None:
        return None
    when = when or _dt.datetime.now(_dt.timezone.utc)
    off = when.astimezone(z).utcoffset()
    return int(off.total_seconds() // 60) if off is not None else None


def known(name: Optional[str]) -> bool:
    return offset_minutes(name) is not None


def _year_samples(now: _dt.datetime) -> List[_dt.datetime]:
    """The 1st and 15th of each month over the next twelve months (noon UTC): enough
    to see every daylight-saving period of a zone."""
    out = []
    y, mth = now.year, now.month
    for i in range(12):
        yy, mm = y + (mth - 1 + i) // 12, (mth - 1 + i) % 12 + 1
        for d in (1, 15):
            out.append(_dt.datetime(yy, mm, d, 12, tzinfo=_dt.timezone.utc))
    return out


def differs_during_year(a: str, b: str, now: Optional[_dt.datetime] = None) -> List[str]:
    """Dates (YYYY-MM-DD) within the next year when zones ``a`` and ``b`` have
    different offsets; [] when they keep the same clock."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    return [t.date().isoformat() for t in _year_samples(now)
            if offset_minutes(a, t) != offset_minutes(b, t)]


def _compare(label_a: str, a_name: Optional[str], a_off: Optional[int],
             label_b: str, b_name: Optional[str], b_off: Optional[int],
             now: _dt.datetime) -> Dict[str, Any]:
    """{'status': aligned|aligned_now|mismatch|unknown, 'message': str}."""
    if a_name and b_name and known(a_name) and known(b_name):
        dates = differs_during_year(a_name, b_name, now)
        if not dates:
            return {"status": "aligned",
                    "message": f"{label_a} ({a_name}) and {label_b} ({b_name}) keep the same clock all year"}
        now_a, now_b = offset_minutes(a_name, now), offset_minutes(b_name, now)
        when = ("now" if now_a != now_b else f"from {dates[0]} (daylight saving)")
        return {"status": "mismatch",
                "message": f"{label_a} {a_name} ({fmt_offset(now_a)} now) and {label_b} "
                           f"{b_name} ({fmt_offset(now_b)} now) differ {when}"}
    if a_off is None or b_off is None:
        return {"status": "unknown",
                "message": f"cannot compare {label_a} and {label_b}: offset not available"}
    if a_off != b_off:
        return {"status": "mismatch",
                "message": f"{label_a} is {fmt_offset(a_off)} but {label_b} is {fmt_offset(b_off)}"}
    return {"status": "aligned_now",
            "message": f"{label_a} and {label_b} are both {fmt_offset(a_off)} now; set "
                       "time_zone.source to the source server's region name to also check "
                       "daylight-saving changes"}


def assess(source: Dict[str, Any], target: Dict[str, Any], cfg: Optional[Dict[str, Any]],
           *, target_engine: str = "", now: Optional[_dt.datetime] = None) -> Dict[str, Any]:
    """Compare the detected source/target zones with the configured names.

    ``source``/``target`` are what the engines report: ``{name, offset_minutes, hint}``.
    ``cfg`` is migration-config.yaml ``time_zone`` (``source``, ``client``)."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    cfg = cfg or {}
    notes: List[str] = []
    src_off = source.get("offset_minutes")
    src_name = cfg.get("source") or None
    client = cfg.get("client") or None

    if src_name and not known(src_name):
        notes.append(f"time_zone.source '{src_name}' is not a known time zone name "
                     "(use an IANA name such as Australia/Sydney)")
        src_name = None
    if src_name and src_off is not None and offset_minutes(src_name, now) != src_off:
        notes.append(f"time_zone.source {src_name} is {fmt_offset(offset_minutes(src_name, now))} "
                     f"now, but the source server reports {fmt_offset(src_off)}: check the setting; "
                     "the detected offset is used")
        src_name = None
    if client and not known(client):
        notes.append(f"time_zone.client '{client}' is not a known time zone name")
        client = None

    tgt_name = target.get("name")
    tgt_name = tgt_name if tgt_name and known(tgt_name) else None
    checks = [dict(_compare("source server", src_name, src_off, "target default",
                            tgt_name, target.get("offset_minutes"), now), pair="source-target")]
    if client:
        checks.append(dict(_compare("source server", src_name, src_off, "client session",
                                    client, offset_minutes(client, now), now),
                           pair="source-client"))
    else:
        if target_engine == "postgresql":
            notes.append("time_zone.client is not set: confirm the application's session zone. "
                         "PostgreSQL JDBC sets the session zone to the JVM's zone, so "
                         "converted SYSDATE / GETDATE() code follows the application servers, not the database")
        else:
            notes.append("time_zone.client is not set: confirm the application's session zone "
                         "matches the source server's")

    statuses = {c["status"] for c in checks}
    status = ("mismatch" if "mismatch" in statuses else
              "unknown" if "unknown" in statuses else
              "aligned_now" if "aligned_now" in statuses else "aligned")
    return {
        "status": status,
        "source": {"name": src_name, "offset": fmt_offset(src_off), "hint": source.get("hint")},
        "target": {"name": target.get("name"), "offset": fmt_offset(target.get("offset_minutes"))},
        "client": {"name": client, "offset": fmt_offset(offset_minutes(client, now)) if client else None},
        "checks": checks,
        "notes": notes,
    }


def decision_options(result: Dict[str, Any], target_engine: str) -> List[Dict[str, Any]]:
    """Options for the ``time_zone_alignment`` decision. Labels carry the zones because
    the answered label is what reaches the conversion context."""
    src = result["source"]["name"] or f"the source server zone ({result['source']['offset']})"
    param = "time_zone" if target_engine == "mysql" else "timezone"
    # (p) = the fractional-second precision of the converted function (0 for SYSDATE, 3 for
    # GETDATE()), as in the pair's non-portable-constructs rules.
    explicit = ("CONVERT_TZ(UTC_TIMESTAMP(p), '+00:00', '<zone>')" if target_engine == "mysql"
                else "(statement_timestamp() AT TIME ZONE '<zone>')::timestamp(p)")
    return [
        {"id": "align", "recommended": True,
         "label": f"Align: set the target's {param} parameter to {src} and pin application "
                  "sessions to it; convert server-time functions with native functions"},
        {"id": "utc",
         "label": "Move to UTC on purpose: the data load and application must shift stored "
                  f"date/time values from {src} (outside dbmig); convert with native functions"},
        {"id": "explicit",
         "label": f"Keep the zones: convert server-time functions to {explicit.replace('<zone>', src)} "
                  "at every call site, p = the source function's precision"},
        {"id": "accept",
         "label": "Accept the difference: the application does not rely on server-local time"},
    ]


def detect(src, tgt) -> Dict[str, Dict[str, Any]]:
    """Ask both adapters; an adapter that cannot tell returns offset None."""
    out = {}
    for side, eng in (("source", src), ("target", tgt)):
        try:
            out[side] = eng.server_time_zone() or {}
        except Exception as exc:  # noqa: BLE001 - a missing privilege must not fail the check
            out[side] = {"name": None, "offset_minutes": None, "hint": f"not detected: {exc}"}
    return out


def record(project: str, result: Dict[str, Any], target_engine: str) -> Optional[Dict[str, Any]]:
    """Raise the decision on a mismatch; withdraw an open one once the zones agree."""
    from . import config, console
    from . import decisions as dec
    from .project import load
    try:
        proj = load(config.workspace_dir(project))
    except Exception as exc:  # noqa: BLE001
        console.warn(f"could not record the time zone check: {exc}")
        return None
    existing = next((d for d in proj.decisions if d.get("kind") == KIND
                     and d.get("status") != "withdrawn"), None)
    if result["status"] != "mismatch":
        if existing and existing.get("status") == "open":
            dec.withdraw(proj, existing["id"], by="step:test-connection",
                         reason="the source, target and client time zones now agree")
            console.info(f"decision {existing['id']} [{KIND}] withdrawn: the zones now agree")
        return None
    if existing:
        if existing.get("status") == "decided":
            console.info(f"time zones differ; decision {existing['id']} already answered: "
                         f"{dec.option_label(existing)}")
        return existing
    detail = "; ".join(c["message"] for c in result["checks"] if c["status"] == "mismatch")
    d, _ = dec.raise_decision(
        proj, phase="inception", kind=KIND, objects=[OBJECT],
        question="The source server, target and client time zones differ. Converted "
                 "SYSDATE/GETDATE() code and stored date/time values depend on the source "
                 "server's zone. How should this be handled?",
        options=decision_options(result, target_engine),
        raised_by="step:test-connection", detail=detail)
    tail = (f"answered by questionnaire policy: {dec.option_label(d)}"
            if d["status"] == "decided" else "open — ask the user")
    console.info(f"decision {d['id']} [{KIND}]: {tail}")
    return d
