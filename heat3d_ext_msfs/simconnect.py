"""
SimConnect, read-only: the calls the recorder makes, the messages it reads, and where the client DLL is.

The recorder talks to a `Client` (this module's `DllClient` on the player's SimConnect.dll through ctypes, or
`fake.FakeSim` in the tests). Only reading calls exist here: open, data definitions and requests, system/flow/input
event subscriptions, key-event notifications (non-maskable, lowest priority: the sim sees every event first and
nothing is held back), system state and facility lists. No SetDataOnSimObject, no TransmitClientEvent, no AI calls.

Layouts (SimConnect.h, #pragma pack 1; the SDK docs' structures pages): every message starts with SIMCONNECT_RECV
{DWORD dwSize, dwVersion, dwID}.
"""

from __future__ import annotations

import ctypes
import os
import struct
import sys
from pathlib import Path
from typing import Any, Protocol

# ------------------------------------------------------------------ constants (SDK enums)

RECV_NAMES = ["NULL", "EXCEPTION", "OPEN", "QUIT", "EVENT", "EVENT_OBJECT_ADDREMOVE", "EVENT_FILENAME", "EVENT_FRAME",
              "SIMOBJECT_DATA", "SIMOBJECT_DATA_BYTYPE", "WEATHER_OBSERVATION", "CLOUD_STATE", "ASSIGNED_OBJECT_ID",
              "RESERVED_KEY", "CUSTOM_ACTION", "SYSTEM_STATE", "CLIENT_DATA", "EVENT_WEATHER_MODE", "AIRPORT_LIST",
              "VOR_LIST", "NDB_LIST", "WAYPOINT_LIST", "EVENT_MULTIPLAYER_SERVER_STARTED",
              "EVENT_MULTIPLAYER_CLIENT_STARTED", "EVENT_MULTIPLAYER_SESSION_ENDED", "EVENT_RACE_END",
              "EVENT_RACE_LAP", "PICK", "EVENT_EX1", "FACILITY_DATA", "FACILITY_DATA_END", "FACILITY_MINIMAL_LIST",
              "JETWAY_DATA", "CONTROLLERS_LIST", "ACTION_CALLBACK", "ENUMERATE_INPUT_EVENTS", "GET_INPUT_EVENT",
              "SUBSCRIBE_INPUT_EVENT", "ENUMERATE_INPUT_EVENT_PARAMS", "ENUMERATE_SIMOBJECT_AND_LIVERY_LIST",
              "FLOW_EVENT", "CAMERA_DATA", "CAMERA_STATUS", "CAMERA_DEFINITION_LIST", "COMM_BUS", "CAMERA_WORLD_LOCKER"]
RECV = {n: i for i, n in enumerate(RECV_NAMES)}

DATATYPES = {"INVALID": 0, "INT32": 1, "INT64": 2, "FLOAT32": 3, "FLOAT64": 4, "STRING8": 5, "STRING32": 6,
             "STRING64": 7, "STRING128": 8, "STRING256": 9, "STRING260": 10, "STRINGV": 11, "INITPOSITION": 12,
             "MARKERSTATE": 13, "WAYPOINT": 14, "LATLONALT": 15, "XYZ": 16}
PERIOD_NEVER, PERIOD_ONCE, PERIOD_VISUAL_FRAME, PERIOD_SIM_FRAME, PERIOD_SECOND = range(5)
FLAG_CHANGED, FLAG_TAGGED = 1, 2
OBJECT_ID_USER = 0
UNUSED = 0xFFFFFFFF
GROUP_PRIORITY_LOWEST = 4000000000
OBJTYPES = ["USER", "ALL", "AIRCRAFT", "HELICOPTER", "BOAT", "GROUND", "HOT_AIR_BALLOON", "ANIMAL", "USER_AVATAR",
            "USER_CURRENT"]
OBJTYPE = {n: i for i, n in enumerate(OBJTYPES)}
#: The types scanned for objects (radius limited) - every kind SimConnect lists.
SCAN_TYPES = ("AIRCRAFT", "HELICOPTER", "BOAT", "GROUND", "HOT_AIR_BALLOON", "ANIMAL", "USER_AVATAR")
#: SimConnect's own limit for RequestDataOnSimObjectType (OUT_OF_BOUNDS above it).
MAX_RADIUS_M = 200_000
FLOW_EVENTS = ["NONE", "FLT_LOAD", "FLT_LOADED", "TELEPORT_START", "TELEPORT_DONE", "BACK_ON_TRACK_START",
               "BACK_ON_TRACK_DONE", "SKIP_START", "SKIP_DONE", "BACK_TO_MAIN_MENU", "RTC_START", "RTC_END",
               "REPLAY_START", "REPLAY_END", "FLIGHT_START", "FLIGHT_END", "PLANE_CRASH"]
EXCEPTIONS = ["NONE", "ERROR", "SIZE_MISMATCH", "UNRECOGNIZED_ID", "UNOPENED", "VERSION_MISMATCH", "TOO_MANY_GROUPS",
              "NAME_UNRECOGNIZED", "TOO_MANY_EVENT_NAMES", "EVENT_ID_DUPLICATE", "TOO_MANY_MAPS", "TOO_MANY_OBJECTS",
              "TOO_MANY_REQUESTS", "WEATHER_INVALID_PORT", "WEATHER_INVALID_METAR",
              "WEATHER_UNABLE_TO_GET_OBSERVATION", "WEATHER_UNABLE_TO_CREATE_STATION",
              "WEATHER_UNABLE_TO_REMOVE_STATION", "INVALID_DATA_TYPE", "INVALID_DATA_SIZE", "DATA_ERROR",
              "INVALID_ARRAY", "CREATE_OBJECT_FAILED", "LOAD_FLIGHTPLAN_FAILED", "OPERATION_INVALID_FOR_OBJECT_TYPE",
              "ILLEGAL_OPERATION", "ALREADY_SUBSCRIBED", "INVALID_ENUM", "DEFINITION_ERROR", "DUPLICATE_ID",
              "DATUM_ID", "OUT_OF_BOUNDS", "ALREADY_CREATED", "OBJECT_OUTSIDE_REALITY_BUBBLE", "OBJECT_CONTAINER",
              "OBJECT_AI", "OBJECT_ATC", "OBJECT_SCHEDULE", "JETWAY_DATA", "ACTION_NOT_FOUND"]
FACILITY_LIST_AIRPORT = 0
SYSTEM_STATES = ("AircraftLoaded", "DialogMode", "FlightLoaded", "FlightPlan", "Sim")
#: System events not subscribed: timers that carry nothing (1sec is kept as a heartbeat).
TIMER_EVENTS = ("4sec", "6Hz")
#: Per-frame events: subscribed (frame rate, sim speed) but kept as a series, not as one event row each.
FRAME_EVENTS = ("Frame", "PauseFrame", "DialogFrame")


# ------------------------------------------------------------------ decoding

def _text(buf: bytes, offset: int, length: int) -> str:
    return buf[offset:offset + length].split(b"\0", 1)[0].decode("utf-8", "replace")


def head(buf: bytes) -> tuple[int, int, int]:
    """(size, version, id)."""
    if len(buf) < 12:
        raise ValueError("shorter than SIMCONNECT_RECV")
    return struct.unpack_from("<III", buf, 0)


def decode(buf: bytes) -> dict[str, Any]:
    """One message as a dict with `kind` (the SIMCONNECT_RECV_ID name, lower case). Data payloads are not unpacked
    here (`data_items` does it with the definitions); everything else is read whole."""
    size, version, rid = head(buf)
    kind = RECV_NAMES[rid].lower() if rid < len(RECV_NAMES) else f"recv_{rid}"
    out: dict[str, Any] = {"kind": kind, "id": rid, "version": version, "size": size}
    u = struct.unpack_from
    try:
        if rid == RECV["EXCEPTION"]:
            exc, send_id, index = u("<III", buf, 12)
            out.update(exception=exc, name=EXCEPTIONS[exc] if exc < len(EXCEPTIONS) else str(exc), send_id=send_id,
                       index=index)
        elif rid == RECV["OPEN"]:
            out["application"] = _text(buf, 12, 256)
            if len(buf) >= 268 + 32:
                (out["app_major"], out["app_minor"], out["app_build_major"], out["app_build_minor"],
                 out["sc_major"], out["sc_minor"], out["sc_build_major"], out["sc_build_minor"]) = u("<8I", buf, 268)
        elif rid in (RECV["EVENT"], RECV["EVENT_FILENAME"], RECV["EVENT_OBJECT_ADDREMOVE"], RECV["EVENT_FRAME"],
                     RECV["EVENT_EX1"], RECV["EVENT_MULTIPLAYER_SERVER_STARTED"],
                     RECV["EVENT_MULTIPLAYER_CLIENT_STARTED"], RECV["EVENT_MULTIPLAYER_SESSION_ENDED"],
                     RECV["EVENT_RACE_END"], RECV["EVENT_RACE_LAP"], RECV["EVENT_WEATHER_MODE"]):
            group, event, data = u("<III", buf, 12)
            out.update(group=group, event=event, data=data)
            if rid == RECV["EVENT_FILENAME"]:
                out["filename"] = _text(buf, 24, 260)
                if len(buf) >= 288:
                    out["flags"] = u("<I", buf, 284)[0]
            elif rid == RECV["EVENT_OBJECT_ADDREMOVE"] and len(buf) >= 28:
                t = u("<I", buf, 24)[0]
                out["objtype"] = OBJTYPES[t] if t < len(OBJTYPES) else str(t)
            elif rid == RECV["EVENT_FRAME"] and len(buf) >= 32:
                out["fps"], out["sim_speed"] = u("<ff", buf, 24)
            elif rid == RECV["EVENT_EX1"] and len(buf) >= 40:
                out["data"] = list(u("<5I", buf, 20))
        elif rid in (RECV["SIMOBJECT_DATA"], RECV["SIMOBJECT_DATA_BYTYPE"]):
            (out["request"], out["object"], out["define"], out["flags"], out["entry"], out["outof"],
             out["count"]) = u("<7I", buf, 12)
        elif rid == RECV["SYSTEM_STATE"]:
            out["request"], out["integer"], out["float"] = u("<IIf", buf, 12)
            out["string"] = _text(buf, 24, 260)
        elif rid == RECV["FLOW_EVENT"]:
            fe = u("<I", buf, 12)[0]
            out["flow"] = FLOW_EVENTS[fe] if fe < len(FLOW_EVENTS) else str(fe)
            out["flt_path"] = _text(buf, 16, 256)
        elif rid == RECV["AIRPORT_LIST"]:
            out["request"], n, out["entry"], out["outof"] = u("<IIII", buf, 12)
            out["airports"] = []
            if n:
                step = (size - 28) // n  # ident is 6 chars in the 2020 header, 9 in 2024's: the entry size says which
                ident = step - 3 - 24
                for i in range(n):
                    o = 28 + i * step
                    lat, lon, alt = u("<ddd", buf, o + ident + 3)
                    out["airports"].append({"ident": _text(buf, o, ident), "region": _text(buf, o + ident, 3),
                                            "lat": lat, "lon": lon, "alt": alt})
        elif rid == RECV["ENUMERATE_INPUT_EVENTS"]:
            out["request"], n, out["entry"], out["outof"] = u("<IIII", buf, 12)
            out["input_events"] = []
            if n:
                step = (size - 28) // n
                hash_size = 8 if step >= 64 + 8 + 4 + 1024 else 4
                for i in range(n):
                    o = 28 + i * step
                    h = u("<Q" if hash_size == 8 else "<I", buf, o + 64)[0]
                    t = u("<I", buf, o + 64 + hash_size)[0]
                    out["input_events"].append({"name": _text(buf, o, 64), "hash": h, "type": t,
                                                "nodes": _text(buf, o + 68 + hash_size, 1024)})
        elif rid == RECV["SUBSCRIBE_INPUT_EVENT"]:
            out["hash"], t = u("<QI", buf, 12)
            out["type"] = t
            if t == 1 and len(buf) >= 32:
                out["value"] = u("<d", buf, 24)[0]
            elif t == 2:
                out["value"] = _text(buf, 24, 256)
    except (struct.error, IndexError) as e:
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def data_items(buf: bytes, sizes: dict[int, tuple[str, int]], tagged: bool,
               order: list[int] | None = None) -> list[tuple[int, Any]]:
    """
    The values of a SIMOBJECT_DATA message: [(datum id, value)]. `sizes`: datum id -> (datatype, bytes). Tagged:
    (DWORD datum, value) pairs to the end; untagged: `order` (the accepted datums of the definition, in order).
    A datum the recorder never defined ends the message's reading (the rest is kept raw).
    """
    size = head(buf)[0]
    end = min(size, len(buf))
    o = 40
    out: list[tuple[int, Any]] = []
    seq = iter(order or [])
    while o < end:
        if tagged:
            if o + 4 > end:
                break
            datum = struct.unpack_from("<I", buf, o)[0]
            o += 4
        else:
            datum = next(seq, None)
            if datum is None:
                break
        spec = sizes.get(datum)
        if spec is None or o + spec[1] > end:
            break
        dt, n = spec
        if dt == "FLOAT64":
            v: Any = struct.unpack_from("<d", buf, o)[0]
        elif dt in ("XYZ", "LATLONALT"):
            v = struct.unpack_from("<ddd", buf, o)
        elif dt == "INT32":
            v = struct.unpack_from("<i", buf, o)[0]
        else:
            v = _text(buf, o, n)
        out.append((datum, v))
        o += n
    return out


# ------------------------------------------------------------------ building messages (tests, the fake sim)

def pack(rid: int, body: bytes, version: int = 6) -> bytes:
    return struct.pack("<III", 12 + len(body), version, rid) + body


def pack_data(request: int, obj: int, define: int, items: list[tuple[int, str, Any]], tagged: bool = True,
              flags: int | None = None, bytype: bool = False, entry: int = 1, outof: int = 1) -> bytes:
    """A SIMOBJECT_DATA(_BYTYPE) message: items (datum, datatype, value)."""
    body = b""
    for datum, dt, v in items:
        if tagged:
            body += struct.pack("<I", datum)
        if dt == "FLOAT64":
            body += struct.pack("<d", float(v))
        elif dt in ("XYZ", "LATLONALT"):
            body += struct.pack("<ddd", *v)
        else:
            body += str(v).encode()[:255].ljust(256, b"\0")
    f = (FLAG_CHANGED | FLAG_TAGGED if tagged else 0) if flags is None else flags
    hdr = struct.pack("<7I", request, obj, define, f, entry, outof, len(items))
    return pack(RECV["SIMOBJECT_DATA_BYTYPE" if bytype else "SIMOBJECT_DATA"], hdr + body)


def pack_event(event: int, data: int = 0, group: int = UNUSED, rid: str = "EVENT", extra: bytes = b"") -> bytes:
    return pack(RECV[rid], struct.pack("<III", group, event, data) + extra)


# ------------------------------------------------------------------ the client interface

class Client(Protocol):
    """What the recorder needs from SimConnect. Every method returns the send id of the packet (0 when unknown)."""

    def open(self, name: str) -> bool: ...
    def close(self) -> None: ...
    def messages(self, limit: int = 5000) -> list[bytes]: ...
    def wait(self, seconds: float) -> None: ...
    def add_to_definition(self, define: int, var: str, unit: str, datatype: int, datum: int) -> int: ...
    def request_data(self, request: int, define: int, obj: int, period: int, flags: int = 0,
                     interval: int = 0) -> int: ...
    def request_by_type(self, request: int, define: int, radius: int, objtype: int) -> int: ...
    def subscribe_system_event(self, event: int, name: str) -> int: ...
    def subscribe_flow_events(self) -> int: ...
    def map_event(self, event: int, name: str) -> int: ...
    def add_to_group(self, group: int, event: int) -> int: ...
    def group_priority(self, group: int, priority: int) -> int: ...
    def request_system_state(self, request: int, state: str) -> int: ...
    def request_airports(self, request: int) -> int: ...
    def enumerate_input_events(self, request: int) -> int: ...
    def subscribe_input_events(self) -> int: ...
    def has(self, feature: str) -> bool: ...


# ------------------------------------------------------------------ the player's DLL

DLL = "SimConnect.dll"
SDK_ENV = ("MSFS2024_SDK", "MSFS_SDK")


def candidates(chosen: str | Path | None = None) -> list[Path]:
    """Where a SimConnect.dll may be, in the order tried: a file (or folder) the user chose, the SDKs named by
    MSFS2024_SDK / MSFS_SDK, the SDKs' default folders, the MSFS 2020 install (which ships one). Never
    SimConnect_internal.dll (the sim's in-process library, not a client)."""
    out: list[Path] = []
    if chosen:
        p = Path(str(chosen).strip().strip('"'))
        out.append(p if p.suffix.lower() == ".dll" else p / DLL)
        out.append(p / "SimConnect SDK" / "lib" / DLL)
        out.append(p / "lib" / DLL)
    for env in SDK_ENV:
        v = os.environ.get(env)
        if v:
            out.append(Path(v.strip().strip('"')) / "SimConnect SDK" / "lib" / DLL)
    for d in ("C:\\MSFS 2024 SDK", "C:\\MSFS SDK"):
        out.append(Path(d) / "SimConnect SDK" / "lib" / DLL)
    try:
        from .app.paths import steam_libraries  # the app's Steam library finder

        for lib in steam_libraries():
            out.append(Path(lib) / "steamapps" / "common" / "MicrosoftFlightSimulator" / DLL)
    except Exception:
        pass
    return out


def find_dll(chosen: str | Path | None = None) -> Path | None:
    for p in candidates(chosen):
        try:
            if p.is_file() and p.name.lower() == DLL.lower():
                return p
        except OSError:
            continue
    return None


HOW_TO_GET = ("SimConnect.dll was not found. It comes with the free MSFS 2024 SDK: in the sim open Options > General "
              "Options > Developers and switch Developer Mode on; in the toolbar at the top choose Help and download "
              "the SDK (an .msi file), then install it. The recorder then finds it by itself (MSFS2024_SDK, or "
              "C:\\MSFS 2024 SDK\\SimConnect SDK\\lib\\SimConnect.dll). You can also choose the file yourself.")


class DllClient:
    """SimConnect through ctypes on the player's DLL (same approach as the 3DHeat Watcher's adapter)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.dll = ctypes.WinDLL(str(path))  # type: ignore[attr-defined]
        d, H, DW, P, F = self.dll, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_float
        sig = {
            "Open": [ctypes.POINTER(H), P, H, DW, H, DW],
            "Close": [H],
            "GetNextDispatch": [H, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(DW)],
            "AddToDataDefinition": [H, DW, P, P, DW, F, DW],
            "RequestDataOnSimObject": [H, DW, DW, DW, DW, DW, DW, DW, DW],
            "RequestDataOnSimObjectType": [H, DW, DW, DW, DW],
            "SubscribeToSystemEvent": [H, DW, P],
            "SubscribeToFlowEvent": [H],
            "MapClientEventToSimEvent": [H, DW, P],
            "AddClientEventToNotificationGroup": [H, DW, DW, ctypes.c_int],
            "SetNotificationGroupPriority": [H, DW, DW],
            "RequestSystemState": [H, DW, P],
            "RequestFacilitiesList": [H, DW, DW],
            "EnumerateInputEvents": [H, DW],
            "SubscribeInputEvent": [H, ctypes.c_uint64],
            "GetLastSentPacketID": [H, ctypes.POINTER(DW)],
        }
        self.fns: dict[str, Any] = {}
        for name, args in sig.items():
            f = getattr(d, f"SimConnect_{name}", None)
            if f is None:
                continue
            f.argtypes = args
            f.restype = ctypes.c_long
            self.fns[name] = f
        self.handle = ctypes.c_void_p()
        self.event = None
        if sys.platform == "win32":
            k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            k32.CreateEventW.restype = ctypes.c_void_p
            k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            self.event = k32.CreateEventW(None, False, False, None)
            self.k32 = k32

    def has(self, feature: str) -> bool:
        return feature in self.fns

    def _call(self, name: str, *args) -> int:
        f = self.fns.get(name)
        if f is None or not self.handle.value:
            return 0
        if f(self.handle, *args) != 0:
            return 0
        sid = ctypes.c_uint32()
        g = self.fns.get("GetLastSentPacketID")
        if g is not None and g(self.handle, ctypes.byref(sid)) == 0:
            return sid.value or 1
        return 1

    def open(self, name: str) -> bool:
        hr = self.fns["Open"](ctypes.byref(self.handle), name.encode("ascii"), None, 0, self.event, 0)
        if hr != 0:
            self.handle = ctypes.c_void_p()
            return False
        return True

    def close(self) -> None:
        if self.handle.value:
            try:
                self.fns["Close"](self.handle)
            except OSError:
                pass
        self.handle = ctypes.c_void_p()

    def wait(self, seconds: float) -> None:
        if self.event:
            self.k32.WaitForSingleObject(self.event, int(seconds * 1000))
        else:
            import time

            time.sleep(seconds)

    def messages(self, limit: int = 5000) -> list[bytes]:
        out: list[bytes] = []
        if not self.handle.value:
            return out
        ptr, size = ctypes.c_void_p(), ctypes.c_uint32()
        f = self.fns["GetNextDispatch"]
        while len(out) < limit:
            if f(self.handle, ctypes.byref(ptr), ctypes.byref(size)) != 0 or not ptr.value or size.value < 12:
                break
            out.append(ctypes.string_at(ptr.value, min(size.value, 1 << 24)))
        return out

    def add_to_definition(self, define, var, unit, datatype, datum):
        return self._call("AddToDataDefinition", define, var.encode(), (unit or "").encode() or None, datatype,
                          ctypes.c_float(0.0), datum)

    def request_data(self, request, define, obj, period, flags=0, interval=0):
        return self._call("RequestDataOnSimObject", request, define, obj, period, flags, 0, interval, 0)

    def request_by_type(self, request, define, radius, objtype):
        return self._call("RequestDataOnSimObjectType", request, define, min(radius, MAX_RADIUS_M), objtype)

    def subscribe_system_event(self, event, name):
        return self._call("SubscribeToSystemEvent", event, name.encode())

    def subscribe_flow_events(self):
        return self._call("SubscribeToFlowEvent")

    def map_event(self, event, name):
        return self._call("MapClientEventToSimEvent", event, name.encode())

    def add_to_group(self, group, event):
        return self._call("AddClientEventToNotificationGroup", group, event, 0)  # never maskable

    def group_priority(self, group, priority):
        return self._call("SetNotificationGroupPriority", group, priority)

    def request_system_state(self, request, state):
        return self._call("RequestSystemState", request, state.encode())

    def request_airports(self, request):
        return self._call("RequestFacilitiesList", FACILITY_LIST_AIRPORT, request)

    def enumerate_input_events(self, request):
        return self._call("EnumerateInputEvents", request)

    def subscribe_input_events(self):
        return self._call("SubscribeInputEvent", ctypes.c_uint64(0))  # 0 = every input event
