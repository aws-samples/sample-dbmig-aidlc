"""``dbmig test-connection`` — verify source/target connectivity via adapters.

With both sides connected it also runs the time zone alignment check (see
``dbmig.timezones``); ``--project`` records a decision when the zones differ."""
from __future__ import annotations

from .. import config, console, engines, timezones
from ..connections import load_pair


def run(args) -> int:
    try:
        pair = load_pair()
    except config.ConfigError as exc:
        console.err(str(exc))
        return 2

    sides = ["source", "target"] if args.side == "both" else [args.side]
    rc = 0
    connected = {}
    try:
        for side in sides:
            if side not in pair:
                console.err(f"{side}: not defined in the connections file")
                rc = 1
                continue
            console.info(f"Testing {side.upper()}: {pair[side].safe()}")
            try:
                eng = (engines.get_source_engine(pair) if side == "source"
                       else engines.get_target_engine(pair))
            except config.ConfigError as exc:
                console.err(f"{side}: {exc}")
                rc = 1
                continue
            try:
                if eng.ping():
                    console.ok(f"{side}: connected — {eng.server_version()}")
                    for warning in eng.preflight_warnings():
                        console.warn(f"{side}: {warning}")
                    connected[side] = eng
                else:
                    console.err(f"{side}: ping query did not return expected value")
                    rc = 1
                    eng.close()
            except Exception as exc:  # noqa: BLE001
                console.err(f"{side}: connection/query failed: {exc}")
                rc = 1
                eng.close()

        if rc == 0 and len(connected) == 2:
            _time_zone_check(connected["source"], connected["target"],
                             config.normalize_engine(pair["target"].engine), getattr(args, "tz_project", None))
    finally:
        for eng in connected.values():
            eng.close()

    if rc == 0:
        console.ok("Connectivity OK.")
    else:
        console.err("Connectivity check failed.")
    return rc


def _time_zone_check(src, tgt, target_engine: str, project) -> None:
    """Print the source/target/client zone comparison; record it with --project."""
    found = timezones.detect(src, tgt)
    cfg = config.load_migration_config().get("time_zone") or {}
    res = timezones.assess(found["source"], found["target"], cfg, target_engine=target_engine)
    s, t, c = res["source"], res["target"], res["client"]
    console.heading("Time zones (SYSDATE / GETDATE() use the source server's zone)")
    print(f"  source server   {s['name'] or '(name not set: time_zone.source)'}  {s['offset']}"
          + (f"  — {s['hint']}" if s.get("hint") else ""))
    print(f"  target default  {t['name'] or 'unknown'}  {t['offset']}")
    print(f"  client session  {c['name'] or '(not set: time_zone.client)'}"
          + (f"  {c['offset']}" if c.get("offset") else ""))
    for chk in res["checks"]:
        (console.warn if chk["status"] in ("mismatch", "unknown") else console.info)(
            f"time zones: {chk['message']}")
    for note in res["notes"]:
        console.info(f"time zones: {note}")
    if res["status"] == "mismatch":
        console.warn("TIME ZONE MISMATCH: converted SYSDATE/GETDATE() code would return a "
                     "different time than the source. Settle it at the Inception gate "
                     "(decision time_zone_alignment).")
    if project:
        timezones.record(config.sanitize_project(project), res, target_engine)
