"""
A sim recording as a 3DHeat match: the Tacview table the viewer already reads (`tools/acmi-to-parquet.mjs` in the
viewer, docs/data-formats.md), with every value the recorder caught as a column of its own, packed into one
`.3dheat` (container.py) under the shared name (match_name.py).

The same file is vendored into every sim recorder (DCS, IL-2, MSFS, X-Plane), so no converter depends on another.

    schema = Schema(); schema.see(row) ...              # first pass: which columns, number or text
    w = SimTable(path, schema, hints(...), footer)     # path: <folder>/<stem>.parquet
    w.add({"Time": ..., "X": ..., "Object": ..., ...}) # one row: a position, or an event at a place
    w.close()
    write_events(folder, stem, rows)                   # rows at no place: chat, triggers, flags, players ...
    write_side(folder, stem, role, rows)               # other side tables (units, objectives, ...)
    write_raw(folder, stem, lines)                     # every captured line, whole
    write_match(folder, stem, doc)                     # the match document
    path = finish(folder, stem, info, name, out)       # pack and name: <out>/<Map>/<name>.3dheat (stem = str(name))

The table (docs/data-formats.md, the Tacview table): `Time` in unix seconds, `X`/`Y` east and north metres on the
plane touching the earth at the geo origin (`tangent_plane`, the viewer's own formula), `Altitude` metres above sea
level, `Heading`/`Pitch`/`Roll` degrees, `Object` one unit's life, `Event` empty on a position row, else the event's
word (`launch`, `hit`, `damage`, `kill`, `death`, `crash`, `eject`, `takeoff`, `landing`, `spawn`, `despawn`, ...),
`Inferred` empty (every event here is recorded, none worked out). Values Tacview also has take its ACMI property's
name (IAS, TAS, Mach, AOA, AGL, Throttle, FuelWeight, LandingGear, Flaps, Health, RadarMode, ...), so the viewer's
flight readout shows them; every other value keeps a name of its own.

Rows are written in chunks (`chunk_rows`), each chunk ordered object by object and in time within it, so a
recording of any length is written without holding it in memory. Columns are zstd-compressed with dictionaries:
long runs of an unchanged or empty value cost almost nothing.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Iterable

#: The Tacview table's own columns, in its order (`order` in the viewer's tools/acmi-to-parquet.mjs).
ACMI_ORDER = ["Time", "X", "Y", "Altitude", "Object", "Coalition", "Heading", "Pitch", "Roll", "Type", "Name", "Pilot",
              "Group", "Country", "Color", "Event", "Latitude", "Longitude", "Recording", "EventObjects", "RecordingInfo",
              "Actor", "Launcher", "Shooter", "Target", "Weapon", "OtherVehicle", "OtherType", "Airfield", "Detail",
              "Inferred"]
ACMI_NUM = {"Time", "X", "Y", "Altitude", "Heading", "Pitch", "Roll", "Latitude", "Longitude"}
#: Written as 32-bit floats: metres and degrees worked out here, well under a centimetre or a tenth of a degree.
FLOAT32 = {"X", "Y", "Altitude", "Heading", "Pitch", "Roll"}
#: Shown first in the viewer's filters (the rest follow in the table's order).
EXTRA_FIRST = ["Type", "Name", "Pilot", "Group", "Country", "Event", "Altitude", "Roll", "Latitude", "Longitude",
               "EventObjects", "RecordingInfo", "Actor", "Launcher", "Shooter", "Target", "Weapon", "OtherVehicle",
               "OtherType", "Airfield", "Detail", "Inferred"]

EARTH = 6378137.0
_F = 1 / 298.257223563
E2 = _F * (2 - _F)


def tangent_plane(lat0: float, lon0: float):
    """East and north metres on the plane touching the WGS84 ellipsoid at (lat0, lon0): the viewer's `tangentPlane`."""
    rad = math.pi / 180

    def ecef(lat, lon, h):
        sl, cl = math.sin(lat * rad), math.cos(lat * rad)
        n = EARTH / math.sqrt(1 - E2 * sl * sl)
        return ((n + h) * cl * math.cos(lon * rad), (n + h) * cl * math.sin(lon * rad), (n * (1 - E2) + h) * sl)

    o = ecef(lat0, lon0, 0.0)
    sp, cp = math.sin(lat0 * rad), math.cos(lat0 * rad)
    sl, cl = math.sin(lon0 * rad), math.cos(lon0 * rad)

    def project(lat: float, lon: float) -> tuple[float, float]:
        p = ecef(lat, lon, 0.0)
        dx, dy, dz = p[0] - o[0], p[1] - o[1], p[2] - o[2]
        return -sl * dx + cl * dy, -sp * cl * dx - sp * sl * dy + cp * dz

    return project


def hints(geo: dict, extra: Iterable[str], time_unit: str = "unix_seconds") -> dict:
    """The `heat3d` footer: how the viewer reads the table (as the Tacview tool writes it), with the geo origin."""
    return {
        "axes": {"up": "z", "flipY": True},
        "columns": {
            "x": "X", "y": "Y", "z": "Altitude", "time": "Time", "timeUnit": time_unit, "personId": "Object",
            "teamId": "Coalition", "sessionId": "Recording", "lookMode": "yawPitch", "yaw": "Heading", "pitch": "Pitch",
            "angleUnit": "degrees", "extra": list(dict.fromkeys([*EXTRA_FIRST, *extra])),
        },
        "geo": {"lat0": geo["lat0"], "lon0": geo["lon0"], "projection": "tangent-plane", "east": "X", "north": "Y",
                "up": "Altitude"},
    }


class Schema:
    """Columns found while reading a recording: each a number or text (text once any value is text)."""

    def __init__(self, fixed: bool = True) -> None:
        self.kind: dict[str, str] = {c: ("num" if c in ACMI_NUM else "text") for c in ACMI_ORDER} if fixed else {}

    def see(self, row: dict) -> None:
        for k, v in row.items():
            if v is None or v == "":
                continue
            num = isinstance(v, (int, float))
            old = self.kind.get(k)
            if old is None:
                self.kind[k] = "num" if num else "text"
            elif old == "num" and not num and k not in ACMI_NUM:
                self.kind[k] = "text"

    def columns(self) -> list[str]:
        head = [c for c in ACMI_ORDER if c in self.kind]
        return [*head, *sorted(c for c in self.kind if c not in ACMI_ORDER)]


def _num(v) -> float:
    if v is None or v == "":
        return math.nan
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        return math.nan


def _text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


class SimTable:
    """The table, written in chunks. `schema`: a Schema that has seen every row that will be added."""

    def __init__(self, path: Path, schema: Schema, hint: dict, footer: dict, chunk_rows: int = 400_000):
        import pyarrow as pa
        import pyarrow.parquet as pq

        self.pa = pa
        self.path = Path(path)
        self.cols = schema.columns()
        self.kind = dict(schema.kind)
        self.types = {c: (pa.string() if self.kind[c] == "text" else pa.float32() if c in FLOAT32 else pa.float64())
                      for c in self.cols}
        meta = {b"heat3d": json.dumps(hint).encode(), b"acmi": json.dumps(footer, default=str).encode()}
        self.schema = pa.schema([pa.field(c, self.types[c], nullable=False) for c in self.cols], metadata=meta)
        self.writer = pq.ParquetWriter(str(self.path), self.schema, compression="zstd", compression_level=9)
        self.chunk_rows = chunk_rows
        self.buf: list[dict] = []
        self.rows = 0

    def add(self, row: dict) -> None:
        self.buf.append(row)
        if len(self.buf) >= self.chunk_rows:
            self._flush()

    def _flush(self) -> None:
        if not self.buf:
            return
        pa = self.pa
        self.buf.sort(key=lambda r: (str(r.get("Object", "")), _num(r.get("Time"))))
        arrays = []
        for c in self.cols:
            if self.kind[c] == "text":
                arrays.append(pa.array([_text(r.get(c)) for r in self.buf], pa.string()))
            else:
                arrays.append(pa.array([_num(r.get(c)) for r in self.buf], self.types[c]))
        self.writer.write_table(pa.Table.from_arrays(arrays, schema=self.schema))
        self.rows += len(self.buf)
        self.buf = []

    def close(self) -> int:
        self._flush()
        self.writer.close()
        return self.rows


def _table_of(rows: list[dict]):
    import pyarrow as pa

    s = Schema(fixed=False)
    for r in rows:
        s.see(r)
    cols = list(dict.fromkeys(k for r in rows for k in r))
    arrays = [pa.array([_num(r.get(c)) for r in rows], pa.float64()) if s.kind.get(c) == "num"
              else pa.array([_text(r.get(c)) for r in rows], pa.string()) for c in cols]
    return pa.Table.from_arrays(arrays, names=cols)


def write_side(folder: Path, stem: str, role: str, rows: list[dict]) -> Path | None:
    """A side table: `<stem>.<role>.parquet` (role `events`, `units`, `objectives`, `flight`, ... as container.py knows)."""
    if not rows:
        return None
    import pyarrow.parquet as pq

    p = Path(folder) / f"{stem}.{role}.parquet"
    pq.write_table(_table_of(rows), str(p), compression="zstd", compression_level=9)
    return p


def write_events(folder: Path, stem: str, rows: list[dict]) -> Path | None:
    """Rows at no place (chat, triggers, flags, players joining, the mission's own messages): `<stem>.events.parquet`."""
    return write_side(folder, stem, "events", rows)


def write_raw(folder: Path, stem: str, lines: Iterable[tuple[str, str]]) -> Path:
    """Every line the recorder wrote, whole, as (file, line): `<stem>.raw.parquet`. Nothing a converter skipped is lost."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    p = Path(folder) / f"{stem}.raw.parquet"
    schema = pa.schema([("file", pa.string()), ("n", pa.int64()), ("line", pa.string())])
    with pq.ParquetWriter(str(p), schema, compression="zstd", compression_level=12) as w:
        files, ns, texts = [], [], []
        n = 0
        for f, line in lines:
            files.append(f)
            ns.append(n)
            texts.append(line)
            n += 1
            if len(texts) >= 200_000:
                w.write_table(pa.table({"file": files, "n": ns, "line": texts}, schema=schema))
                files, ns, texts = [], [], []
        if texts or n == 0:
            w.write_table(pa.table({"file": files, "n": ns, "line": texts}, schema=schema))
    return p


def write_match(folder: Path, stem: str, doc: dict) -> Path:
    p = Path(folder) / f"{stem}.match.json"
    p.write_text(json.dumps(doc, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    return p


def finish(folder: Path, stem: str, info: dict, name, out: Path, by_map: bool = True) -> Path:
    """
    Pack `<folder>/<stem>.*` into `<stem>.3dheat` (read back whole first), then move it to `<out>/<Map>/<name>.3dheat`.
    `name`: a match_name.Name. Write the loose files with `stem = str(name)`, so the members inside carry the
    match's name too. `info`: game, source, converter {name, version}, match, map, mode, started, extensions.
    Returns the container's path.
    """
    from . import container, heat3d_check
    from .match_name import rename_files

    table = Path(folder) / f"{stem}.parquet"
    heat3d_check.stamp_file(table, str(info.get("game") or ""))  # is the recording complete? the verdict goes in the file
    packed = container.pack(table, info, delete_loose=True)
    done = rename_files([packed], out, name, by_map=by_map)[0]
    heat3d_check.report(done)
    return done
