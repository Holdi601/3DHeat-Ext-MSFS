"""
The live recorder: connects to the sim through SimConnect (read-only), asks for everything the inventory lists for
the user's aircraft and for every object SimConnect knows (AI traffic, other players, boats, ground vehicles,
animals, the avatar), and writes every message it gets into a capture (capture.py), one per flight.

What it asks for (docs/recorder.md):
- core block (position, attitude, speeds) per object at the core rate, full inventory blocks (every other SimVar,
  indexed ones over their range) at the full rate; both CHANGED|TAGGED, so only values that changed are sent;
- objects: ObjectAdded/ObjectRemoved events, plus a scan of every object type within SimConnect's maximum radius
  (200 km) every few seconds for objects that were there before the recorder connected;
- every system event (except the empty 4sec/6Hz timers), flow events (2024), every key event as a non-maskable
  notification at the lowest priority (the sim and every other client see it first; nothing is held back), the
  aircraft's input events, the system states, the airport list (for the flight's name);
- a SimVar the sim refuses (exception on its send id) is asked again with the documentation's own unit, then as
  `number`; every attempt is in the journal.

A flight ends with the sim's flight-end / back-to-menu flow event, a new flight loaded after one was flown, the sim
quitting, or the recorder stopping; each finished capture is handed to `on_flight_end` (the converter).
"""

from __future__ import annotations

import os
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import __version__, capture, config, inventory
from . import simconnect as sc

CORE_DEF, SCAN_DEF = 1, 2
USER_DEF0, AIR_DEF0, OTHER_DEF0 = 100, 1000, 3000
EVENT0 = 1               # system events: EVENT0 + i
KEY0, KEY_GROUP0, KEYS_PER_GROUP = 10_000, 10, 250
STATE_REQ0, AIRPORT_REQ, INPUT_REQ, SCAN_REQ0 = 50, 60, 61, 70
DATA_REQ0 = 1_000
AIR_TYPES = ("AIRCRAFT", "HELICOPTER", "HOT_AIR_BALLOON", "USER")
#: Exceptions on a request that mean "something in the block", not "too many": the block is split.
SPLIT_ON = {"NAME_UNRECOGNIZED", "DATA_ERROR", "INVALID_DATA_TYPE", "INVALID_DATA_SIZE", "DEFINITION_ERROR",
            "SIZE_MISMATCH", "UNRECOGNIZED_ID_IN_DEFINITION"}


@dataclass
class Datum:
    id: int
    define: int
    var: str
    unit: str
    datatype: str
    attempt: int = 0
    item: inventory.Item | None = None
    send: int = 0
    rejected: str = ""


@dataclass
class Obj:
    id: int
    objtype: str
    cls: str                     # user | air | other
    cause: str
    requests: list[int] = field(default_factory=list)
    gone: bool = False


class Recorder:
    def __init__(self, client_factory: Callable[[], Any], cfg: dict | None = None, captures: Path | None = None,
                 inv: dict | None = None, on_flight_end: Callable[[Path], None] | None = None,
                 clock: Callable[[], float] = time.time, log: Callable[[str], None] = print):
        self.factory = client_factory
        self.cfg = dict(config.DEFAULTS, **(cfg or {}))
        self.captures = Path(captures or config.captures_dir())
        self.inv = inv or inventory.load()
        self.on_flight_end = on_flight_end
        self.clock = clock
        self.log = log
        self.client: Any = None
        self.cap: capture.Writer | None = None
        self.reset()

    # ---------------------------------------------------------------- state

    def reset(self) -> None:
        self.datums: dict[int, Datum] = {}
        self.sends: dict[int, tuple[str, Any]] = {}
        self.defines: dict[str, list[int]] = {"user": [], "air": [], "other": []}
        self.events: dict[int, str] = {}
        self.objects: dict[int, Obj] = {}
        self.requests: dict[int, tuple[int, int, str]] = {}
        self.next_datum = 1
        self.next_define = {"user": USER_DEF0, "air": AIR_DEF0, "other": OTHER_DEF0}
        self.next_request = DATA_REQ0
        self.user_id: int | None = None
        self.retry: list[Datum] = []
        self.fps = deque(maxlen=600)
        self.fps_used = 30.0
        self.flown = False
        self.sim_stopped_at: float | None = None
        self.last_scan = 0.0
        self.last_perf = self.clock()
        self.cpu0 = time.process_time()
        self.msgs = 0
        self.msg_bytes = 0
        self.handle_us: list[float] = []
        self.key_names: dict[int, str] = {}
        self.features: dict[str, bool] = {}
        self.split_done: set[int] = set()

    # ---------------------------------------------------------------- capture

    def _capture(self) -> capture.Writer:
        if self.cap is None:
            stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.clock()))
            folder = self.captures / f"{stamp}-{os.getpid()}"
            n = 1
            while folder.exists():
                n += 1
                folder = self.captures / f"{stamp}-{os.getpid()}-{n}"
            self.cap = capture.Writer(folder, self.cfg.get("chunk_mb", 64))
            self.flown = False
            self._journal_state()
        return self.cap

    def journal(self, kind: str, **entry) -> None:
        self._capture().journal(self.clock(), {"j": kind, **entry})

    def _journal_state(self) -> None:
        """Everything a converter needs to read this capture alone: the session, every definition item, requests,
        objects, event names."""
        assert self.cap is not None
        t = self.clock()
        inv = self.inv
        self.cap.journal(t, {"j": "session", "recorder": "heat3d-ext-msfs", "version": __version__,
                             "config": self.cfg, "dll": str(getattr(self.client, "path", "") or ""),
                             "features": self.features,
                             "inventory": {"built": inv.get("built"), "source": inv.get("source"),
                                           "counts": inv.get("counts")}})
        for d in self.datums.values():
            self.cap.journal(t, self._datum_entry(d))
        self.cap.journal(t, {"j": "events", "names": {str(k): v for k, v in self.events.items()}})
        if self.key_names:
            self.cap.journal(t, {"j": "keys", "names": {str(k): v for k, v in self.key_names.items()}})
        for o in self.objects.values():
            if not o.gone:
                self.cap.journal(t, {"j": "object", "id": o.id, "objtype": o.objtype, "cls": o.cls,
                                     "cause": "known at capture start" if o.cause != "user" else "user"})
        for rid, (obj, define, rate) in self.requests.items():
            self.cap.journal(t, {"j": "request", "request": rid, "object": obj, "define": define, "rate": rate})
        if self.user_id is not None:
            self.cap.journal(t, {"j": "user", "id": self.user_id})

    def _datum_entry(self, d: Datum) -> dict:
        it = d.item
        return {"j": "datum", "datum": d.id, "define": d.define, "var": d.var, "unit": d.unit, "datatype": d.datatype,
                "attempt": d.attempt, "send": d.send, "rejected": d.rejected,
                "category": it.category if it else "core", "doc_unit": it.doc_unit if it else d.unit}

    def end_flight(self, why: str) -> Path | None:
        if self.cap is None:
            return None
        self.journal("end", why=why)
        self._perf(force=True)
        folder = self.cap.folder
        self.cap.close(why)
        self.cap = None
        self.log(f"flight ended ({why}): {folder}")
        if self.on_flight_end is not None:
            try:
                self.on_flight_end(folder)
            except Exception as e:  # the converter failing never stops the recording
                self.log(f"convert failed to start: {e}")
        return folder

    # ---------------------------------------------------------------- setup

    def connect(self) -> bool:
        try:
            self.client = self.factory()
        except OSError as e:
            self.log(f"SimConnect.dll did not load: {e}")
            return False
        if not self.client.open("3DHeat MSFS recorder"):
            self.client = None
            return False
        self.reset()
        self.features = {f: bool(self.client.has(f)) for f in
                         ("SubscribeToFlowEvent", "EnumerateInputEvents", "SubscribeInputEvent",
                          "RequestFacilitiesList", "GetLastSentPacketID")}
        self.setup()
        return True

    def _define(self, cls: str, items: list[inventory.Item], define: int | None = None) -> list[int]:
        """Items into definitions of `values_per_block` values (one data message per definition and object when
        something in it changed; fewer, bigger blocks mean fewer requests for SimConnect to keep)."""
        out = []
        for chunk in inventory.chunks(items, int(self.cfg.get("values_per_block", 500))):
            d = define if define is not None else self.next_define[cls]
            if define is None:
                self.next_define[cls] += 1
            for it in chunk:
                self._add(d, it.var, it.unit, it.datatype, it, 0)
            out.append(d)
        return out

    def _add(self, define: int, var: str, unit: str, datatype: str, item, attempt: int) -> Datum:
        d = Datum(self.next_datum, define, var, unit, datatype, attempt, item)
        self.next_datum += 1
        d.send = self.client.add_to_definition(define, var, unit, sc.DATATYPES[datatype], d.id)
        if d.send:
            self.sends[d.send] = ("datum", d.id)
        self.datums[d.id] = d
        if self.cap is not None:
            self.cap.journal(self.clock(), self._datum_entry(d))
        return d

    def setup(self) -> None:
        c, cfg, inv = self.client, self.cfg, self.inv
        for var, unit, _col in inventory.CORE:
            self._add(CORE_DEF, var, unit, "FLOAT64", None, 0)
        self._add(SCAN_DEF, "PLANE LATITUDE", "degrees", "FLOAT64", None, 0)
        self.defines["user"] = self._define("user", inventory.expand(inv, inventory.ranges_for(cfg, False), True, True))
        self.defines["air"] = self._define("air", inventory.expand(inv, inventory.ranges_for(cfg, True), True, False))
        self.defines["other"] = self._define("other", inventory.expand(inv, inventory.ranges_for(cfg, True), False, False))
        names = [e for e in inv.get("system_events", []) if e not in sc.TIMER_EVENTS]
        for i, name in enumerate(names):
            self.events[EVENT0 + i] = name
            s = c.subscribe_system_event(EVENT0 + i, name)
            if s:
                self.sends[s] = ("event", name)
        if self.features.get("SubscribeToFlowEvent"):
            c.subscribe_flow_events()
        if cfg.get("key_events", True):
            groups = set()
            for i, k in enumerate(inv.get("key_events", [])):
                eid, group = KEY0 + i, KEY_GROUP0 + i // KEYS_PER_GROUP
                self.key_names[eid] = k["name"]
                s = c.map_event(eid, k["name"])
                if s:
                    self.sends[s] = ("key", k["name"])
                c.add_to_group(group, eid)
                groups.add(group)
            for g in sorted(groups):
                c.group_priority(g, sc.GROUP_PRIORITY_LOWEST)
        self.ask_states()
        if self.features.get("RequestFacilitiesList"):
            c.request_airports(AIRPORT_REQ)
        if cfg.get("input_events", True) and self.features.get("EnumerateInputEvents"):
            c.enumerate_input_events(INPUT_REQ)
            if self.features.get("SubscribeInputEvent"):
                c.subscribe_input_events()
        self.track(sc.OBJECT_ID_USER, "USER", "user")
        self.scan()

    def ask_states(self) -> None:
        for i, st in enumerate(sc.SYSTEM_STATES):
            self.client.request_system_state(STATE_REQ0 + i, st)

    # ---------------------------------------------------------------- objects and requests

    def _rates(self, cls: str) -> tuple[str, str]:
        if cls == "user":
            return self.cfg["own_core"], self.cfg["own_full"]
        return self.cfg["ai_core"], self.cfg["ai_full"]

    def _request(self, obj: int, define: int, rate: str, rid: int | None = None) -> int:
        if rid is None:
            rid = self.next_request
            self.next_request += 1
        period, interval, _hz = config.period(rate, self.fps_used)
        send = self.client.request_data(rid, define, obj, period, sc.FLAG_CHANGED | sc.FLAG_TAGGED, interval)
        if send:
            self.sends[send] = ("request", {"request": rid, "object": obj, "define": define})
        self.requests[rid] = (obj, define, rate)
        if self.cap is not None:
            self.cap.journal(self.clock(), {"j": "request", "request": rid, "object": obj, "define": define,
                                            "rate": rate, "period": period, "interval": interval})
        return rid

    def track(self, oid: int, objtype: str, cause: str) -> Obj:
        if oid in self.objects and not self.objects[oid].gone:
            return self.objects[oid]
        cls = "user" if oid == sc.OBJECT_ID_USER else ("air" if objtype in AIR_TYPES else "other")
        o = Obj(oid, objtype, cls, cause)
        self.objects[oid] = o
        core, full = self._rates(cls)
        o.requests.append(self._request(oid, CORE_DEF, core))
        for d in self.defines[cls]:
            o.requests.append(self._request(oid, d, full))
        self.journal("object", id=oid, objtype=objtype, cls=cls, cause=cause)
        return o

    def untrack(self, oid: int, cause: str) -> None:
        o = self.objects.get(oid)
        if o is None or o.gone:
            return
        o.gone = True
        for rid in o.requests:
            obj, define, _rate = self.requests.pop(rid, (oid, 0, ""))
            self.client.request_data(rid, define, obj, sc.PERIOD_NEVER, 0, 0)
        self.journal("gone", id=oid, cause=cause)

    def scan(self) -> None:
        radius = int(min(self.cfg.get("radius_m", sc.MAX_RADIUS_M), sc.MAX_RADIUS_M))
        for i, t in enumerate(sc.SCAN_TYPES):
            self.client.request_by_type(SCAN_REQ0 + i, SCAN_DEF, radius, sc.OBJTYPE[t])
        self.last_scan = self.clock()

    def rerate(self) -> None:
        """Re-ask the per-n-frames requests when the sim's frame rate moved by a third (rate stays per second)."""
        if not self.fps:
            return
        fps = sorted(self.fps)[len(self.fps) // 2]
        if abs(fps - self.fps_used) < self.fps_used / 3:
            return
        self.fps_used = fps
        for rid, (obj, define, rate) in list(self.requests.items()):
            if rate not in ("frame", "1"):
                self._request(obj, define, rate, rid)
        self.journal("rerate", fps=fps)

    # ---------------------------------------------------------------- messages

    def handle(self, raw: bytes, t: float | None = None) -> None:
        t0 = time.perf_counter()
        t = self.clock() if t is None else t
        try:
            m = sc.decode(raw)
        except ValueError:
            self._capture().message(t, raw)
            return
        kind = m["kind"]
        # Frame events alone (menus, pauses, dialogs) open no capture; their frame rate still counts.
        if self.cap is None and kind == "event_frame":
            if self.events.get(m["event"]) == "Frame" and m.get("fps"):
                self.fps.append(m["fps"])
            return
        self._capture().message(t, raw)
        self.msgs += 1
        self.msg_bytes += len(raw)
        if kind == "exception":
            self._exception(m)
        elif kind == "quit":
            self.end_flight("sim closed")
            self.close_client()
        elif kind == "event_frame":
            if self.events.get(m["event"]) == "Frame" and m.get("fps"):
                self.fps.append(m["fps"])
        elif kind in ("event", "event_filename", "event_object_addremove", "event_ex1"):
            self._event(m, t)
        elif kind == "flow_event":
            self._flow(m)
        elif kind == "simobject_data":
            if m["define"] == CORE_DEF:
                self.flown = True
                if m["request"] in self.requests and self.requests[m["request"]][0] == sc.OBJECT_ID_USER:
                    if self.user_id != m["object"]:
                        self.user_id = m["object"]
                        self.journal("user", id=self.user_id)
                        if self.user_id in self.objects:  # listed as an AI object before its own data came
                            self.untrack(self.user_id, "is the user's aircraft")
                        self.scan()  # objects around are listed once the user's own id is known
        elif kind == "simobject_data_bytype":
            i = m["request"] - SCAN_REQ0
            if 0 <= i < len(sc.SCAN_TYPES) and self.user_id is not None and m["outof"] \
                    and m["object"] not in (self.user_id, sc.OBJECT_ID_USER):
                o = self.objects.get(m["object"])
                if o is None or o.gone:
                    self.track(m["object"], sc.SCAN_TYPES[i], "scan")
        elif kind == "system_state":
            self._state(m)
        elif kind == "enumerate_input_events":
            self.journal("input_events", events=m.get("input_events", []))
        self.handle_us.append((time.perf_counter() - t0) * 1e6)

    def _exception(self, m: dict) -> None:
        what = self.sends.get(m["send_id"])
        if not what:
            return
        if what[0] != "datum":
            self.journal("refused", what=what[0], detail=what[1], why=m["name"])
            if what[0] == "request" and m["name"] in SPLIT_ON:
                self._split(what[1]["define"])
            return
        if what[0] == "datum":
            d = self.datums.get(what[1])
            if d is None or d.rejected:
                return
            d.rejected = m["name"]
            self.journal("reject", datum=d.id, var=d.var, unit=d.unit, why=m["name"], index=m["index"])
            if d.item is not None and d.attempt < 2:
                self.retry.append(d)

    def _split(self, define: int) -> None:
        """A block the sim refused as a whole (a bad value in it, if the sim reports it on the request and not on
        the item): its values again in four smaller blocks, down to one value each; a single value refused is
        rejected. The old block's requests end."""
        if define in self.split_done or define in (CORE_DEF, SCAN_DEF):
            return
        self.split_done.add(define)
        cls = next((k for k, v in self.defines.items() if define in v), None)
        if cls is None:
            return
        ds = [d for d in self.datums.values() if d.define == define and not d.rejected and d.item is not None]
        for rid, (obj, dfn, _rate) in list(self.requests.items()):
            if dfn == define:
                self.client.request_data(rid, define, obj, sc.PERIOD_NEVER, 0, 0)
                self.requests.pop(rid)
        self.defines[cls].remove(define)
        if len(ds) <= 1:
            for d in ds:
                d.rejected = "block refused"
                self.journal("reject", datum=d.id, var=d.var, unit=d.unit, why="block refused", index=0)
            return
        size = max(1, len(ds) // 4)
        for part in [ds[i:i + size] for i in range(0, len(ds), size)]:
            nd = self.next_define[cls]
            self.next_define[cls] += 1
            for d in part:
                self._add(nd, d.var, d.unit, d.datatype, d.item, d.attempt)
            self.defines[cls].append(nd)
            for o in list(self.objects.values()):
                if not o.gone and o.cls == cls:
                    o.requests.append(self._request(o.id, nd, self._rates(cls)[1]))
        self.journal("split", define=define, values=len(ds), into=size)

    def _retry(self) -> None:
        """Refused SimVars again in a definition of their own: the doc's unit, then `number`."""
        if not self.retry:
            return
        by_cls: dict[str, list[Datum]] = {}
        for d in self.retry:
            cls = next((k for k, v in self.defines.items() if d.define in v), "user")
            by_cls.setdefault(cls, []).append(d)
        self.retry = []
        for cls, ds in by_cls.items():
            define = self.next_define[cls]
            self.next_define[cls] += 1
            for d in ds:
                it = d.item
                unit = it.doc_unit if d.attempt == 0 and it.doc_unit and it.doc_unit != d.unit else "number"
                if it.datatype == "STRING256" or unit == d.unit:
                    continue
                self._add(define, d.var, unit, d.datatype, it, d.attempt + 1)
            self.defines[cls].append(define)
            for o in list(self.objects.values()):
                if not o.gone and o.cls == cls:
                    o.requests.append(self._request(o.id, define, self._rates(cls)[1]))

    def _event(self, m: dict, t: float) -> None:
        name = self.events.get(m["event"], "")
        if name == "ObjectAdded" and m["kind"] == "event_object_addremove":
            if m["data"] not in (self.user_id,):
                self.track(m["data"], m.get("objtype", "ALL"), "added")
        elif name == "ObjectRemoved":
            self.untrack(m["data"], "removed")
        elif name == "SimStop":
            self.sim_stopped_at = t
        elif name == "SimStart":
            self.sim_stopped_at = None
        elif name in ("FlightLoaded", "FlightPlanActivated", "FlightPlanDeactivated", "AircraftLoaded"):
            if name == "FlightLoaded" and self.flown and not self.features.get("SubscribeToFlowEvent"):
                self.end_flight("another flight loaded")
            self.ask_states()
            if name == "AircraftLoaded" and self.cfg.get("input_events", True) and self.features.get("EnumerateInputEvents"):
                self.client.enumerate_input_events(INPUT_REQ)

    def _flow(self, m: dict) -> None:
        f = m.get("flow")
        if f in ("FLIGHT_END", "BACK_TO_MAIN_MENU") and self.flown:
            self.end_flight(f.lower().replace("_", " "))
        elif f in ("FLT_LOADED", "FLIGHT_START"):
            if f == "FLT_LOADED" and self.flown:
                self.end_flight("another flight loaded")
            self.ask_states()

    def _state(self, m: dict) -> None:
        """A system state; a flight plan or flight file it names is read from the disk (read-only) when it is there."""
        i = m["request"] - STATE_REQ0
        name = sc.SYSTEM_STATES[i] if 0 <= i < len(sc.SYSTEM_STATES) else str(m["request"])
        path = m.get("string") or ""
        if name in ("FlightPlan", "FlightLoaded") and path:
            p = Path(path)
            try:
                if p.is_file() and p.stat().st_size < 8 << 20:
                    self.journal("file", state=name, path=path,
                                 text=p.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                pass

    # ---------------------------------------------------------------- the loop

    def _perf(self, force: bool = False) -> None:
        now = self.clock()
        if not force and now - self.last_perf < 10:
            return
        dt = max(now - self.last_perf, 1e-6)
        cpu = time.process_time()
        h = sorted(self.handle_us)
        fps = list(self.fps)
        entry = {"seconds": round(dt, 3), "messages": self.msgs, "bytes": self.msg_bytes,
                 "messages_per_s": round(self.msgs / dt, 1), "bytes_per_s": round(self.msg_bytes / dt),
                 "cpu_share": round((cpu - self.cpu0) / dt, 4),
                 "handle_us_p50": round(h[len(h) // 2], 1) if h else None,
                 "handle_us_p99": round(h[int(len(h) * 0.99)], 1) if h else None,
                 "handle_us_max": round(h[-1], 1) if h else None,
                 "sim_fps_mean": round(sum(fps) / len(fps), 1) if fps else None,
                 "sim_fps_min": round(min(fps), 1) if fps else None,
                 "objects": sum(1 for o in self.objects.values() if not o.gone), "requests": len(self.requests),
                 "fps_used": self.fps_used}
        if self.cap is not None:
            entry["capture_bytes"] = self.cap.bytes
            self.journal("perf", **entry)
        self.last_perf, self.cpu0, self.msgs, self.msg_bytes, self.handle_us = now, cpu, 0, 0, []

    def tick(self) -> None:
        """Work between messages: retries, scans, frame-rate re-asks, a flight left in the menu, the cost record."""
        now = self.clock()
        self._retry()
        if now - self.last_scan >= float(self.cfg.get("rescan_s", 5.0)):
            self.scan()
        self.rerate()
        if self.sim_stopped_at and now - self.sim_stopped_at > 120 and self.flown \
                and not self.features.get("SubscribeToFlowEvent"):
            self.end_flight("sim stopped")
            self.sim_stopped_at = None
        self._perf()

    def poll(self) -> int:
        msgs = self.client.messages() if self.client is not None else []
        for raw in msgs:
            self.handle(raw)
            if self.client is None:
                break
        if self.client is not None:
            self.tick()
        return len(msgs)

    def close_client(self) -> None:
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass
        self.client = None

    def run(self, stop: Callable[[], bool] = lambda: False, retry_s: float = 5.0) -> None:
        """Until `stop()`: connect (again) whenever the sim runs, record, hand each finished flight on."""
        next_try = 0.0
        try:
            while not stop():
                if self.client is None:
                    if time.monotonic() >= next_try:
                        next_try = time.monotonic() + retry_s
                        if self.connect():
                            self.log("connected to the sim")
                            continue
                    time.sleep(0.5)
                    continue
                if self.poll() == 0 and self.client is not None:
                    self.client.wait(0.05)
        finally:
            self.end_flight("recorder stopped")
            self.close_client()
