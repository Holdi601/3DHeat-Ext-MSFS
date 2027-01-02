"""The made-up example the packed program runs on a clean machine (tools/check_package.py): a recorded flight becomes a match.

Recording itself needs the sim and its SimConnect.dll; here the recorder listens to the tests' stand-in for the sim."""

from __future__ import annotations

from pathlib import Path

from heat3d_ext_msfs.fake import FakeSim
from heat3d_ext_msfs.recorder import Recorder
from test_recorder import Clock, fly, user_at


def make(folder: Path) -> dict:
    clock, sim, ended = Clock(), FakeSim(airports=[("EDDS", 48.69, 9.22)]), []
    sim.add_object(7, "AIRCRAFT", user_at(48.70, 9.25, 400, True), announce=False)
    rec = Recorder(lambda: sim, {"own_full": "frame", "ai_full": "frame", "ai_core": "frame", "rescan_s": 1.0},
                   captures=folder / "captures", on_flight_end=ended.append, clock=clock, log=lambda s: None)
    assert rec.connect()
    sim.set(1, user_at(48.69, 9.22, 380, True, **{"TITLE": "Trainer", "CATEGORY": "Airplane"}))

    def step(i: int) -> None:
        if i > 10:
            sim.set(1, user_at(48.69 + i * 1e-4, 9.22, 380 + i, False))
        if i == 20:
            sim.key("GEAR_TOGGLE", 0)
        if i == 55:
            sim.flow_event("FLIGHT_END")

    fly(sim, rec, clock, 60, step)
    return {"run": [["heat3d-msfs", "inventory"], ["heat3d-msfs", "convert", f"captures/{ended[0].name}", "-o", "out"]],
            "expect": ["out/msfs/EDDS/*.3dheat"]}
