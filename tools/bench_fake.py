"""
Recorder and converter cost on a synthetic flight (fake sim, no game): the recorder's handling time per message and
the converter's speed. Prints one JSON line; exits 1 when the recorder's p99 per message is above `--max-p99-us`.

    python -I tools/bench_fake.py [--frames 1800] [--ai 30] [--out <folder>]
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from heat3d_ext_msfs.convert import convert  # noqa: E402
from heat3d_ext_msfs.fake import FakeSim  # noqa: E402
from heat3d_ext_msfs.recorder import Recorder  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--frames", type=int, default=1800)
    ap.add_argument("--ai", type=int, default=30)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--max-p99-us", type=float, default=2000.0)
    a = ap.parse_args(argv)
    tmp = Path(a.out or tempfile.mkdtemp())
    clock = [1_766_400_000.0]
    sim = FakeSim()
    done: list[Path] = []
    rec = Recorder(lambda: sim, {"own_full": "frame", "ai_core": "frame", "ai_full": "frame", "rescan_s": 1e9},
                   captures=tmp / "caps", on_flight_end=done.append, clock=lambda: clock[0], log=lambda s: None)
    rec.connect()
    for i in range(a.ai):
        sim.add_object(100 + i, "AIRCRAFT", {"TITLE": f"AI {i}"})
    handle: list[float] = []
    t_rec = time.perf_counter()
    for f in range(a.frames):
        ph = f / 30.0
        sim.set(1, {"PLANE LATITUDE": 47 + ph * 1e-4, "PLANE LONGITUDE": 8 + ph * 1e-4, "PLANE ALTITUDE": 500 + ph,
                    "PLANE BANK DEGREES": math.sin(ph), "PLANE PITCH DEGREES": math.cos(ph), "AIRSPEED INDICATED": 60 + ph,
                    "GENERAL ENG RPM:1": 2000 + f % 7, "ELEVATOR POSITION": math.sin(ph * 3), "ZULU TIME": ph})
        for i in range(a.ai):
            sim.set(100 + i, {"PLANE LATITUDE": 47.1 + i * 1e-3 + ph * 1e-5, "PLANE LONGITUDE": 8.1 + ph * 1e-5,
                              "PLANE ALTITUDE": 1000 + i, "GENERAL ENG RPM:1": 1500 + f % 3})
        sim.frame_event(30.0)
        sim.frame()
        for raw in sim.messages():
            t0 = time.perf_counter()
            rec.handle(raw)
            handle.append((time.perf_counter() - t0) * 1e6)
        rec.tick()
        clock[0] += 1 / 30
    sim.flow_event("FLIGHT_END")
    rec.poll()
    t_rec = time.perf_counter() - t_rec
    t_conv = time.perf_counter()
    path = convert(done[0], tmp / "out", log=lambda s: None)
    t_conv = time.perf_counter() - t_conv
    h = sorted(handle)
    res = {"frames": a.frames, "ai": a.ai, "messages": len(h), "handle_us_p50": round(h[len(h) // 2], 1),
           "handle_us_p99": round(h[int(len(h) * 0.99)], 1), "handle_us_max": round(h[-1], 1),
           "capture_mb": round(sum(p.stat().st_size for p in done[0].glob("cap-*.bin")) / 1e6, 2),
           "file_mb": round(path.stat().st_size / 1e6, 2), "convert_s": round(t_conv, 2),
           "flight_s": round(a.frames / 30, 1)}
    print(json.dumps(res))
    return 0 if res["handle_us_p99"] <= a.max_p99_us else 1


if __name__ == "__main__":
    sys.exit(main())
