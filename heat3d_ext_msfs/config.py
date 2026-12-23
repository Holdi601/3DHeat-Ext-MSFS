"""
The recorder's settings: `%LOCALAPPDATA%\\3DHeat\\recorders\\msfs\\config.json` (written by the app's choices, editable
by hand), command-line flags over it.

Rates: `frame` (every simulation frame), a number of times a second (`30` ... `1`), always per object. Own aircraft
and AI objects have their own rates, each in two blocks: `core` (position, attitude, speeds: the table's rows) and
`full` (every other SimVar of the inventory, sent only when it changed).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from . import simconnect as sc

DEFAULTS = {
    # Assumed defaults until measured on a real sim (docs/recorder.md, "Rates"): own core every frame, own full
    # inventory (about 6,600 values) 10 a second, AI core 10 a second, AI full inventory once a second.
    "own_core": "frame",
    "own_full": "10",
    "ai_core": "10",
    "ai_full": "1",
    "radius_m": sc.MAX_RADIUS_M,
    "rescan_s": 5.0,
    "key_events": True,
    "input_events": True,
    "index_ranges": {},
    "ai_index_cap": 2,
    "chunk_mb": 64,
    "values_per_block": 500,
    "dll": "",
}
RATE_CHOICES = [("frame", "every frame the sim computes (best)"), ("30", "30 a second"), ("20", "20 a second"),
                ("10", "10 a second"), ("5", "5 a second"), ("2", "2 a second"), ("1", "once a second")]


def data_dir() -> Path:
    from .app.paths import data_dir as d

    return d() / "recorders" / "msfs"


def config_file() -> Path:
    return data_dir() / "config.json"


def captures_dir() -> Path:
    return data_dir() / "captures"


def recordings_dir() -> Path:
    """Where converted flights go: the 3DHeat library's own folder for the game (it lists them by itself)."""
    from .app.paths import converted_dir

    return converted_dir("msfs")


def load(path: Path | None = None) -> dict:
    cfg = dict(DEFAULTS)
    try:
        doc = json.loads((path or config_file()).read_text(encoding="utf-8"))
        if isinstance(doc, dict):
            cfg.update({k: v for k, v in doc.items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    return cfg


def save(cfg: dict, path: Path | None = None) -> Path:
    p = path or config_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({k: cfg.get(k, v) for k, v in DEFAULTS.items()}, indent=1), encoding="utf-8")
    tmp.replace(p)
    return p


def valid_rate(r: str) -> str:
    r = str(r).strip().lower()
    if r == "frame":
        return r
    try:
        hz = float(r)
    except ValueError:
        raise ValueError(f"not a rate: {r!r} (frame, or times a second from 1 up)")
    if hz < 1:
        raise ValueError("the lowest rate is once a second")
    return f"{hz:g}"


def period(rate: str, fps: float) -> tuple[int, int, float]:
    """(SIMCONNECT_PERIOD, interval, the rate it gives in Hz at `fps`): `frame` every sim frame, `1` the sim's own
    once-a-second period, others every n-th sim frame for the frame rate measured (re-asked when it moves)."""
    if rate == "frame":
        return sc.PERIOD_SIM_FRAME, 0, fps
    hz = float(rate)
    if hz <= 1:
        return sc.PERIOD_SECOND, 0, 1.0
    n = max(1, round(max(fps, 1.0) / hz))
    return sc.PERIOD_SIM_FRAME, n - 1, max(fps, 1.0) / n


def windows() -> bool:
    return sys.platform == "win32"
