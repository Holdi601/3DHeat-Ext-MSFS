"""
heat3d-msfs: the MSFS 2024 flight recorder's command line (docs/recorder.md).

    heat3d-msfs record  [-o OUT] [--own-core R] [--own-full R] [--ai-core R] [--ai-full R] [--dll FILE]
                        [--table-rate HZ] [--no-convert] [--seconds S]
    heat3d-msfs convert [CAPTURE ...] [--all] [-o OUT] [--table-rate HZ]
    heat3d-msfs watch   [-o OUT] [--table-rate HZ]      convert every finished flight as it appears
    heat3d-msfs inventory [--json]                       what the inventory lists and what is asked for
    heat3d-msfs status  [--json]                         SimConnect.dll, settings, captures waiting
    heat3d-msfs config  [--own-core R] ...               save the rates (and DLL) for the next recording

Rates R: `frame` or times a second (30, 20, 10, 5, 2, 1).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from . import __version__, capture, config, inventory
from . import simconnect as sc


def _rates(ap: argparse.ArgumentParser) -> None:
    for k, what in (("own-core", "own aircraft: position, attitude, speeds"),
                    ("own-full", "own aircraft: every other SimVar"), ("ai-core", "AI objects: position, attitude, speeds"),
                    ("ai-full", "AI objects: every other SimVar")):
        ap.add_argument(f"--{k}", type=config.valid_rate, help=f"{what} (frame | times a second)")
    ap.add_argument("--dll", help="SimConnect.dll (file or SDK folder)")


def _cfg(a) -> dict:
    cfg = config.load()
    for k in ("own_core", "own_full", "ai_core", "ai_full"):
        if getattr(a, k, None):
            cfg[k] = getattr(a, k)
    if getattr(a, "dll", None):
        cfg["dll"] = a.dll
    return cfg


def converter_command(folder: Path, out: Path, table_rate: float) -> list[str]:
    tail = ["convert", str(folder), "-o", str(out), "--table-rate", f"{table_rate:g}"]
    if getattr(sys, "frozen", False):
        return [sys.executable, "heat3d-msfs", *tail]
    return [sys.executable, "-m", "heat3d_ext_msfs", *tail]


def spawn_convert(folder: Path, out: Path, table_rate: float) -> None:
    """The converter in a process of its own (no window, below normal priority), so the recorder keeps reading."""
    flags = 0
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
    subprocess.Popen(converter_command(folder, out, table_rate), creationflags=flags,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)


def pending(root: Path | None = None) -> list[Path]:
    root = root or config.captures_dir()
    if not root.is_dir():
        return []
    return [p for p in sorted(root.iterdir()) if p.is_dir() and not (p / "converted").exists() and capture.finished(p)]


def convert_pending(out: Path, table_rate: float, log=print) -> list[Path]:
    from .convert import convert

    done = []
    for p in pending():
        try:
            r = convert(p, out, table_rate, log)
            if r:
                done.append(r)
        except Exception as e:  # one broken capture never stops the others
            log(f"{p.name}: not converted ({type(e).__name__}: {e})")
    return done


def cmd_record(a) -> int:
    cfg = _cfg(a)
    config.save(cfg)
    dll = sc.find_dll(cfg.get("dll") or None)
    if dll is None:
        print(sc.HOW_TO_GET, file=sys.stderr)
        return 2
    out = Path(a.out)
    convert_pending(out, a.table_rate)
    from .recorder import Recorder

    rec = Recorder(lambda: sc.DllClient(dll), cfg,
                   on_flight_end=None if a.no_convert else (lambda f: spawn_convert(f, out, a.table_rate)),
                   log=lambda s: print(s, flush=True))
    print(f"recording with {dll}; rates own {cfg['own_core']}/{cfg['own_full']}, AI {cfg['ai_core']}/{cfg['ai_full']}; "
          f"flights go to {out}", flush=True)
    end = time.monotonic() + a.seconds if a.seconds else None
    try:
        rec.run(stop=lambda: end is not None and time.monotonic() >= end)
    except KeyboardInterrupt:
        pass
    return 0


def cmd_convert(a) -> int:
    from .convert import convert

    out = Path(a.out)
    if a.all or not a.captures:
        done = convert_pending(out, a.table_rate)
        print(f"{len(done)} flight(s) converted")
        return 0
    code = 0
    for c in a.captures:
        try:
            if convert(Path(c), out, a.table_rate) is None:
                code = code or 1
        except Exception as e:
            print(f"{c}: not converted ({type(e).__name__}: {e})", file=sys.stderr)
            code = 1
    return code


def cmd_watch(a) -> int:
    out = Path(a.out)
    print(f"watching {config.captures_dir()} -> {out}", flush=True)
    try:
        while True:
            convert_pending(out, a.table_rate)
            time.sleep(10)
    except KeyboardInterrupt:
        return 0


def plan(inv: dict, cfg: dict) -> dict:
    """How many values are asked for per object class, and why the rest of the inventory is not."""
    user = inventory.expand(inv, inventory.ranges_for(cfg, False), True, True)
    air = inventory.expand(inv, inventory.ranges_for(cfg, True), True, False)
    other = inventory.expand(inv, inventory.ranges_for(cfg, True), False, False)
    why: dict[str, int] = {}
    for v in inv["simvars"]:
        r = inventory.skipped(v)
        if r:
            key = r.split(" (")[0].split(":")[0]
            why[key] = why.get(key, 0) + 1
    return {"core": len(inventory.CORE), "user": len(user), "ai_aircraft": len(air), "ai_other": len(other),
            "not_asked": why, "key_events": len(inv.get("key_events", [])),
            "system_events": len([e for e in inv.get("system_events", []) if e not in sc.TIMER_EVENTS])}


def cmd_inventory(a) -> int:
    inv = inventory.load()
    doc = {"built": inv.get("built"), "source": inv.get("source"), "counts": inv.get("counts"),
           "asked": plan(inv, config.load())}
    if a.json:
        print(json.dumps(doc, indent=1))
        return 0
    c = doc["counts"]
    print(f"inventory {doc['built']} ({doc['source']})")
    print(f"  {c['simvars']} SimVars ({c['simvars_indexed']} indexed, {c['simvars_settable']} settable), "
          f"{c['environment']} environment variables, {c['index_only']} only in the SimVar index")
    print(f"  {c['key_events']} key events, {c['system_events']} system events, {c['flow_events']} flow events, "
          f"{c['simobject_types']} object types, {c['units']} unit names")
    p = doc["asked"]
    print(f"asked per object: core {p['core']}, own aircraft {p['user']}, AI aircraft {p['ai_aircraft']}, "
          f"other AI objects {p['ai_other']}")
    for k, n in p["not_asked"].items():
        print(f"  not asked: {n} - {k}")
    return 0


def cmd_status(a) -> int:
    cfg = config.load()
    dll = sc.find_dll(cfg.get("dll") or None)
    caps = config.captures_dir()
    live = [p.name for p in caps.iterdir() if p.is_dir() and capture.is_live(p)] if caps.is_dir() else []
    doc = {"version": __version__, "dll": str(dll) if dll else None, "config": cfg, "config_file": str(config.config_file()),
           "captures": str(caps), "recording_now": live, "waiting_to_convert": [p.name for p in pending()],
           "recordings": str(config.recordings_dir())}
    if a.json:
        print(json.dumps(doc, indent=1))
        return 0
    print(f"SimConnect.dll: {dll}" if dll else sc.HOW_TO_GET)
    print(f"rates: own aircraft {cfg['own_core']} / {cfg['own_full']}, AI {cfg['ai_core']} / {cfg['ai_full']} "
          f"(position / everything else); settings in {doc['config_file']}")
    print(f"recording now: {', '.join(live) or 'no'}; flights waiting to be converted: {len(doc['waiting_to_convert'])}")
    print(f"recorded flights go to {doc['recordings']}")
    return 0


def cmd_config(a) -> int:
    cfg = _cfg(a)
    p = config.save(cfg)
    print(f"saved {p}: own aircraft {cfg['own_core']} / {cfg['own_full']}, AI {cfg['ai_core']} / {cfg['ai_full']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="heat3d-msfs", description="MSFS 2024 flight recorder for 3DHeat (read-only)")
    ap.add_argument("--version", action="version", version=f"heat3d-msfs {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    out_default = str(config.recordings_dir())
    r = sub.add_parser("record", help="record flights while the sim runs")
    r.add_argument("-o", "--out", default=out_default)
    r.add_argument("--table-rate", type=float, default=0.0)
    r.add_argument("--no-convert", action="store_true")
    r.add_argument("--seconds", type=float, default=0.0)
    _rates(r)
    c = sub.add_parser("convert", help="captures into .3dheat flights")
    c.add_argument("captures", nargs="*")
    c.add_argument("--all", action="store_true")
    c.add_argument("-o", "--out", default=out_default)
    c.add_argument("--table-rate", type=float, default=0.0)
    w = sub.add_parser("watch", help="convert finished flights as they appear")
    w.add_argument("-o", "--out", default=out_default)
    w.add_argument("--table-rate", type=float, default=0.0)
    i = sub.add_parser("inventory", help="what the inventory lists and what is asked for")
    i.add_argument("--json", action="store_true")
    s = sub.add_parser("status", help="SimConnect.dll, settings, captures")
    s.add_argument("--json", action="store_true")
    g = sub.add_parser("config", help="save rates for the next recording")
    _rates(g)
    a = ap.parse_args(argv)
    return {"record": cmd_record, "convert": cmd_convert, "watch": cmd_watch, "inventory": cmd_inventory,
            "status": cmd_status, "config": cmd_config}[a.cmd](a)
