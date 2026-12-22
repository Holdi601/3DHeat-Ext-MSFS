"""
A capture (capture.py) into one `.3dheat` match: `<out>/<Map>/<Map>_<Mode>_<Type>_<date>-<id>.3dheat`.

Members (simtable.py, container.py):
- table: the Tacview table - one row per object each time its core block changed (position, attitude, speeds),
  Tacview's property names where it has one, the state columns (AI traffic state, ATC names, lights, transponder,
  gear, flaps, engines, weather, failures, health) as their latest value on every row; event rows at the object's
  place: spawn, despawn, takeoff, landing, touchdown (the sim's own touchdown values), crash, damage (a failure
  SimVar changed), state (AI traffic state, ATC clearances, gear, parking brake, slew);
- props: every value of every object the sim sent, as it changed (Time, Object, Var, Value / Text): the generic,
  complete record of the full inventory;
- events: rows at no place - system events, flow events, key events, input events, system states, every state and
  failure SimVar change (old -> new), SimConnect exceptions;
- units: one row per object life; packets: every SimConnect message whole; raw: the recorder's journal;
- match.json (`heat3d-sim-recording` v1): flight, origin, rates, measured cost, coverage.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import struct
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__, capture, inventory, match_name, simtable
from . import simconnect as sc
from .recorder import CORE_DEF, SCAN_DEF

GAME = "msfs"
CORE_COLS = {c[0]: c[2] for c in inventory.CORE}
STATE_BY_VAR = {v: col for col, v in inventory.STATE_COLUMNS}
#: State SimVars whose changes are also event rows in the table (at the object's place).
TABLE_STATE_VARS = {"AI TRAFFIC STATE", "AI TRAFFIC ASSIGNED RUNWAY", "AI TRAFFIC ASSIGNED PARKING",
                    "ATC CLEARED TAXI", "ATC CLEARED TAKEOFF", "ATC CLEARED LANDING", "ATC CLEARED IFR",
                    "GEAR HANDLE POSITION", "BRAKE PARKING POSITION", "IS SLEW ACTIVE", "TRANSPONDER STATE:1"}
TOUCHDOWN = ("PLANE TOUCHDOWN NORMAL VELOCITY", "PLANE TOUCHDOWN PITCH DEGREES", "PLANE TOUCHDOWN BANK DEGREES",
             "PLANE TOUCHDOWN HEADING DEGREES TRUE", "PLANE TOUCHDOWN LATITUDE", "PLANE TOUCHDOWN LONGITUDE")
TYPES = {"AIRCRAFT": "Air+FixedWing", "HELICOPTER": "Air+Rotorcraft", "HOT_AIR_BALLOON": "Air+Balloon",
         "BOAT": "Sea+Watercraft", "GROUND": "Ground+Vehicle", "ANIMAL": "Ground+Light+Biologic",
         "USER_AVATAR": "Ground+Light+Human+Infantry"}
CATEGORY_TYPES = {"airplane": "Air+FixedWing", "helicopter": "Air+Rotorcraft", "boat": "Sea+Watercraft",
                  "groundvehicle": "Ground+Vehicle", "animal": "Ground+Light+Biologic"}
EXTRA_NUM = ["AGL", "IAS", "TAS", "Mach", "GroundSpeed", "VerticalSpeed", "AOA", "AOS", "VerticalGForce", "OnGround",
             "HeadingMagnetic", "SimPitch", "SimBank", "VelocityWorldX", "VelocityWorldY", "VelocityWorldZ",
             "VelocityBodyX", "VelocityBodyY", "VelocityBodyZ", "AccelerationBodyX", "AccelerationBodyY",
             "AccelerationBodyZ", "RotationBodyX", "RotationBodyY", "RotationBodyZ", "Health", "Failures",
             "TouchdownVelocity", "TouchdownPitch", "TouchdownBank", "TouchdownHeading"]
EXTRA_TEXT = ["FailureList", "SimObjectType", "Cause"]
TEXT_STATE = {"AITrafficState", "AITrafficFrom", "AITrafficTo", "AITrafficCurrentAirport", "AITrafficRunway",
              "AITrafficParking", "ATCId", "ATCAirline", "ATCFlightNumber", "ATCType", "ATCModel", "ATCRunwayTakeoff",
              "ATCRunwayLanding", "ATCGateDeparture", "ATCGateArrival", "Category", "Livery"}
NEAR_AIRPORT_M = 5_000
LIMITS = ("RequestDataOnSimObjectType lists objects within 200 km of the user (SimConnect's maximum); objects "
          "announced by ObjectAdded are followed wherever they are. Objects the sim does not run as SimObjects "
          "(freeway cars, scenery animation) are not listed by SimConnect.")


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return math.nan


class Life:
    """One object's life in the recording (a SimObject id the sim reuses later gets a new life)."""

    def __init__(self, key: str, sid: int, objtype: str, cls: str, cause: str):
        self.key, self.sid, self.objtype, self.cls, self.cause = key, sid, objtype, cls, cause
        self.core: dict[str, float] = {}
        self.vals: dict[str, Any] = {}
        self.failures: set[str] = set()
        self.health = 1.0
        self.first = self.last = None
        self.rows = 0
        self.despawn = ""
        self.crashed = False
        self.touchdown: dict[str, float] = {}


class Converter:
    def __init__(self, folder: Path, out: Path, table_rate: float = 0.0, log=print):
        self.folder = Path(folder)
        self.out = Path(out)
        self.table_rate = table_rate
        self.log = log
        self.datums: dict[int, dict] = {}
        self.requests: dict[int, dict] = {}
        self.events: dict[int, str] = {}
        self.keys: dict[int, str] = {}
        self.inputs: dict[int, str] = {}
        self.user_ids: set[int] = set()
        self.lives: dict[int, Life] = {}
        self.all_lives: list[Life] = []
        self.objinfo: dict[int, dict] = {}
        self.files: list[dict] = []
        self.session: dict = {}
        self.perf: list[dict] = []
        self.states: dict[str, str] = {}
        self.airports: list[dict] = []
        self.flows: list[str] = []
        self.flt_paths: list[str] = []
        self.open_msg: dict = {}
        self.multiplayer = False
        self.ev: dict[str, list] = {c: [] for c, _k in self.EVENT_COLS}
        self.events_writer = None
        self.events_rows = 0
        self.events_path: Path | None = None
        self.ends: list[str] = []
        self.refused: list[dict] = []
        self._size_cache: dict | None = None
        self._order_cache: dict[int, list[int]] = {}
        self._send_cache = None
        self.sim_vals: dict[str, float] = {}
        self.origin: tuple[float, float] | None = None
        self.project = None
        self.recording = ""
        self.var_units: dict[str, str] = {}
        self.var_state: dict[str, bool] = {}
        self.first_fix: tuple[float, float, bool] | None = None
        self.t0 = self.t1 = None

    # ---------------------------------------------------------------- pass A: what the messages mean, the origin

    def _journal(self, e: dict) -> None:
        j = e.get("j")
        if j == "datum":
            self.datums[e["datum"]] = e
            self._size_cache = None
        elif j == "reject":
            if e["datum"] in self.datums:
                self.datums[e["datum"]]["rejected"] = e["why"]
                self._size_cache = None
        elif j == "request":
            self.requests[e["request"]] = e
        elif j == "events":
            self.events.update({int(k): v for k, v in e["names"].items()})
        elif j == "keys":
            self.keys.update({int(k): v for k, v in e["names"].items()})
        elif j == "input_events":
            for ie in e.get("events", []):
                self.inputs[int(ie["hash"])] = ie["name"]
        elif j == "user":
            self.user_ids.add(int(e["id"]))
        elif j == "object":
            self.objinfo.setdefault(int(e["id"]), e)
        elif j == "session":
            self.session = self.session or e
        elif j == "perf":
            self.perf.append(e)
        elif j == "file":
            if not any(f["path"] == e["path"] for f in self.files):
                self.files.append(e)
        elif j == "end":
            self.ends.append(e.get("why", ""))
        elif j == "refused":
            self.refused.append(e)

    def scan(self) -> None:
        for kind, t, data in capture.records(self.folder):
            if self.t0 is None:
                self.t0 = t
            self.t1 = t
            if kind == "J":
                self._journal(json.loads(data))
                continue
            rid = struct.unpack_from("<I", data, 8)[0] if len(data) >= 12 else -1
            if rid == sc.RECV["SIMOBJECT_DATA"] and self.first_fix is None:
                m = sc.decode(data)
                req = self.requests.get(m["request"])
                if m["define"] == CORE_DEF and req and req["object"] == sc.OBJECT_ID_USER:
                    vals = self._items(data, m)
                    lat, lon = vals.get("PLANE LATITUDE"), vals.get("PLANE LONGITUDE")
                    if lat is not None and lon is not None and _valid(lat, lon):
                        self.first_fix = (lat, lon, bool(vals.get("SIM ON GROUND", 0)))
            elif rid == sc.RECV["SYSTEM_STATE"]:
                m = sc.decode(data)
                i = m["request"] - 50
                if 0 <= i < len(sc.SYSTEM_STATES):
                    self.states[sc.SYSTEM_STATES[i]] = m.get("string") or str(m.get("integer"))
                    if sc.SYSTEM_STATES[i] == "FlightLoaded" and m.get("string"):
                        self.flt_paths.append(m["string"])
            elif rid == sc.RECV["AIRPORT_LIST"]:
                self.airports += sc.decode(data).get("airports", [])
            elif rid == sc.RECV["FLOW_EVENT"]:
                m = sc.decode(data)
                self.flows.append(m.get("flow", ""))
                if m.get("flt_path"):
                    self.flt_paths.append(m["flt_path"])
            elif rid == sc.RECV["OPEN"] and not self.open_msg:
                self.open_msg = sc.decode(data)
            elif rid in (sc.RECV["EVENT_MULTIPLAYER_SERVER_STARTED"], sc.RECV["EVENT_MULTIPLAYER_CLIENT_STARTED"]):
                self.multiplayer = True
        if self.first_fix:
            self.origin = (float(round(self.first_fix[0])), float(round(self.first_fix[1])))

    def _sizes(self) -> dict[int, tuple[str, int]]:
        if self._size_cache is None:
            self._size_cache = {d: (e["datatype"], inventory.SIZES[e["datatype"]]) for d, e in self.datums.items()}
            self._order_cache = {}
        return self._size_cache

    def _items(self, data: bytes, m: dict) -> dict[str, Any]:
        sizes = self._sizes()
        tagged = bool(m["flags"] & sc.FLAG_TAGGED)
        order = None
        if not tagged:
            order = self._order_cache.get(m["define"])
            if order is None:
                order = self._order_cache[m["define"]] = [d for d, e in sorted(self.datums.items())
                                                          if e["define"] == m["define"] and not e.get("rejected")]
        datums = self.datums
        return {datums[d]["var"]: v for d, v in sc.data_items(data, sizes, tagged, order)}

    # ---------------------------------------------------------------- names

    def map_field(self) -> tuple[str, str]:
        """(Map, how it was found): the flight plan's departure, else the airport within 5 km of the first fix, else
        the whole-degree square of the first fix; `unknown-map` without a fix."""
        for f in self.files:
            m = re.search(r"<DepartureID>\s*([A-Za-z0-9]{2,8})\s*</DepartureID>", f.get("text", ""))
            if m:
                return m.group(1).upper(), "flight plan departure"
        if self.first_fix:
            lat, lon, _g = self.first_fix
            best = None
            for a in self.airports:
                d = _dist(lat, lon, a["lat"], a["lon"])
                if d <= NEAR_AIRPORT_M and (best is None or d < best[0]):
                    best = (d, a["ident"])
            if best and best[1]:
                return best[1].upper(), "nearest airport to the first fix"
            return (f"{'N' if lat >= 0 else 'S'}{abs(int(math.floor(lat))):02d}"
                    f"{'E' if lon >= 0 else 'W'}{abs(int(math.floor(lon))):03d}"), "one-degree square of the first fix"
        return match_name.UNKNOWN_MAP, "no position recorded"

    def mode_field(self) -> str:
        paths = " ".join(self.flt_paths + [self.states.get("FlightLoaded", "")]).lower().replace("\\", "/")
        for token, mode in (("career", "Career"), ("landingchallenge", "Landing-Challenge"),
                            ("landing_challenge", "Landing-Challenge"), ("bushtrip", "Bush-Trip"),
                            ("bush_trip", "Bush-Trip"), ("/missions/", "Activity"), ("/activities/", "Activity"),
                            ("freeflight", "Free-Flight"), ("free_flight", "Free-Flight")):
            if token in paths:
                return mode
        for f in self.files:
            m = re.search(r"<FPType>\s*(\w+)\s*</FPType>", f.get("text", ""))
            if m:
                return f"Flight-Plan-{m.group(1).upper()}"
        return match_name.UNKNOWN_MODE

    def type_field(self) -> str:
        return "Multiplayer" if self.multiplayer else match_name.UNKNOWN_TYPE

    # ---------------------------------------------------------------- pass B

    def _life(self, sid: int, t: float) -> Life:
        lf = self.lives.get(sid)
        if lf is None:
            info = self.objinfo.get(sid, {})
            user = sid in self.user_ids
            n = sum(1 for x in self.all_lives if x.sid == sid)
            key = f"{sid:x}" if n == 0 else f"{sid:x}.{n + 1}"
            lf = Life(key, sid, "USER" if user else info.get("objtype", "ALL"), "user" if user else info.get("cls", "air"),
                      "user" if user else info.get("cause", "data"))
            lf.first = t
            self.lives[sid] = lf
            self.all_lives.append(lf)
        lf.last = t
        return lf

    def _type(self, lf: Life) -> str:
        cat = str(lf.vals.get("CATEGORY", "")).lower().replace(" ", "")
        return CATEGORY_TYPES.get(cat) or TYPES.get(lf.objtype) or ("Air+FixedWing" if lf.cls in ("user", "air") else "Misc")

    def _row(self, lf: Life, t: float, event: str = "", detail: str = "", **extra) -> dict | None:
        c = lf.core
        lat, lon = c.get("Latitude"), c.get("Longitude")
        if lat is None or lon is None or not _valid(lat, lon) or self.project is None:
            return None
        x, y = self.project(lat, lon)
        v = lf.vals
        pilot = " ".join(str(v.get(k, "")).strip() for k in ("ATC AIRLINE", "ATC FLIGHT NUMBER")).strip() \
            or str(v.get("ATC ID", "")).strip()
        row = {"Time": t, "X": x, "Y": y, "Altitude": c.get("Altitude"), "Object": lf.key, "Coalition": "",
               "Heading": c.get("Heading"), "Pitch": -c["SimPitch"] if "SimPitch" in c else None,
               "Roll": -c["SimBank"] if "SimBank" in c else None, "Type": self._type(lf),
               "Name": v.get("TITLE", ""), "Pilot": pilot, "Group": v.get("ATC AIRLINE", ""), "Country": "",
               "Color": "", "Event": event, "Latitude": lat, "Longitude": lon, "Recording": self.recording,
               "Detail": detail, "Inferred": "", "Health": lf.health, "Failures": len(lf.failures),
               "FailureList": "; ".join(sorted(lf.failures)), "SimObjectType": lf.objtype}
        for k in EXTRA_NUM:
            if k in c:
                row[k] = c[k]
        for var, col in STATE_BY_VAR.items():
            if var in v:
                val = v[var]
                if col in TEXT_STATE:
                    row[col] = "" if val is None else str(val)
                else:
                    unit = self.var_units.get(var, "")
                    row[col] = _num(val) / 100.0 if unit == "percent" else _num(val)
        for k, val in lf.touchdown.items():
            row[k] = val
        row.update(extra)
        lf.rows += 1
        return row

    def _flush_row(self, lf: Life) -> None:
        p = self.pending.pop(lf.key, None)
        if p is not None:
            _lf, t, event, detail, extra = p
            self._emit(self._row(lf, t, event, detail, **extra))

    def _flush_rows(self) -> None:
        for lf, *_rest in list(self.pending.values()):
            self._flush_row(lf)

    def _emit(self, row: dict | None) -> None:
        if row is not None:
            self.table.add(row)
            self.rows += 1

    def _event(self, t: float, event: str, name: str = "", obj: str = "", value: Any = None, detail: str = "",
               old: Any = None, new: Any = None) -> None:
        e = self.ev
        e["Time"].append(t)
        e["Object"].append(obj)
        e["Event"].append(event)
        e["Name"].append(name)
        num = isinstance(value, (int, float)) and not isinstance(value, bool)
        e["Value"].append(float(value) if num else (1.0 if value is True else 0.0 if value is False else math.nan))
        e["Text"].append("" if value is None or num or isinstance(value, bool) else str(value))
        e["Old"].append("" if old is None else str(old))
        e["New"].append("" if new is None else str(new))
        e["Detail"].append(detail or "")
        if len(e["Time"]) >= 200_000:
            self._flush_events()

    EVENT_COLS = (("Time", "f"), ("Object", "s"), ("Event", "s"), ("Name", "s"), ("Value", "f"), ("Text", "s"),
                  ("Old", "s"), ("New", "s"), ("Detail", "s"))

    def _flush_events(self) -> None:
        """Rows at no place, streamed in chunks (key and axis events of a long flight are many)."""
        import pyarrow as pa
        import pyarrow.parquet as pq

        if not self.ev["Time"]:
            return
        schema = pa.schema([(c, pa.float64() if k == "f" else pa.string()) for c, k in self.EVENT_COLS])
        if self.events_writer is None:
            self.events_writer = pq.ParquetWriter(str(self.events_path), schema, compression="zstd", compression_level=9)
        self.events_writer.write_table(pa.table({c: self.ev[c] for c, _k in self.EVENT_COLS}, schema=schema))
        self.events_rows += len(self.ev["Time"])
        self.ev = {c: [] for c, _k in self.EVENT_COLS}

    def _changes(self, lf: Life, t: float, vals: dict[str, Any]) -> None:
        """Full-inventory values of one message: props rows, state columns, failure / state events."""
        for var, val in vals.items():
            old = lf.vals.get(var)
            lf.vals[var] = val
            if isinstance(val, tuple):
                self._prop(t, lf.key, var, None, json.dumps(val))
            elif isinstance(val, str):
                self._prop(t, lf.key, var, None, val)
            else:
                self._prop(t, lf.key, var, val, None)
            if old == val:
                continue
            base = var.split(":")[0]
            if inventory.is_failure(base) and not isinstance(val, (str, tuple)):
                was = var in lf.failures
                on = bool(val) and not math.isnan(val)
                if base in ("CRASH FLAG", "CRASH SEQUENCE") and on:
                    self._crash(lf, t, f"{var} = {val:g}")
                elif on != was:
                    (lf.failures.add if on else lf.failures.discard)(var)
                    self._emit(self._row(lf, t, "damage", f"{var}: {_fmt(old)} -> {_fmt(val)}"))
                self._event(t, "failure", var, lf.key, val, "", _fmt(old), _fmt(val))
            elif self.var_state.get(var):
                self._event(t, "state", var, lf.key, val if not isinstance(val, str) else "", "", _fmt(old), _fmt(val))
                if var in TABLE_STATE_VARS and old is not None:
                    self._emit(self._row(lf, t, "state", f"{var}: {_fmt(old)} -> {_fmt(val)}"))
            if base in TOUCHDOWN and old is not None:
                self._touchdown(lf, t)

    def _touchdown(self, lf: Life, t: float) -> None:
        v = lf.vals
        if t - getattr(lf, "td_at", -1e9) < 1.0:  # the six touchdown values change together: one event
            return
        lf.td_at = t
        vel = _num(v.get("PLANE TOUCHDOWN NORMAL VELOCITY"))
        lf.touchdown = {"TouchdownVelocity": vel, "TouchdownPitch": _num(v.get("PLANE TOUCHDOWN PITCH DEGREES")),
                        "TouchdownBank": _num(v.get("PLANE TOUCHDOWN BANK DEGREES")),
                        "TouchdownHeading": _num(v.get("PLANE TOUCHDOWN HEADING DEGREES TRUE"))}
        unit = self.var_units.get("PLANE TOUCHDOWN NORMAL VELOCITY", "")
        self._emit(self._row(lf, t, "touchdown", f"normal velocity {vel:.2f} {unit}".strip()))

    def _crash(self, lf: Life, t: float, why: str) -> None:
        if lf.crashed and t - getattr(lf, "crash_at", -1e9) < 5:
            return
        lf.crashed, lf.crash_at, lf.health = True, t, 0.0
        self._emit(self._row(lf, t, "crash", why))

    def _prop(self, t, obj, var, value, text) -> None:
        p = self.props
        p["Time"].append(t)
        p["Object"].append(obj)
        p["Var"].append(var)
        p["Value"].append(math.nan if value is None else float(value))
        p["Text"].append("" if text is None else text)
        if len(p["Time"]) >= 500_000:
            self._flush_props()

    def _flush_props(self) -> None:
        import pyarrow as pa

        if not self.props["Time"]:
            return
        tbl = pa.table({"Time": pa.array(self.props["Time"], pa.float64()),
                        "Object": pa.array(self.props["Object"], pa.string()),
                        "Var": pa.array(self.props["Var"], pa.string()),
                        "Value": pa.array(self.props["Value"], pa.float64()),
                        "Text": pa.array(self.props["Text"], pa.string())})
        self.props_writer.write_table(tbl)
        self.props_rows += tbl.num_rows
        self.props = {k: [] for k in self.props}

    def _packet(self, t: float, data: bytes) -> None:
        rid = struct.unpack_from("<I", data, 8)[0] if len(data) >= 12 else -1
        self.packets["Time"].append(t)
        self.packets["Kind"].append(sc.RECV_NAMES[rid] if 0 <= rid < len(sc.RECV_NAMES) else f"RECV_{rid}")
        self.packets["Bytes"].append(data)
        if len(self.packets["Time"]) >= 200_000:
            self._flush_packets()

    def _flush_packets(self) -> None:
        import pyarrow as pa

        if not self.packets["Time"]:
            return
        tbl = pa.table({"Time": pa.array(self.packets["Time"], pa.float64()),
                        "Kind": pa.array(self.packets["Kind"], pa.string()),
                        "Bytes": pa.array(self.packets["Bytes"], pa.binary())})
        self.packets_writer.write_table(tbl)
        self.packets_rows += tbl.num_rows
        self.packets = {k: [] for k in self.packets}

    def _message(self, t: float, data: bytes) -> None:
        m = sc.decode(data)
        k = m["kind"]
        if k == "simobject_data":
            req = self.requests.get(m["request"])
            if m["define"] == SCAN_DEF:
                return
            sid = m["object"]
            if req and req["object"] == sc.OBJECT_ID_USER:
                self.user_ids.add(sid)
            lf = self._life(sid, t)
            vals = self._items(data, m)
            if m["define"] == CORE_DEF:
                c = lf.core
                was_ground = c.get("OnGround")
                for var, val in vals.items():
                    col = CORE_COLS.get(var)
                    if col:
                        c[col] = val
                    self._prop(t, lf.key, var, val, None)
                self._flush_row(lf)
                first = lf.rows == 0
                ground = c.get("OnGround")
                # The row waits for the frame's other messages (names, states): written at the next Frame event,
                # the object's next core message, its removal or the end.
                if first:
                    self.pending[lf.key] = (lf, t, "spawn", lf.cause, {"Cause": lf.cause})
                elif was_ground is not None and ground is not None and bool(was_ground) != bool(ground) \
                        and lf.cls in ("user", "air"):
                    self.pending[lf.key] = (lf, t, "landing" if ground else "takeoff", "", {})
                elif self.table_rate <= 0 or t - getattr(lf, "row_at", -1e9) >= 1.0 / self.table_rate:
                    lf.row_at = t
                    self.pending[lf.key] = (lf, t, "", "", {})
            else:
                self._changes(lf, t, vals)
        elif k == "simobject_data_bytype":
            return
        elif k in ("event", "event_filename", "event_object_addremove", "event_ex1", "event_multiplayer_server_started",
                   "event_multiplayer_client_started", "event_multiplayer_session_ended", "event_race_end",
                   "event_race_lap", "event_weather_mode"):
            self._sim_event(t, m)
        elif k == "event_frame":
            self._flush_rows()
            for name, val in (("FRAME RATE", m.get("fps")), ("SIM SPEED", m.get("sim_speed"))):
                if val is not None and self.sim_vals.get(name) != val:
                    self.sim_vals[name] = val
                    self._prop(t, "sim", name, val, None)
        elif k == "flow_event":
            self._event(t, "flow", m.get("flow", ""), "", None, m.get("flt_path", ""))
            if m.get("flow") == "PLANE_CRASH":
                self._user_crash(t, "flow event PLANE_CRASH")
        elif k == "system_state":
            i = m["request"] - 50
            name = sc.SYSTEM_STATES[i] if 0 <= i < len(sc.SYSTEM_STATES) else str(m["request"])
            self._event(t, "system-state", name, "", m.get("integer"), m.get("string", ""))
        elif k == "subscribe_input_event":
            name = self.inputs.get(m.get("hash", 0), f"hash {m.get('hash')}")
            v = m.get("value")
            self._event(t, "input", name, self._user_key(), v if isinstance(v, float) else None,
                        v if isinstance(v, str) else "")
        elif k == "exception":
            if self._send_cache is None or self._send_cache[0] != len(self.datums):
                self._send_cache = (len(self.datums), {e.get("send"): e for e in self.datums.values()})
            d = self._send_cache[1].get(m["send_id"])
            self._event(t, "exception", m.get("name", ""), "", m["index"],
                        f"{d['var']} ({d['unit']})" if d else f"send {m['send_id']}")
        elif k in ("open", "quit"):
            self._event(t, "sim", k, "", None, m.get("application", ""))

    def _user_key(self) -> str:
        for sid in self.user_ids:
            if sid in self.lives:
                return self.lives[sid].key
        return ""

    def _user_crash(self, t: float, why: str) -> None:
        for sid in self.user_ids:
            if sid in self.lives:
                self._crash(self.lives[sid], t, why)

    def _sim_event(self, t: float, m: dict) -> None:
        eid = m["event"]
        if eid in self.keys:
            data = m.get("data")
            self._event(t, "key", self.keys[eid], self._user_key(),
                        data[0] if isinstance(data, list) else data,
                        json.dumps(data) if isinstance(data, list) else "")
            return
        name = self.events.get(eid, f"event {eid}")
        if name == "ObjectRemoved":
            lf = self.lives.pop(m["data"], None)
            if lf is not None:
                self._flush_row(lf)
                lf.despawn = "removed"
                self._emit(self._row(lf, t, "despawn", "removed by the sim"))
        elif name == "Crashed":
            self._user_crash(t, "Crashed event")
        elif name == "CrashReset":
            for sid in self.user_ids:
                if sid in self.lives:
                    self.lives[sid].health = 1.0
        self._event(t, "system", name, "", m.get("data") if not isinstance(m.get("data"), list) else m["data"][0],
                    m.get("filename", "") or m.get("objtype", ""))

    # ---------------------------------------------------------------- the whole

    def run(self) -> Path | None:
        import pyarrow as pa
        import pyarrow.parquet as pq

        self.scan()
        if self.first_fix is None or self.origin is None:
            self.log(f"{self.folder.name}: no flight in it (the user's aircraft never sent a position)")
            return None
        started = datetime.fromtimestamp(self.t0, tz=timezone.utc)
        self.recording = self.folder.name
        mp, map_how = self.map_field()
        mode, typ = self.mode_field(), self.type_field()
        src = re.sub(r"^\d{8}-", "", self.folder.name)
        name = match_name.Name(match_name.text(mp) or match_name.UNKNOWN_MAP, mode, typ,
                               match_name.match_id(GAME, src, started.isoformat()))
        stem = str(name)
        work = self.out / f".work-{stem}"
        if work.exists():
            shutil.rmtree(work)
        work.mkdir(parents=True)
        lat0, lon0 = self.origin
        self.project = simtable.tangent_plane(lat0, lon0)
        self.var_units = {e["var"]: e["unit"] for e in self.datums.values()}
        self.var_state = {e["var"]: inventory.is_state({"name": e["var"].split(":")[0], "unit": e.get("doc_unit", ""),
                                                        "datatype": e["datatype"]}) for e in self.datums.values()}
        schema = simtable.Schema()
        tmpl = {c: 0.0 for c in EXTRA_NUM}
        tmpl.update({c: "x" for c in EXTRA_TEXT})
        for col, var in inventory.STATE_COLUMNS:
            tmpl[col] = "x" if col in TEXT_STATE else 0.0
        schema.see(tmpl)
        footer = {"sim": "Microsoft Flight Simulator 2024", "recorder": "heat3d-ext-msfs", "version": __version__,
                  "rates": self._rates(), "cost": self._cost_summary(),
                  "geo": {"lat0": lat0, "lon0": lon0, "rule": "first fix rounded to whole degrees"},
                  "simconnect": {k: v for k, v in self.open_msg.items() if k not in ("kind", "id", "size")}}
        extra = [c for c in schema.columns() if c not in simtable.ACMI_ORDER]
        self.table = simtable.SimTable(work / f"{stem}.parquet", schema, simtable.hints({"lat0": lat0, "lon0": lon0}, extra),
                                       footer)
        self.rows = 0
        self.pending: dict[str, tuple] = {}
        self.props = {"Time": [], "Object": [], "Var": [], "Value": [], "Text": []}
        self.props_rows = 0
        self.props_writer = pq.ParquetWriter(str(work / f"{stem}.props.parquet"), pa.schema(
            [("Time", pa.float64()), ("Object", pa.string()), ("Var", pa.string()), ("Value", pa.float64()),
             ("Text", pa.string())]), compression="zstd", compression_level=9)
        self.packets = {"Time": [], "Kind": [], "Bytes": []}
        self.packets_rows = 0
        self.events_path = work / f"{stem}.events.parquet"
        self.packets_writer = pq.ParquetWriter(str(work / f"{stem}.packets.parquet"), pa.schema(
            [("Time", pa.float64()), ("Kind", pa.string()), ("Bytes", pa.binary())]),
            compression="zstd", compression_level=9)
        # pass B starts from a clean slate of what the journal says (it is read again in order)
        self.datums, self.requests, self.lives, self.all_lives = {}, {}, {}, []
        self.perf, self.ends, self.refused = [], [], []
        self._size_cache = None
        journal: list[tuple[str, str]] = []
        for kind, t, data in capture.records(self.folder):
            if kind == "J":
                e = json.loads(data)
                self._journal(e)
                journal.append(("journal", data.decode("utf-8", "replace")))
                continue
            self._packet(t, data)
            try:
                self._message(t, data)
            except (struct.error, ValueError, KeyError) as e:
                self._event(t, "unread", type(e).__name__, "", None, str(e))
        self._flush_rows()
        for lf in list(self.lives.values()):
            lf.despawn = lf.despawn or "recording ended"
        self.table.close()
        self._flush_props()
        self.props_writer.close()
        self._flush_packets()
        self.packets_writer.close()
        self._flush_events()
        if self.events_writer is not None:
            self.events_writer.close()
        simtable.write_side(work, stem, "units", [self._unit_row(lf) for lf in self.all_lives])
        simtable.write_raw(work, stem, journal)
        doc = self._match_doc(name, mp, map_how, mode, typ, started)
        simtable.write_match(work, stem, doc)
        info = {"game": GAME, "source": self.folder.name, "converter": {"name": "heat3d-ext-msfs", "version": __version__},
                "match": stem, "map": mp, "mode": mode, "started": started.isoformat()}
        path = simtable.finish(work, stem, info, name, self.out / GAME if self.out.name != GAME else self.out)
        shutil.rmtree(work, ignore_errors=True)
        self.log(f"{self.folder.name} -> {path} ({self.rows} rows, {self.props_rows} values, "
                 f"{len(self.all_lives)} objects)")
        return path

    def _unit_row(self, lf: Life) -> dict:
        v = lf.vals
        return {"Object": lf.key, "SimObjectId": lf.sid, "SimObjectType": lf.objtype, "Class": lf.cls,
                "Type": self._type(lf), "Title": v.get("TITLE", ""), "Category": v.get("CATEGORY", ""),
                "ATCId": v.get("ATC ID", ""), "ATCAirline": v.get("ATC AIRLINE", ""),
                "ATCFlightNumber": v.get("ATC FLIGHT NUMBER", ""), "ATCType": v.get("ATC TYPE", ""),
                "ATCModel": v.get("ATC MODEL", ""), "Livery": v.get("LIVERY NAME", ""), "IsUser": lf.cls == "user",
                "FirstSeen": lf.first, "LastSeen": lf.last, "Spawn": lf.cause, "Despawn": lf.despawn,
                "Rows": lf.rows, "Crashed": lf.crashed, "FailuresAtEnd": "; ".join(sorted(lf.failures))}

    def _rates(self) -> dict:
        cfg = self.session.get("config", {})
        return {"own_core": cfg.get("own_core"), "own_full": cfg.get("own_full"), "ai_core": cfg.get("ai_core"),
                "ai_full": cfg.get("ai_full"), "table": "every core message" if self.table_rate <= 0 else
                f"at most {self.table_rate:g} rows a second per object", "events": "exact (receive time)"}

    def _cost_summary(self) -> dict:
        p = [x for x in self.perf if x.get("seconds")]
        if not p:
            return {}

        def mx(k):
            xs = [x[k] for x in p if x.get(k) is not None]
            return max(xs) if xs else None

        def mean(k):
            xs = [x[k] for x in p if x.get(k) is not None]
            return round(sum(xs) / len(xs), 4) if xs else None

        return {"samples": len(p), "cpu_share_mean": mean("cpu_share"), "cpu_share_max": mx("cpu_share"),
                "messages_per_s_mean": mean("messages_per_s"), "bytes_per_s_mean": mean("bytes_per_s"),
                "handle_us_p99_max": mx("handle_us_p99"), "sim_fps_mean": mean("sim_fps_mean"),
                "sim_fps_min": min((x["sim_fps_min"] for x in p if x.get("sim_fps_min") is not None), default=None),
                "objects_max": mx("objects")}

    def _match_doc(self, name, mp, map_how, mode, typ, started) -> dict:
        inv = inventory.load()
        accepted, rejected = {}, {}
        for e in self.datums.values():
            (rejected if e.get("rejected") else accepted)[e["var"]] = e
        rejected = {k: v for k, v in rejected.items() if k not in accepted}
        skipped = [{"var": v["name"], "why": inventory.skipped(v)} for v in inv["simvars"] if inventory.skipped(v)]
        user = next((lf for lf in self.all_lives if lf.cls == "user"), None)
        by_type: dict[str, int] = {}
        for lf in self.all_lives:
            by_type[lf.objtype] = by_type.get(lf.objtype, 0) + 1
        return {
            "format": "heat3d-sim-recording", "version": 1, "game": GAME, "sim": "Microsoft Flight Simulator 2024",
            "name": str(name), "map": mp, "map_source": map_how, "mode": mode, "type": typ,
            "mission": self.states.get("FlightLoaded", ""), "flight_files": self.flt_paths,
            "flight_plan": self.states.get("FlightPlan", ""),
            "started": started.isoformat(), "ended": datetime.fromtimestamp(self.t1, tz=timezone.utc).isoformat(),
            "aircraft": user.vals.get("TITLE", "") if user else "",
            "players": [{"object": user.key, "title": user.vals.get("TITLE", ""), "atc_id": user.vals.get("ATC ID", "")}]
            if user else [],
            "origin": {"lat0": self.origin[0], "lon0": self.origin[1], "rule": "first fix rounded to whole degrees"},
            "rates": self._rates(), "cost": {"summary": self._cost_summary(), "samples": self.perf},
            "simconnect": {k: v for k, v in self.open_msg.items() if k not in ("kind", "id", "size")},
            "recorder": {"version": self.session.get("version"), "dll": self.session.get("dll"),
                         "features": self.session.get("features"), "config": self.session.get("config"),
                         "ended_because": self.ends},
            "objects": {"lives": len(self.all_lives), "by_type": by_type},
            "coverage": {
                "inventory": inv.get("counts"), "inventory_built": inv.get("built"),
                "asked": len(self.datums), "values_accepted": len(accepted), "values_refused": len(rejected),
                "refused": [{"var": k, "unit": v["unit"], "why": v["rejected"]} for k, v in sorted(rejected.items())],
                "refused_other": [{"what": r.get("what"), "detail": r.get("detail"), "why": r.get("why")}
                                  for r in self.refused],
                "not_asked": skipped, "limits": LIMITS,
            },
            "units": {e["var"]: e["unit"] for e in self.datums.values()},
            "airports_near_start": sorted(self.airports, key=lambda a: _dist(self.first_fix[0], self.first_fix[1],
                                                                            a["lat"], a["lon"]))[:20]
            if self.first_fix else [],
            "files": [{"state": f.get("state"), "path": f.get("path")} for f in self.files],
            "rows": {"table": self.rows, "props": self.props_rows, "events": self.events_rows,
                     "packets": self.packets_rows},
        }


def _fmt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:g}"
    return str(v)


def _valid(lat, lon) -> bool:
    return -90 <= lat <= 90 and -180 <= lon <= 180 and not (lat == 0 and lon == 0) and not math.isnan(lat)


def _dist(lat1, lon1, lat2, lon2) -> float:
    r = math.pi / 180
    a = math.sin((lat2 - lat1) * r / 2) ** 2 + math.cos(lat1 * r) * math.cos(lat2 * r) * math.sin((lon2 - lon1) * r / 2) ** 2
    return 2 * 6371000 * math.asin(min(1.0, math.sqrt(a)))


def convert(folder: Path, out: Path, table_rate: float = 0.0, log=print, remove_empty: bool = True) -> Path | None:
    """One capture into its `.3dheat`; a capture without any flight is removed (nothing was flown in it)."""
    path = Converter(folder, out, table_rate, log).run()
    if path is not None:
        (Path(folder) / "converted").write_text(str(path), encoding="utf-8")
    elif remove_empty and capture.finished(folder):
        shutil.rmtree(folder, ignore_errors=True)
    return path
