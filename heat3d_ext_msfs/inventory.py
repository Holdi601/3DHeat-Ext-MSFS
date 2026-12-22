"""
The SimVar inventory (`data/inventory.json`, built by tools/build_inventory.py from the SDK documentation) and what
the recorder asks for from it.

    inv = load()
    items = expand(inv, ranges, objtype)   # every (SimVar, index) to ask for an object of that type, in order
    core = CORE                            # the position/attitude/speed block every table row is made of

Generic on purpose: a SimVar the docs add appears in the next inventory and is recorded without a code change; an
index kind the recorder does not know gets the `other` range.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data" / "inventory.json"

#: Bytes of one value of each datatype the recorder asks with (SimConnect.h, #pragma pack 1).
SIZES = {"FLOAT64": 8, "STRING256": 256, "XYZ": 24, "LATLONALT": 24, "INT32": 4}

#: Index ranges per kind (first, last), the same for every aircraft; `config.json` may change them. Engines go to 16
#: in the docs; most aircraft have 1-4, so 1-4 is the default (raise `engine` for six or eight engines).
INDEX_RANGES: dict[str, tuple[int, int]] = {
    "engine": (1, 4), "nav": (1, 4), "com": (1, 3), "adf": (1, 2), "tacan": (1, 2), "transponder": (1, 2),
    "altimeter": (1, 2), "camera": (0, 1), "gear": (0, 3), "contact_point": (0, 15), "circuit": (1, 32),
    "bus": (1, 16), "battery": (1, 4), "generator": (1, 4), "relay": (1, 8), "external_power": (1, 2),
    "line": (1, 16), "valve": (1, 8), "pump": (1, 8), "tank": (1, 16), "pack": (1, 4), "station": (1, 16),
    "sling": (1, 2), "door": (1, 8), "scoop": (1, 2), "area": (1, 4), "selector": (1, 4), "wing": (1, 2),
    "actuator": (1, 4), "ptu": (1, 2), "reservoir": (1, 4), "fan": (1, 4), "burner": (1, 4), "accumulator": (1, 4),
    "ambient_light": (1, 8), "gas_compartment": (1, 8), "ra": (1, 1), "other": (1, 4),
}
#: AI objects: the same kinds, at most this many indexes each (their systems are simplified; config may raise it).
AI_INDEX_CAP = 2

#: Categories that make sense only for aircraft (skipped for boats, ground vehicles, animals, the avatar).
AIRCRAFT_ONLY = ("aircraft-autopilot-and-assistant", "aircraft-brake-and-landing-gear", "aircraft-control",
                 "aircraft-electrics", "aircraft-engine", "aircraft-fuel", "aircraft-radio-navigation",
                 "aircraft-system", "helicopter", "balloon-and-airship")


@dataclass(frozen=True)
class Item:
    """One value to ask for: `name` with its index (None: none), the unit to ask in, the datatype."""
    name: str
    index: int | None
    unit: str
    datatype: str
    category: str = ""
    #: The doc's own unit (the first fall-back when the sim refuses `unit`), then "number".
    doc_unit: str = ""

    @property
    def var(self) -> str:
        return self.name if self.index is None else f"{self.name}:{self.index}"


#: (SimVar, unit, the table's column) - the block each table row is made of. Tacview's property names where it has one.
CORE: tuple[tuple[str, str, str], ...] = (
    ("PLANE LATITUDE", "degrees", "Latitude"),
    ("PLANE LONGITUDE", "degrees", "Longitude"),
    ("PLANE ALTITUDE", "meters", "Altitude"),
    ("PLANE ALT ABOVE GROUND", "meters", "AGL"),
    ("PLANE HEADING DEGREES TRUE", "degrees", "Heading"),
    ("PLANE PITCH DEGREES", "degrees", "SimPitch"),
    ("PLANE BANK DEGREES", "degrees", "SimBank"),
    ("PLANE HEADING DEGREES MAGNETIC", "degrees", "HeadingMagnetic"),
    ("AIRSPEED INDICATED", "m/s", "IAS"),
    ("AIRSPEED TRUE", "m/s", "TAS"),
    ("AIRSPEED MACH", "mach", "Mach"),
    ("GROUND VELOCITY", "m/s", "GroundSpeed"),
    ("VERTICAL SPEED", "m/s", "VerticalSpeed"),
    ("INCIDENCE ALPHA", "degrees", "AOA"),
    ("INCIDENCE BETA", "degrees", "AOS"),
    ("G FORCE", "gforce", "VerticalGForce"),
    ("SIM ON GROUND", "bool", "OnGround"),
    ("VELOCITY WORLD X", "m/s", "VelocityWorldX"),
    ("VELOCITY WORLD Y", "m/s", "VelocityWorldY"),
    ("VELOCITY WORLD Z", "m/s", "VelocityWorldZ"),
    ("VELOCITY BODY X", "m/s", "VelocityBodyX"),
    ("VELOCITY BODY Y", "m/s", "VelocityBodyY"),
    ("VELOCITY BODY Z", "m/s", "VelocityBodyZ"),
    ("ACCELERATION BODY X", "meters per second squared", "AccelerationBodyX"),
    ("ACCELERATION BODY Y", "meters per second squared", "AccelerationBodyY"),
    ("ACCELERATION BODY Z", "meters per second squared", "AccelerationBodyZ"),
    ("ROTATION VELOCITY BODY X", "degrees per second", "RotationBodyX"),
    ("ROTATION VELOCITY BODY Y", "degrees per second", "RotationBodyY"),
    ("ROTATION VELOCITY BODY Z", "degrees per second", "RotationBodyZ"),
)
CORE_NAMES = {c[0] for c in CORE}


@lru_cache(maxsize=4)
def load(path: str | None = None) -> dict:
    return json.loads(Path(path or DATA).read_text(encoding="utf-8"))


def ranges_for(config: dict | None, ai: bool) -> dict[str, tuple[int, int]]:
    r = dict(INDEX_RANGES)
    for k, v in ((config or {}).get("index_ranges") or {}).items():
        if isinstance(v, (list, tuple)) and len(v) == 2:
            r[k] = (int(v[0]), int(v[1]))
    if ai:
        cap = int((config or {}).get("ai_index_cap", AI_INDEX_CAP))
        r = {k: (a, min(b, a + cap - 1)) for k, (a, b) in r.items()}
    return r


def skipped(v: dict) -> str | None:
    """Why a SimVar of the inventory is never asked for (None: it is)."""
    if v.get("datatype") is None:
        return f"struct with no SimConnect datatype ({v.get('unit')})"
    if v.get("index_kind") and not v.get("index_numeric"):
        return f"indexed by name only ({v.get('index')}): the names are aircraft-specific and not listed by SimConnect"
    return None


def expand(inv: dict, ranges: dict[str, tuple[int, int]], aircraft: bool = True, user: bool = True) -> list[Item]:
    """Every (SimVar, index) to ask for: the inventory's SimVars (indexed ones over their kind's range), plus the
    environment variables and the SimVar index's names without a table for the user's object. Core SimVars are left
    out (they are asked in the core block)."""
    out: list[Item] = []
    rows = list(inv["simvars"])
    if user:
        rows += inv.get("environment", [])
        rows += [{"name": n, "category": "index-only", "index_kind": None, "index_numeric": False, "kind": "unknown",
                  "unit": "number", "si_unit": None, "datatype": "FLOAT64"} for n in inv.get("index_only", [])]
    for v in rows:
        if v["name"] in CORE_NAMES or skipped(v):
            continue
        if not aircraft and v.get("category") in AIRCRAFT_ONLY:
            continue
        dt = v["datatype"]
        doc = v.get("unit") or "number"
        unit = "" if dt == "STRING256" else (v.get("si_unit") or (doc if v.get("kind") == "number" else "number"))
        if dt in ("XYZ", "LATLONALT"):
            unit = doc
        kind = v.get("index_kind")
        if kind:
            a, b = ranges.get(kind, ranges.get("other", (1, 4)))
            for i in range(a, b + 1):
                out.append(Item(v["name"], i, unit, dt, v.get("category", ""), doc))
        else:
            out.append(Item(v["name"], None, unit, dt, v.get("category", ""), doc))
    return out


def chunks(items: list[Item], size: int = 200) -> list[list[Item]]:
    return [items[i:i + size] for i in range(0, len(items), size)]


#: State columns of the table (latest value on every row) and the SimVars they come from; every change is also an event.
STATE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("AITrafficState", "AI TRAFFIC STATE"), ("AITrafficFrom", "AI TRAFFIC FROMAIRPORT"),
    ("AITrafficTo", "AI TRAFFIC TOAIRPORT"), ("AITrafficCurrentAirport", "AI TRAFFIC CURRENT AIRPORT"),
    ("AITrafficRunway", "AI TRAFFIC ASSIGNED RUNWAY"), ("AITrafficParking", "AI TRAFFIC ASSIGNED PARKING"),
    ("AITrafficIFR", "AI TRAFFIC ISIFR"), ("AITrafficETA", "AI TRAFFIC ETA"), ("AITrafficETD", "AI TRAFFIC ETD"),
    ("ATCId", "ATC ID"), ("ATCAirline", "ATC AIRLINE"), ("ATCFlightNumber", "ATC FLIGHT NUMBER"),
    ("ATCType", "ATC TYPE"), ("ATCModel", "ATC MODEL"), ("ATCHeavy", "ATC HEAVY"),
    ("ATCClearedTaxi", "ATC CLEARED TAXI"), ("ATCClearedTakeoff", "ATC CLEARED TAKEOFF"),
    ("ATCClearedLanding", "ATC CLEARED LANDING"), ("ATCClearedIFR", "ATC CLEARED IFR"),
    ("ATCRunwayTakeoff", "ATC DESIGNATED RUNWAY TAKEOFF"), ("ATCRunwayLanding", "ATC DESIGNATED RUNWAY LANDING"),
    ("ATCGateDeparture", "ATC DESIGNATED GATE DEPARTURE"), ("ATCGateArrival", "ATC DESIGNATED GATE ARRIVAL"),
    ("Category", "CATEGORY"), ("IsUserSim", "IS USER SIM"), ("Livery", "LIVERY NAME"),
    ("LightStates", "LIGHT ON STATES"), ("Transponder", "TRANSPONDER CODE:1"),
    ("TransponderState", "TRANSPONDER STATE:1"), ("LandingGear", "GEAR HANDLE POSITION"),
    ("GearExtended", "GEAR TOTAL PCT EXTENDED"), ("Flaps", "FLAPS HANDLE PERCENT"),
    ("FlapsIndex", "FLAPS HANDLE INDEX"), ("AirBrakes", "SPOILERS HANDLE POSITION"),
    ("Tailhook", "TAILHOOK POSITION"), ("ParkingBrake", "BRAKE PARKING POSITION"),
    ("Autopilot", "AUTOPILOT MASTER"), ("Throttle", "GENERAL ENG THROTTLE LEVER POSITION:1"),
    ("EngineRPM", "GENERAL ENG RPM:1"), ("Engine1Running", "GENERAL ENG COMBUSTION:1"),
    ("Engine2Running", "GENERAL ENG COMBUSTION:2"), ("Engine3Running", "GENERAL ENG COMBUSTION:3"),
    ("Engine4Running", "GENERAL ENG COMBUSTION:4"), ("FuelWeight", "FUEL TOTAL QUANTITY WEIGHT"),
    ("TotalWeight", "TOTAL WEIGHT"), ("QNH", "SEA LEVEL PRESSURE"), ("WindSpeed", "AMBIENT WIND VELOCITY"),
    ("WindDirection", "AMBIENT WIND DIRECTION"), ("Temperature", "AMBIENT TEMPERATURE"),
    ("Visibility", "AMBIENT VISIBILITY"), ("Precipitation", "AMBIENT PRECIP STATE"),
    ("InCloud", "AMBIENT IN CLOUD"), ("CrashFlag", "CRASH FLAG"), ("CrashSequence", "CRASH SEQUENCE"),
    ("SlewActive", "IS SLEW ACTIVE"), ("CameraState", "CAMERA STATE"), ("SimRate", "SIMULATION RATE"),
)
#: Units of the state columns where the recorder converts (percent over 100 stays 0-1; Tacview wants 0-1 too).
PERCENT_COLUMNS = {"Throttle"}


def is_failure(name: str) -> bool:
    """A health SimVar: failures, partial panel, damage, crash, wear and tear."""
    n = name.upper()
    return any(w in n for w in ("FAIL", "PARTIAL PANEL", "DAMAGE", "CRASH", "WEAR AND TEAR", "BLOWN", "BURST",
                                "OVERSTRESS", "STRESS", "ON FIRE", "FIRE BOTTLE"))


def is_state(item: dict | Item) -> bool:
    """A SimVar whose every change is an event: text, bool, enum, mask, flags (unit), and every failure SimVar."""
    name = item.name if isinstance(item, Item) else item["name"]
    unit = (item.doc_unit if isinstance(item, Item) else item.get("unit", "")) or ""
    dt = item.datatype if isinstance(item, Item) else item.get("datatype")
    return dt == "STRING256" or unit in ("bool", "enum", "mask", "flags") or is_failure(name)
