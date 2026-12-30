"""The recorder against the fake sim (synthetic messages only), the capture, the converter and the inventory."""

from __future__ import annotations

import json
import re
import struct
import zipfile
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from heat3d_ext_msfs import capture, config, inventory
from heat3d_ext_msfs import simconnect as sc
from heat3d_ext_msfs.convert import convert
from heat3d_ext_msfs.fake import FakeHub, FakeSim
from heat3d_ext_msfs.recorder import Recorder

T0 = 1_766_400_000.0  # 2025-12-22


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


def fly(sim: FakeSim, rec: Recorder, clock: Clock, frames: int, step=None):
    for i in range(frames):
        if step:
            step(i)
        sim.frame_event(30.0)
        sim.frame()
        rec.poll()
        clock.t += 1 / 30


def user_at(lat, lon, alt, ground, **more):
    return {"PLANE LATITUDE": lat, "PLANE LONGITUDE": lon, "PLANE ALTITUDE": alt, "PLANE HEADING DEGREES TRUE": 90.0,
            "PLANE PITCH DEGREES": -5.0, "PLANE BANK DEGREES": 10.0, "SIM ON GROUND": 1.0 if ground else 0.0,
            "AIRSPEED INDICATED": 0.0 if ground else 50.0, **more}


@pytest.fixture()
def flight(tmp_path):
    clock = Clock()
    plan = tmp_path / "plan.pln"
    plan.write_text("<FlightPlan.FlightPlan><FPType>VFR</FPType><DepartureID>EDDS</DepartureID></FlightPlan.FlightPlan>")
    sim = FakeSim(refuse={"ENG FAILED"}, refuse_units={("GPS GROUND SPEED", "m/s")},
                  states={"FlightPlan": str(plan), "FlightLoaded": "flights\\career\\job.flt", "Sim": "",
                          "AircraftLoaded": "", "DialogMode": ""},
                  airports=[("EDDS", 48.69, 9.22), ("EDTY", 49.1, 9.8)])
    sim.add_object(7, "AIRCRAFT", user_at(48.70, 9.25, 400, True), announce=False)  # there before we connect
    sim.set(7, {"TITLE": "Airliner", "AI TRAFFIC STATE": "sleep", "ATC AIRLINE": "Fly", "ATC FLIGHT NUMBER": "12"})
    finished: list[Path] = []
    rec = Recorder(lambda: sim, {"own_full": "frame", "ai_full": "frame", "ai_core": "frame", "rescan_s": 1.0},
                   captures=tmp_path / "caps", on_flight_end=finished.append, clock=clock, log=lambda s: None)
    assert rec.connect()
    sim.set(1, user_at(48.69, 9.22, 380, True, **{"TITLE": "Trainer", "ATC ID": "D-EABC", "CATEGORY": "Airplane"}))

    def step(i):
        if i == 10:
            sim.add_object(9, "BOAT", {"PLANE LATITUDE": 48.6, "PLANE LONGITUDE": 9.1})
        if i == 20:
            sim.set(1, user_at(48.70, 9.23, 420, False))
            sim.key("GEAR_TOGGLE", 0)
            sim.input_event(77, 1.0)
        if i == 30:
            sim.set(1, {"PARTIAL PANEL AIRSPEED": 1.0})
            sim.set(7, {"AI TRAFFIC STATE": "taxi_out"})
        if i == 40:
            sim.set(1, user_at(48.71, 9.24, 381, True, **{"PLANE TOUCHDOWN NORMAL VELOCITY": -1.5,
                                                         "PLANE TOUCHDOWN PITCH DEGREES": -3.0}))
        if i == 45:
            sim.remove_object(9)
        if i == 50:
            sim.fire("Crashed")
        if i == 55:
            sim.flow_event("FLIGHT_END")

    fly(sim, rec, clock, 60, step)
    return sim, rec, finished, tmp_path


def test_read_only_calls_only():
    """The DLL client binds no call that changes the sim (the user's first rule)."""
    src = Path(sc.__file__).read_text(encoding="utf-8")
    body = src[src.index("sig = {"):src.index("self.fns: dict")]
    bound = set(re.findall(r'"(\w+)": \[', body))
    allowed = {"Open", "Close", "GetNextDispatch", "AddToDataDefinition", "RequestDataOnSimObject",
               "RequestDataOnSimObjectType", "SubscribeToSystemEvent", "SubscribeToFlowEvent", "MapClientEventToSimEvent",
               "AddClientEventToNotificationGroup", "SetNotificationGroupPriority", "RequestSystemState",
               "RequestFacilitiesList", "EnumerateInputEvents", "SubscribeInputEvent", "GetLastSentPacketID"}
    assert bound == allowed
    # key events: never maskable (bMaskable 0), so nothing is held back from the sim
    assert re.search(r'"AddClientEventToNotificationGroup", group, event, 0\)', src)
    calls = set(re.findall(r'_call\("(\w+)"', src))
    assert calls <= allowed
    assert ALLOWED_CALLS == allowed


#: Every SimConnect call the recorder may make: data reads, subscriptions, notifications. Nothing that writes to
#: the sim, claims input, shows menus/text, creates AI, freezes objects or changes the sim's state.
ALLOWED_CALLS = {"Open", "Close", "GetNextDispatch", "AddToDataDefinition", "RequestDataOnSimObject",
                 "RequestDataOnSimObjectType", "SubscribeToSystemEvent", "SubscribeToFlowEvent",
                 "MapClientEventToSimEvent", "AddClientEventToNotificationGroup", "SetNotificationGroupPriority",
                 "RequestSystemState", "RequestFacilitiesList", "EnumerateInputEvents", "SubscribeInputEvent",
                 "GetLastSentPacketID"}


def _code_words(pkg: Path) -> list[str]:
    """Every name, attribute and string constant in the package's code (docstrings left out: they may name what
    the recorder does not do)."""
    import ast

    words = []
    for f in sorted(pkg.rglob("*.py")):
        tree = ast.parse(f.read_text(encoding="utf-8"))
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.body
                and isinstance(n.body[0], ast.Expr) and isinstance(getattr(n.body[0], "value", None), ast.Constant)}
        for n in ast.walk(tree):
            if isinstance(n, ast.Name):
                words.append(n.id)
            elif isinstance(n, ast.Attribute):
                words.append(n.attr)
            elif isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs:
                words.append(n.value)
    return words


def test_one_more_client_beside_others():
    """Tacview and any other add-on keep working: we open as a plain local client with our own name (config index
    0, no SimConnect.cfg/.xml, no port), and never take an event from another client."""
    pkg = Path(sc.__file__).parent
    src = "\n".join(f.read_text(encoding="utf-8") for f in sorted(pkg.glob("*.py")))
    code = _code_words(pkg)
    assert '"Open"](ctypes.byref(self.handle), name.encode("ascii"), None, 0, self.event, 0)' in src
    assert not [w for w in code if "SimConnect.cfg" in w or "SimConnect.xml" in w]
    for word in ("GROUP_PRIORITY_HIGHEST", "GROUP_PRIORITY_STANDARD",
                 "GROUP_PRIORITY_DEFAULT", "SetDataOnSimObject", "TransmitClientEvent", "MapInputEventToClientEvent",
                 "SetInputGroupState", "RequestReservedKey", "MenuAdd", "SimConnect_Text", "AICreate", "AIRemove",
                 "AIRelease", "AISetAircraftFlightPlan", "SetSystemState", "FlightLoad", "FlightSave", "FlightPlanLoad",
                 "SetClientData", "CreateClientData", "SetInputEvent", "CameraSetRelative6DOF", "Freeze", "FREEZE"):
        assert word not in code, word
    assert "GROUP_PRIORITY_LOWEST = 4000000000" in src


def _tee(client):
    seen = []
    take = client.messages

    def messages(limit=5000):
        out = take(limit)
        seen.extend(sc.decode(m) for m in out)
        return out

    client.messages = messages
    return seen


def test_two_recorders_beside_a_tacview_like_client(tmp_path):
    """Our recorder twice plus a Tacview-like client on one sim: all open at once, all get their data and events,
    our calls stay on the allowed list, our groups are non-maskable at the lowest priority."""
    hub = FakeHub()
    tacview = hub.client()
    assert tacview.open("Tacview")
    tacview.subscribe_system_event(1, "Frame")
    tacview.add_to_definition(1, "PLANE LATITUDE", "degrees", sc.DATATYPES["FLOAT64"], 0)
    tacview.request_data(1, 1, sc.OBJECT_ID_USER, sc.PERIOD_SIM_FRAME)
    tacview.map_event(5, "GEAR_TOGGLE")
    tacview.add_to_group(3, 5)
    tacview.group_priority(3, 1900000000)  # SIMCONNECT_GROUP_PRIORITY_STANDARD
    tv_seen = _tee(tacview)
    clock = Clock()
    finished: list[Path] = []
    ours = [hub.client(), hub.client()]
    seen = [_tee(c) for c in ours]
    recs = [Recorder(lambda c=c: c, {}, captures=tmp_path / "caps", on_flight_end=finished.append, clock=clock,
                     log=lambda s: None) for i, c in enumerate(ours)]
    assert all(r.connect() for r in recs)
    assert all(c.opened for c in hub.clients) and ours[0].name == ours[1].name == "3DHeat MSFS recorder"
    hub.set(1, user_at(48.69, 9.22, 380, True))
    frames = 40
    for i in range(frames):
        if i == 10:
            hub.add_object(9, "BOAT", {"PLANE LATITUDE": 48.6, "PLANE LONGITUDE": 9.1})
            hub.key("GEAR_TOGGLE", 0)
        hub.set(1, {"PLANE LATITUDE": 48.69 + i * 1e-4})
        hub.frame_event(30.0)
        hub.frame()
        tacview.messages()
        for r in recs:
            r.poll()
        clock.t += 1 / 30
    hub.flow_event("FLIGHT_END")
    for r in recs:
        r.poll()
    # Tacview: every frame's data, every Frame event and its key event, untouched by us
    assert sum(m["kind"] == "simobject_data" for m in tv_seen) == frames
    assert sum(m["kind"] == "event_frame" for m in tv_seen) == frames
    assert [m["event"] for m in tv_seen if m["kind"] == "event"] == [5]
    assert hub.masked == []
    for c, got in zip(ours, seen):
        assert set(c.calls) <= ALLOWED_CALLS
        assert c.priorities and set(c.priorities.values()) == {sc.GROUP_PRIORITY_LOWEST}
        assert c.maskable and not any(c.maskable.values())
        gear = c.client_events["GEAR_TOGGLE"]
        assert [m for m in got if m["kind"] == "event" and m["event"] == gear]
        assert any(m["kind"] == "event_object_addremove" for m in got)
    assert len(finished) == 2
    paths = [convert(f, tmp_path / "out", log=lambda s: None) for f in finished]
    assert all(p is not None and p.suffix == ".3dheat" for p in paths) and paths[0] != paths[1]


def test_a_masking_client_keeps_its_events(tmp_path):
    """A client that masks a key event at a higher priority gets it first and keeps it; ours, at the lowest
    priority and never maskable, comes last and never takes an event away from anyone."""
    hub = FakeHub()
    other = hub.client()
    other.open("Some add-on")
    other.map_event(5, "GEAR_TOGGLE")
    other.add_to_group(3, 5, maskable=True)
    other.group_priority(3, 10000000)  # SIMCONNECT_GROUP_PRIORITY_HIGHEST_MASKABLE
    other_seen = _tee(other)
    ours = hub.client()
    seen = _tee(ours)
    rec = Recorder(lambda: ours, {}, captures=tmp_path / "caps", clock=Clock(), log=lambda s: None)
    assert rec.connect()
    hub.key("GEAR_TOGGLE", 0)
    other.messages()
    rec.poll()
    assert [m["event"] for m in other_seen if m["kind"] == "event"] == [5]
    gear = ours.client_events["GEAR_TOGGLE"]
    assert not [m for m in seen if m["kind"] == "event" and m["event"] == gear]
    assert hub.masked == [("GEAR_TOGGLE", "Some add-on")]


def test_inventory_is_complete_and_valid():
    inv = inventory.load()
    c = inv["counts"]
    assert c["simvars"] > 1500 and c["key_events"] > 2000 and c["system_events"] >= 30 and c["flow_events"] >= 16
    names = {v["name"] for v in inv["simvars"]}
    for n in ("AI TRAFFIC STATE", "CRASH FLAG", "PLANE TOUCHDOWN NORMAL VELOCITY", "LIGHT ON STATES",
              "TRANSPONDER CODE", "AMBIENT WIND VELOCITY", "PARTIAL PANEL AIRSPEED", "GENERAL ENG RPM"):
        assert n in names, n
    for v in inv["simvars"]:
        assert v["datatype"] in (None, "FLOAT64", "STRING256", "XYZ", "LATLONALT")
        if v["si_unit"]:
            assert v["si_unit"] in inv["units"], v
    items = inventory.expand(inv, inventory.ranges_for({}, False))
    vars_ = {i.var for i in items}
    assert "GENERAL ENG RPM:1" in vars_ and "GENERAL ENG RPM:4" in vars_ and "GENERAL ENG RPM:5" not in vars_
    assert not any(i.name in inventory.CORE_NAMES for i in items)
    ai = inventory.expand(inv, inventory.ranges_for({}, True), True, False)
    assert "GENERAL ENG RPM:3" not in {i.var for i in ai} and len(ai) < len(items)
    other = inventory.expand(inv, inventory.ranges_for({}, True), False, False)
    assert not any(i.category in inventory.AIRCRAFT_ONLY for i in other)


def test_rates():
    assert config.period("frame", 60) == (sc.PERIOD_SIM_FRAME, 0, 60)
    assert config.period("1", 60)[:2] == (sc.PERIOD_SECOND, 0)
    p, n, hz = config.period("10", 60)
    assert (p, n) == (sc.PERIOD_SIM_FRAME, 5) and hz == 10
    assert config.valid_rate("frame") == "frame" and config.valid_rate("20") == "20"
    with pytest.raises(ValueError):
        config.valid_rate("0.5")


def test_decode_layouts():
    m = sc.decode(sc.pack_event(5, 42, rid="EVENT_OBJECT_ADDREMOVE", extra=struct.pack("<I", 4)))
    assert m["kind"] == "event_object_addremove" and m["data"] == 42 and m["objtype"] == "BOAT"
    m = sc.decode(sc.pack_event(3, 0, rid="EVENT_FRAME", extra=struct.pack("<ff", 45.5, 1.0)))
    assert m["fps"] == 45.5
    for ident_len in (6, 9):  # 2020 header and 2024 header
        body = struct.pack("<IIII", 60, 2, 0, 1)
        for ident in ("EDDS", "KSEA"):
            body += ident.encode().ljust(ident_len, b"\0") + b"ED\0" + struct.pack("<ddd", 1.0, 2.0, 3.0)
        m = sc.decode(sc.pack(sc.RECV["AIRPORT_LIST"], body))
        assert [a["ident"] for a in m["airports"]] == ["EDDS", "KSEA"] and m["airports"][1]["alt"] == 3.0
    m = sc.decode(sc.pack(sc.RECV["FLOW_EVENT"], struct.pack("<I", 16) + b"x.flt".ljust(256, b"\0")))
    assert m["flow"] == "PLANE_CRASH" and m["flt_path"] == "x.flt"
    raw = sc.pack_data(1, 7, 1, [(3, "FLOAT64", 1.5), (4, "STRING256", "abc"), (5, "XYZ", (1, 2, 3))])
    sizes = {3: ("FLOAT64", 8), 4: ("STRING256", 256), 5: ("XYZ", 24)}
    assert sc.data_items(raw, sizes, True) == [(3, 1.5), (4, "abc"), (5, (1.0, 2.0, 3.0))]
    raw = sc.pack_data(1, 7, 1, [(3, "FLOAT64", 1.5), (5, "XYZ", (1, 2, 3))], tagged=False)
    assert sc.data_items(raw, sizes, False, [3, 5]) == [(3, 1.5), (5, (1.0, 2.0, 3.0))]


def test_capture_survives_a_cut(tmp_path):
    w = capture.Writer(tmp_path / "c")
    assert capture.is_live(tmp_path / "c")
    w.journal(1.0, {"j": "x"})
    w.message(2.0, b"\x10\0\0\0" + b"\0" * 12)
    w.flush()
    f = next((tmp_path / "c").glob("cap-*.bin"))
    w._lock.close()
    data = f.read_bytes()
    f.write_bytes(data + data[:20])  # a record cut short, as a crash leaves it
    got = list(capture.records(tmp_path / "c"))
    assert [k for k, _t, _d in got] == ["J", "M"]


def test_recorder_asks_everything(flight):
    sim, rec, finished, _ = flight
    asked = {var for d in sim.defs.values() for _datum, var, _dt in d}
    assert "AI TRAFFIC STATE" in asked and "GENERAL ENG RPM:4" in asked and "PLANE LATITUDE" in asked
    assert len(sim.client_events) > 2000 and "Frame" in sim.events and "ObjectAdded" in sim.events
    assert "4sec" not in sim.events and sim.flow
    assert all(sim.groups.values())
    # the AI aircraft there before connecting was found by the scan, the boat by its ObjectAdded
    assert 7 in rec.objects and rec.objects[7].cause == "scan" and rec.objects[9].gone
    # a refused unit is asked again with the doc's unit
    retried = [d for d in rec.datums.values() if d.var == "GPS GROUND SPEED" and d.define in rec.defines["user"]]
    assert [d.attempt for d in retried] == [0, 1] and retried[0].rejected == "NAME_UNRECOGNIZED"
    assert len(finished) == 1 and (finished[0] / "done").exists()
    assert json.loads((finished[0] / "done").read_text())["why"] == "flight end"


def test_convert_writes_the_flight(flight):
    sim, rec, finished, tmp = flight
    out = tmp / "out"
    path = convert(finished[0], out, log=lambda s: None)
    assert path is not None and path.suffix == ".3dheat"
    assert path.parent.name == "EDDS" and path.parent.parent.name == "msfs"
    assert re.match(r"EDDS_Career_unknown-type_20\d\d-\d\d-\d\d-", path.name)
    z = zipfile.ZipFile(path)
    names = z.namelist()
    assert names[0] == "manifest.json"
    man = json.loads(z.read("manifest.json"))
    roles = {m["role"] for m in man["members"]}
    assert {"table", "match", "props", "events", "units", "packets", "raw"} <= roles
    work = tmp / "x"
    z.extractall(work)
    stem = path.name[:-len(".3dheat")]
    t = pq.read_table(work / f"{stem}.parquet")
    meta = t.schema.metadata
    hint = json.loads(meta[b"heat3d"])
    verdict = json.loads(meta[b"heat3d_check"])  # is the recording whole?
    assert verdict["game"] == "msfs" and {c["id"]: c["ok"] for c in verdict["checks"]}["people"] is True
    assert hint["geo"] == {"lat0": 49.0, "lon0": 9.0, "projection": "tangent-plane", "east": "X", "north": "Y",
                           "up": "Altitude"}
    rows = t.to_pylist()
    events = {(r["Object"], r["Event"]) for r in rows if r["Event"]}
    assert ("1", "spawn") in events and ("1", "takeoff") in events and ("1", "landing") in events
    assert ("1", "touchdown") in events and ("1", "crash") in events and ("1", "damage") in events
    assert ("7", "spawn") in events and ("7", "state") in events and ("9", "despawn") in events
    user = [r for r in rows if r["Object"] == "1"]
    assert user[0]["Name"] == "Trainer" and user[0]["Type"] == "Air+FixedWing" and user[0]["Pitch"] == 5.0
    assert user[-1]["Health"] == 0.0 and user[-1]["TouchdownVelocity"] == -1.5
    assert any(r["FailureList"] == "PARTIAL PANEL AIRSPEED" for r in user)
    ai = [r for r in rows if r["Object"] == "7"]
    assert ai[-1]["AITrafficState"] == "taxi_out" and ai[-1]["Pilot"] == "Fly 12"
    boat = [r for r in rows if r["Object"] == "9"]
    assert boat[0]["Type"] == "Sea+Watercraft"
    props = pq.read_table(work / f"{stem}.props.parquet").to_pylist()
    assert any(p["Var"] == "PARTIAL PANEL AIRSPEED" and p["Value"] == 1.0 for p in props)
    assert any(p["Object"] == "sim" and p["Var"] == "FRAME RATE" for p in props)
    ev = pq.read_table(work / f"{stem}.events.parquet").to_pylist()
    kinds = {(e["Event"], e["Name"]) for e in ev}
    assert ("key", "GEAR_TOGGLE") in kinds and ("input", "LANDING_LIGHT_SWITCH") in kinds
    assert ("state", "AI TRAFFIC STATE") in kinds and ("flow", "FLIGHT_END") in kinds
    assert ("system", "Crashed") in kinds and ("failure", "PARTIAL PANEL AIRSPEED") in kinds
    assert ("exception", "NAME_UNRECOGNIZED") in kinds
    units = {u["Object"]: u for u in pq.read_table(work / f"{stem}.units.parquet").to_pylist()}
    assert units["9"]["Despawn"] == "removed" and units["7"]["Spawn"] == "scan" and units["1"]["IsUser"]
    doc = json.loads((work / f"{stem}.match.json").read_text(encoding="utf-8"))
    assert doc["format"] == "heat3d-sim-recording" and doc["map"] == "EDDS" and doc["mode"] == "Career"
    assert doc["origin"]["lat0"] == 49.0 and doc["aircraft"] == "Trainer"
    assert any(r["var"] == "ENG FAILED:1" for r in doc["coverage"]["refused"])
    assert doc["coverage"]["not_asked"] and "200 km" in doc["coverage"]["limits"]
    assert doc["cost"]["samples"] and doc["rates"]["own_core"] == "frame"
    pk = pq.read_table(work / f"{stem}.packets.parquet")
    assert pk.num_rows > 100 and "SIMOBJECT_DATA" in set(pk.column("Kind").to_pylist())


def test_killed_recorder_capture_converts(tmp_path):
    """A recorder killed mid-flight leaves a capture without `done`; once nobody holds it, it converts."""
    clock = Clock()
    sim = FakeSim()
    rec = Recorder(lambda: sim, {}, captures=tmp_path / "caps", clock=clock, log=lambda s: None)
    rec.connect()
    sim.set(1, user_at(-33.9, 151.2, 10, True))
    fly(sim, rec, clock, 5)
    folder = rec.cap.folder
    rec.cap.flush()
    assert not capture.finished(folder)
    rec.cap._lock.close()  # what the OS does when the process dies
    rec.cap.f.close()
    assert capture.finished(folder) and not (folder / "done").exists()
    path = convert(folder, tmp_path / "out", log=lambda s: None)
    assert path is not None and path.parent.name == "S34E151"


def test_menu_only_capture_is_dropped(tmp_path):
    clock = Clock()
    sim = FakeSim()
    rec = Recorder(lambda: sim, {}, captures=tmp_path / "caps", clock=clock, log=lambda s: None)
    rec.connect()
    rec.poll()
    folder = rec.end_flight("test")
    assert convert(folder, tmp_path / "out", log=lambda s: None) is None and not folder.exists()


def test_app_model_headless():
    """The app's checks and every task's command line, without a window (none may open while a game runs)."""
    from heat3d_ext_msfs.app.gui import Model
    from heat3d_ext_msfs.standalone_spec import SPEC

    m = Model(SPEC)
    assert any(c.id == "simconnect" for c in m.checks) and SPEC.tray
    argv = {t.id: t.argv({i.key: "x" for i in t.inputs}, m.levels) for t in SPEC.tasks}
    assert argv["rec-record"][:2] == ["heat3d-msfs", "record"] and "--ai-full" in argv["rec-record"]
    assert next(t for t in SPEC.tasks if t.id == "rec-record").kind == "live"
    rates = next(i for i in SPEC.tasks[0].inputs if i.key == "own_core")
    assert rates.kind == "choice" and ("1", "once a second") in rates.choices
    from heat3d_ext_msfs import cli

    assert cli.main(["inventory", "--json"]) == 0


def test_block_refused_whole_is_split_down_to_the_bad_value(tmp_path):
    clock = Clock()
    sim = FakeSim(refuse_blocks_with={"AUTOPILOT MASTER"})
    rec = Recorder(lambda: sim, {"own_full": "frame", "values_per_block": 64}, captures=tmp_path / "caps", clock=clock,
                   log=lambda s: None)
    rec.connect()
    sim.set(1, user_at(10.0, 20.0, 5, True, **{"AUTOPILOT MASTER": 1.0, "TITLE": "X"}))
    for _ in range(12):
        fly(sim, rec, clock, 3)
    bad = [d for d in rec.datums.values() if d.var == "AUTOPILOT MASTER" and d.define in rec.defines["user"] + [0]]
    rejected = [d for d in rec.datums.values() if d.var == "AUTOPILOT MASTER" and d.rejected == "block refused"]
    assert rejected and not bad
    # every other value of the refused block is still asked for and served
    served = {var for q in sim.requests.values() if q["obj"] == 0 for _d, var, _t in sim.defs.get(q["define"], [])}
    assert "TITLE" in served and "AUTOPILOT MASTER" not in served
