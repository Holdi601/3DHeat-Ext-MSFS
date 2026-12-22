"""
A fake sim behind the `simconnect.Client` interface, for the tests: it keeps the definitions and requests the
recorder makes and answers with messages built from SimConnect.h's layouts (CHANGED|TAGGED data, events, flow
events, exceptions for names it is told to refuse). No game files, no DLL.
"""

from __future__ import annotations

import struct
from typing import Any

from . import simconnect as sc


def _s(text: str, n: int) -> bytes:
    return text.encode()[: n - 1].ljust(n, b"\0")


class FakeSim:
    def __init__(self, refuse: set[str] | None = None, refuse_units: set[tuple[str, str]] | None = None,
                 states: dict[str, str] | None = None, airports: list[tuple[str, float, float]] | None = None,
                 refuse_blocks_with: set[str] | None = None):
        self.refuse = refuse or set()
        self.refuse_units = refuse_units or set()
        #: Names accepted in a definition but refused on the request of the whole block (the other way a sim may say it).
        self.refuse_blocks_with = refuse_blocks_with or set()
        self.states = states or {"Sim": "", "FlightLoaded": "", "FlightPlan": "", "AircraftLoaded": "", "DialogMode": ""}
        self.airports = airports or []
        self.queue: list[bytes] = []
        self.send = 0
        self.defs: dict[int, list[tuple[int, str, str]]] = {}   # define -> [(datum, var, datatype)]
        self.requests: dict[int, dict] = {}
        self.events: dict[str, int] = {}
        self.client_events: dict[str, int] = {}
        self.groups: dict[int, int] = {}
        self.objects: dict[int, dict] = {1: {"type": "AIRCRAFT", "vals": {}}}
        self.user = 1
        self.frames = 0
        self.calls: list[str] = []
        self.flow = False
        self.opened = False

    # ---------------------------------------------------------------- Client
    def _sid(self, call: str) -> int:
        self.send += 1
        self.calls.append(call)
        return self.send

    def has(self, feature: str) -> bool:
        return True

    def open(self, name: str) -> bool:
        self.opened = True
        self.queue.append(sc.pack(sc.RECV["OPEN"], _s("KittyHawk", 256) + struct.pack("<8I", 12, 1, 0, 0, 12, 1, 0, 0)))
        return True

    def close(self) -> None:
        self.opened = False

    def wait(self, seconds: float) -> None:
        pass

    def messages(self, limit: int = 5000) -> list[bytes]:
        out, self.queue = self.queue[:limit], self.queue[limit:]
        return out

    def add_to_definition(self, define, var, unit, datatype, datum):
        sid = self._sid("AddToDataDefinition")
        base = var.split(":")[0]
        if base in self.refuse or (var, unit) in self.refuse_units or (base, unit) in self.refuse_units:
            self.queue.append(sc.pack(sc.RECV["EXCEPTION"], struct.pack("<III", 7, sid, 3)))
        else:
            dt = {v: k for k, v in sc.DATATYPES.items()}[datatype]
            self.defs.setdefault(define, []).append((datum, var, dt))
        return sid

    def request_data(self, request, define, obj, period, flags=0, interval=0):
        sid = self._sid("RequestDataOnSimObject")
        if period != sc.PERIOD_NEVER and any(v.split(":")[0] in self.refuse_blocks_with
                                             for _d, v, _t in self.defs.get(define, [])):
            self.queue.append(sc.pack(sc.RECV["EXCEPTION"], struct.pack("<III", 7, sid, 0)))
            return sid
        if period == sc.PERIOD_NEVER:
            self.requests.pop(request, None)
        else:
            self.requests[request] = {"define": define, "obj": obj, "period": period, "flags": flags,
                                      "interval": interval, "last": {}, "n": 0}
        return sid

    def request_by_type(self, request, define, radius, objtype):
        sid = self._sid("RequestDataOnSimObjectType")
        name = sc.OBJTYPES[objtype]
        ids = [i for i, o in self.objects.items() if o["type"] == name]
        for n, i in enumerate(ids):
            lat = self.objects[i]["vals"].get("PLANE LATITUDE", 0.0)
            self.queue.append(sc.pack_data(request, i, define, [(0, "FLOAT64", lat)], tagged=False, flags=0,
                                           bytype=True, entry=n + 1, outof=len(ids)))
        return sid

    def subscribe_system_event(self, event, name):
        self.events[name] = event
        return self._sid("SubscribeToSystemEvent")

    def subscribe_flow_events(self):
        self.flow = True
        return self._sid("SubscribeToFlowEvent")

    def map_event(self, event, name):
        self.client_events[name] = event
        return self._sid("MapClientEventToSimEvent")

    def add_to_group(self, group, event):
        self.groups[event] = group
        return self._sid("AddClientEventToNotificationGroup")

    def group_priority(self, group, priority):
        return self._sid("SetNotificationGroupPriority")

    def request_system_state(self, request, state):
        v = self.states.get(state, "")
        self.queue.append(sc.pack(sc.RECV["SYSTEM_STATE"], struct.pack("<IIf", request, 1 if v else 0, 0.0) + _s(v, 260)))
        return self._sid("RequestSystemState")

    def request_airports(self, request):
        body = struct.pack("<IIII", request, len(self.airports), 0, 1)
        for ident, lat, lon in self.airports:
            body += _s(ident, 9) + _s("ED", 3) + struct.pack("<ddd", lat, lon, 100.0)
        self.queue.append(sc.pack(sc.RECV["AIRPORT_LIST"], body))
        return self._sid("RequestFacilitiesList")

    def enumerate_input_events(self, request):
        body = struct.pack("<IIII", request, 1, 0, 1) + _s("LANDING_LIGHT_SWITCH", 64) + struct.pack("<QI", 77, 1) + _s("", 1024)
        self.queue.append(sc.pack(sc.RECV["ENUMERATE_INPUT_EVENTS"], body))
        return self._sid("EnumerateInputEvents")

    def subscribe_input_events(self):
        return self._sid("SubscribeInputEvent")

    # ---------------------------------------------------------------- the sim's side
    def set(self, obj: int, vals: dict[str, Any]) -> None:
        self.objects.setdefault(obj, {"type": "AIRCRAFT", "vals": {}})["vals"].update(vals)

    def add_object(self, obj: int, objtype: str = "AIRCRAFT", vals: dict | None = None, announce: bool = True) -> None:
        self.objects[obj] = {"type": objtype, "vals": dict(vals or {})}
        if announce and "ObjectAdded" in self.events:
            self.queue.append(sc.pack_event(self.events["ObjectAdded"], obj, rid="EVENT_OBJECT_ADDREMOVE",
                                            extra=struct.pack("<I", sc.OBJTYPE[objtype])))

    def remove_object(self, obj: int) -> None:
        o = self.objects.pop(obj)
        for rid in [r for r, q in self.requests.items() if q["obj"] == obj]:
            self.requests.pop(rid)
        if "ObjectRemoved" in self.events:
            self.queue.append(sc.pack_event(self.events["ObjectRemoved"], obj, rid="EVENT_OBJECT_ADDREMOVE",
                                            extra=struct.pack("<I", sc.OBJTYPE[o["type"]])))

    def fire(self, name: str, data: int = 0, filename: str | None = None) -> None:
        if name not in self.events:
            return
        if filename is not None:
            self.queue.append(sc.pack_event(self.events[name], data, rid="EVENT_FILENAME",
                                            extra=_s(filename, 260) + struct.pack("<I", 0)))
        else:
            self.queue.append(sc.pack_event(self.events[name], data))

    def frame_event(self, fps: float = 30.0) -> None:
        if "Frame" in self.events:
            self.queue.append(sc.pack_event(self.events["Frame"], 0, rid="EVENT_FRAME", extra=struct.pack("<ff", fps, 1.0)))

    def flow_event(self, name: str, path: str = "") -> None:
        self.queue.append(sc.pack(sc.RECV["FLOW_EVENT"], struct.pack("<I", sc.FLOW_EVENTS.index(name)) + _s(path, 256)))

    def key(self, name: str, data: int = 0) -> None:
        eid = self.client_events[name]
        self.queue.append(sc.pack_event(eid, data, group=self.groups.get(eid, 0)))

    def input_event(self, hash_: int, value: float) -> None:
        self.queue.append(sc.pack(sc.RECV["SUBSCRIBE_INPUT_EVENT"], struct.pack("<QId", hash_, 1, value)))

    def quit(self) -> None:
        self.queue.append(sc.pack(sc.RECV["QUIT"], b""))

    def frame(self) -> None:
        """One sim frame: every request due sends what changed (CHANGED|TAGGED) or everything (plain)."""
        self.frames += 1
        for rid, q in list(self.requests.items()):
            obj = self.user if q["obj"] == sc.OBJECT_ID_USER else q["obj"]
            if obj not in self.objects:
                continue
            q["n"] += 1
            every = 30 if q["period"] == sc.PERIOD_SECOND else q["interval"] + 1
            if (q["n"] - 1) % every:
                continue
            vals = self.objects[obj]["vals"]
            items = []
            for datum, var, dt in self.defs.get(q["define"], []):
                v = vals.get(var, "" if dt == "STRING256" else (0.0, 0.0, 0.0) if dt in ("XYZ", "LATLONALT") else 0.0)
                if q["flags"] & sc.FLAG_CHANGED and q["last"].get(datum) == v:
                    continue
                q["last"][datum] = v
                items.append((datum, dt, v))
            if items:
                self.queue.append(sc.pack_data(rid, obj, q["define"], items, tagged=bool(q["flags"] & sc.FLAG_TAGGED),
                                               flags=q["flags"]))
