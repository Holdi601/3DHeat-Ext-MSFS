"""
The standalone app's description of this tool (app/spec.py): the MSFS 2024 flight recorder. No maps here: the app
shows the checks (SimConnect.dll found?) and the recorder's tasks - Record (runs in the tray), Convert, Status,
Inventory. `python -m heat3d_ext_msfs.standalone_spec` runs the app from a checkout.
"""

from __future__ import annotations

import sys
from pathlib import Path

from . import __version__, config
from . import simconnect as sc
from .app.spec import Check, GameSpec, Input, Spec, Task

TOOL = "heat3d-msfs"


def _find(given: str | None) -> Path | None:
    """The sim's install: a folder the user chose, Steam (`MSFS2024`), or the Microsoft Store / Xbox app folder."""
    if given and Path(given).is_dir():
        return Path(given)
    try:
        from .app.paths import steam_game_dirs

        for d in steam_game_dirs("MSFS2024"):
            return d
    except Exception:
        pass
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        p = Path(f"{letter}:\\XboxGames\\Microsoft Flight Simulator 2024\\Content")
        try:
            if p.is_dir():
                return p
        except OSError:
            continue
    return None


def _checks(found: dict, levels: Path) -> list[Check]:
    cfg = config.load()
    dll = sc.find_dll(cfg.get("dll") or None)
    out = [Check("simconnect", "SimConnect.dll (from the MSFS 2024 SDK)", dll is not None,
                 str(dll) if dll else sc.HOW_TO_GET)]
    if sys.platform != "win32":
        out.append(Check("windows", "Windows", False, "The recorder needs Windows (SimConnect)."))
    return out


def _recordings(_levels: Path) -> str:
    return str(config.recordings_dir())


def _cfg(key: str):
    def get(_levels: Path) -> str:
        return str(config.load().get(key) or config.DEFAULTS[key])

    return get


_OUT = Input("out", "Where the recorded flights go", "folder", default=_recordings)
_HINT = "Higher is more exact. The recorder writes what it costs the sim into every file."

TASKS = [
    Task("rec-record", "Record MSFS 2024 flights",
         [_OUT,
          Input("own_core", "Your aircraft: position and attitude", "choice", default=_cfg("own_core"),
                choices=config.RATE_CHOICES, hint=_HINT),
          Input("own_full", "Your aircraft: everything else (engines, systems, failures ...)", "choice",
                default=_cfg("own_full"), choices=config.RATE_CHOICES,
                hint="Only values that changed are sent, so this is cheaper than it sounds."),
          Input("ai_core", "Other aircraft, boats, vehicles: position", "choice", default=_cfg("ai_core"),
                choices=config.RATE_CHOICES),
          Input("ai_full", "Other aircraft, boats, vehicles: everything else", "choice", default=_cfg("ai_full"),
                choices=config.RATE_CHOICES),
          Input("dll", "SimConnect.dll (only if it is not found by itself)", "file", default=_cfg("dll"),
                hint="It comes with the free MSFS 2024 SDK (Developer Mode, Help menu).")],
         lambda v, levels: [TOOL, "record", "-o", v["out"], "--own-core", v.get("own_core") or "frame",
                            "--own-full", v.get("own_full") or "10", "--ai-core", v.get("ai_core") or "10",
                            "--ai-full", v.get("ai_full") or "1"] + (["--dll", v["dll"]] if v.get("dll") else []),
         help="waits for the sim, records every flight, and makes one file per flight when it ends; "
              "it only reads, it changes nothing in the sim",
         kind="live", action="Start recording"),
    Task("rec-convert", "Convert flights that were not converted yet",
         [_OUT],
         lambda v, levels: [TOOL, "convert", "--all", "-o", v["out"]],
         help="for example after the recorder was stopped in the middle of a flight", action="Convert"),
    Task("rec-status", "Is everything ready for recording?", [],
         lambda v, levels: [TOOL, "status"], kind="quick", action="Check"),
    Task("rec-inventory", "What does the recorder record?", [],
         lambda v, levels: [TOOL, "inventory"], kind="quick", action="Show"),
]

SPEC = Spec(
    id="heat3d-msfs",
    name="3DHeat MSFS 2024",
    repo="Holdi601/3DHeat-Ext-MSFS",
    version=__version__,
    tools={TOOL: "heat3d_ext_msfs.cli:main"},
    default_tool=TOOL,
    description="A flight recorder for Microsoft Flight Simulator 2024: your aircraft and every other aircraft, "
                "boat and vehicle the sim lists, every value it exposes, for the 3DHeat viewer",
    module="heat3d_ext_msfs.standalone_spec",
    games=[GameSpec(key="msfs2024", label="Microsoft Flight Simulator 2024", find=_find, subdir="msfs",
                    platforms=("windows-x64",))],
    checks=_checks,
    tasks=TASKS,
    min_free_gb=2.0,
    tray=True,
    notice="Not affiliated with or endorsed by Microsoft or Asobo Studio.",
)

if __name__ == "__main__":
    from .app.entry import main

    raise SystemExit(main(SPEC))
