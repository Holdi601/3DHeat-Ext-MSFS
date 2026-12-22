"""
Build `heat3d_ext_msfs/data/inventory.json`: every SimVar, environment variable, key event, system event, flow event and
object type the MSFS 2024 SDK documentation lists, machine-readable, so the recorder walks the list instead of a hand
list (a sim update that adds SimVars needs only a new inventory, no code change).

    python -I tools/build_inventory.py --cache <folder> [--offline] [-o heat3d_ext_msfs/data/inventory.json]

The pages are fetched once into `--cache` (plain HTML, kept for the next run; `--offline` reads only the cache). The
parser keeps names, index kinds, units, settable flags and categories, not the documentation's prose. Standard
library only.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import time
import urllib.request
from datetime import date
from pathlib import Path

BASE = "https://docs.flightsimulator.com/msfs2024/retail/programming-apis/"
SIMVAR_PAGES = [
    "simvars/aircraft-simvars/aircraft-autopilot-and-assistant-variables",
    "simvars/aircraft-simvars/aircraft-brake-and-landing-gear-variables",
    "simvars/aircraft-simvars/aircraft-control-variables",
    "simvars/aircraft-simvars/aircraft-electrics-variables",
    "simvars/aircraft-simvars/aircraft-engine-variables",
    "simvars/aircraft-simvars/aircraft-flight-model-variables",
    "simvars/aircraft-simvars/aircraft-fuel-variables",
    "simvars/aircraft-simvars/aircraft-miscellaneous-variables",
    "simvars/aircraft-simvars/aircraft-radio-navigation-variables",
    "simvars/aircraft-simvars/aircraft-system-variables",
    "simvars/balloon-and-airship-variables",
    "simvars/camera-variables",
    "simvars/helicopter-variables",
    "simvars/miscellaneous-variables",
    "simvars/services-variables",
]
OTHER_PAGES = {
    "units": "simvars/simulation-variable-units",
    "index": "simvars/simulation-variables",
    "environment": "environment-variables",
    "system_events": "simconnect/api-reference/general/simconnect_subscribetosystemevent",
    "system_states": "simconnect/api-reference/general/simconnect_requeststate",
    "flow": "simconnect/api-reference/structures-and-enumerations/simconnect_flow_event",
    "objtype": "simconnect/api-reference/structures-and-enumerations/simconnect_simobject_type",
    "recv": "simconnect/api-reference/structures-and-enumerations/simconnect_recv_id",
    "exception": "simconnect/api-reference/structures-and-enumerations/simconnect_exception",
}
OTHER_PAGES["system_states"] = "simconnect/api-reference/general/simconnect_requestsystemstate"
KEY_PAGES = [
    "key-events/aircraft-autopilot-and-flight-assistance-events", "key-events/aircraft-electrical-events",
    "key-events/aircraft-engine-events", "key-events/aircraft-flight-control-events",
    "key-events/aircraft-fuel-system-events", "key-events/aircraft-general-systems-events",
    "key-events/aircraft-instrumentation-events", "key-events/aircraft-miscellaneous-events",
    "key-events/aircraft-radio-navigation-events", "key-events/balloon-and-airship-specific-events",
    "key-events/helicopter-specific-events", "key-events/miscellaneous-events", "key-events/view-and-camera-events",
]


def fetch(path: str, cache: Path, offline: bool) -> str:
    f = cache / (path.replace("/", "__") + ".htm")
    if f.is_file():
        return f.read_text(encoding="utf-8")
    if offline:
        raise SystemExit(f"not in the cache: {f}")
    req = urllib.request.Request(BASE + path + "/", headers={"User-Agent": "Mozilla/5.0 (inventory builder)"})
    with urllib.request.urlopen(req, timeout=60) as r:
        text = r.read().decode("utf-8", "replace")
    cache.mkdir(parents=True, exist_ok=True)
    f.write_text(text, encoding="utf-8")
    time.sleep(0.3)
    return text


def plain(s: str) -> str:
    s = re.sub(r"<a [^>]*callout-table-flag[^>]*>.*?</a>", " ", s, flags=re.S)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def cells(row: str) -> list[str]:
    return re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)


def tables(page: str):
    """(heading before it, header names, rows of raw cells) for each table of the page's main part."""
    i = page.find("<main")
    page = page[i:] if i >= 0 else page
    heads = [(m.start(), plain(m.group(2))) for m in re.finditer(r"<h([23])[^>]*>(.*?)</h\1>", page, re.S)]
    for m in re.finditer(r"<table>(.*?)</table>", page, re.S):
        body = m.group(1)
        hd = [plain(c) for c in cells((re.search(r"<thead>(.*?)</thead>", body, re.S) or [None, ""])[1])]
        rows = [cells(r) for r in re.findall(r"<tr>(.*?)</tr>", re.sub(r"<thead>.*?</thead>", "", body, flags=re.S), re.S)]
        heading = next((h for p, h in reversed(heads) if p < m.start()), "")
        yield heading, hd, [r for r in rows if r]


# ------------------------------------------------------------------ units

#: Each dimension's unit the recorder asks for (SI, or the unit the viewer's readout uses).
SI_BY_DIMENSION = {
    "length": "meters", "area": "square meters", "volume": "liters", "temperature": "celsius", "angles": "degrees",
    "global-position": "degrees", "angular-velocity": "degrees per second",
    "angular-acceleration": "degrees per second squared", "speed": "m/s",
    "acceleration": "meters per second squared", "time": "seconds", "power": "watts", "volume-rate": "liters per hour",
    "weight": "kilograms", "weight-rate": "kilograms per second", "electrical-current": "amperes",
    "electrical-potential": "volts", "density": "kilograms per cubic meter", "pressure": "pascals",
    "torque": "newton meter",
}
#: Units the recorder never converts (scaled or coded values, kept exactly as the sim gives them).
KEEP = re.compile(r"scaler|scaled|16k|32k|2pow|bcd|fs7|ang16|angl|over 64k|3d2|boost|1 over|meter latitude|^rpms?$|"
                  r"revolution|^mach|^g ?force|slug feet squared|slugs feet squared|kilogram meter squared|percent|"
                  r"^bels?$|decibel", re.I)


def unit_table(page: str) -> dict[str, dict]:
    """Every unit name (lower case) -> {canonical, dimension} from the units page; names sit in one cell, split by tags."""
    out: dict[str, dict] = {}
    i = page.find("<main")
    page = page[i:]
    heads = [(m.start(), m.group(1)) for m in re.finditer(r"<h3 id=([\w-]+)>", page)]
    for m in re.finditer(r"<table>(.*?)</table>", page, re.S):
        dim = next((h for p, h in reversed(heads) if p < m.start()), "misc")
        for r in re.findall(r"<tr>(.*?)</tr>", m.group(1), re.S):
            c = cells(r)
            if len(c) < 2 or "<th" in r:
                continue
            names = [plain(x) for x in re.split(r"<br\s*/?>|</?span[^>]*>|</?p>|</?code>|</?strong>", c[0])]
            names = [n for n in names if n]
            if not names:
                continue
            canon = names[0]
            for n in names:
                out.setdefault(n.lower(), {"unit": canon, "dimension": dim})
    return out


def request_unit(doc: str, units: dict[str, dict]) -> tuple[str, str, str | None]:
    """
    (kind, the doc's unit as a SimConnect unit name, the SI unit asked for or None). kind: number | string | struct |
    unknown. The doc's text ("Feet ( ft ) per second", "Position (0 to 32K)", "Enum:") is matched against the units
    page's names after small clean-ups.
    """
    t = re.sub(r"\s+", " ", doc).strip().rstrip(":.").strip()
    t = re.sub(r"^on get value:\s*", "", t, flags=re.I)
    t = re.sub(r"\bscalar\b", "scaler", t, flags=re.I)
    low = t.lower()
    if not low or low in ("-", "n/a"):
        return "unknown", "", None
    if low.startswith("string") or low == "bool/string":
        return "string", "string", None
    if low.startswith("struct") or low in ("pid_struct", "simconnect_data_waypoint", "ra_resolution struct"):
        return "struct", low, None
    if low.startswith("simconnect_data") or low.endswith("struct"):
        return "struct", low, None
    m = re.match(r"(\w+) scaler 16k", low)
    if m:
        return "number", f"{m.group(1)} scaler 16k", None
    cands = [low, re.sub(r"\s*\(.*?\)\s*", " ", low).strip(), re.sub(r"\(\s*([^)]*?)\s*\)", r"\1", low)]
    m = re.match(r"(?:feet|foot|ft)\s*\(\s*ft\s*\)?\s*(.*)", low)
    if m:
        cands.insert(0, ("feet " + m.group(1)).strip())
    m = re.search(r"\(\s*([a-z][\w /]*?)\s*\)", low)  # "Pounds per square foot ( psf )" -> "psf"
    if m:
        cands.append(m.group(1))
    m = re.match(r"position\s*\((-?\d+)k? to (-?\d+)k\)", low)
    if m:
        top = max(abs(int(m.group(1))), abs(int(m.group(2))))
        cands.insert(0, f"position {top}k")
    m = re.match(r"position (\d+k?)", low)
    if m:
        cands.insert(0, f"position {m.group(1)}")
    cands += [re.sub(r"\bknot s\b", "knots", c) for c in list(cands)]
    cands += [c.replace("gallon s", "gallons") for c in list(cands)]
    cands += [re.sub(r"^(enum|mask|flags|integer|number|float|scalar)\b.*", r"\1", c) for c in list(cands)]
    alias = {"percentage": "percent", "boolean": "bool", "integer": "number", "float": "number", "scalar": "scaler",
             "feet per second": "feet/second", "feet per minute": "feet/minute", "feet/minute": "feet/minute",
             "kias": "knots", "litres": "liters", "nm": "nautical miles", "lbs per hour": "pounds per hour",
             "gforce": "gforce", "radians/π": "radians", "integer / hexadecimal": "number", "cubic meter": "cubic meters",
             "meter": "meters", "position": "position", "percent over 100 or position": "percent over 100",
             "pound force per square foot": "psf", "slug / ft³": "slug per cubic feet", "foot pound": "foot-pounds",
             "foot pounds": "foot-pounds", "meters per second": "m/s", "ft per second": "feet/second",
             "hz": "hertz", "kilo pascal": "kilopascal", "inches of mercury, inhg": "inhg",
             "pounds per square foot, psf": "psf", "foot pounds ( ftlbs ) per second": "ft lb per second",
             "slugs per feet squared": "slug feet squared", "slugs per feet squared ( slug sqft )": "slug feet squared",
             "square feet ( ft )": "square feet", "per second": "number", "frequency frequency bcd16": "frequency bcd16"}
    for c in cands:
        c = alias.get(c, c)
        if c in units:
            u = units[c]
            si = None if KEEP.search(c) else SI_BY_DIMENSION.get(u["dimension"])
            if si and si.lower() == c:
                si = None
            return "number", c, si
    if re.match(r"(enum|mask|flags|bool|number|integer)\b", low):
        return "number", low.split()[0].replace("integer", "number"), None
    return "unknown", low, None


def datatype(name: str, kind: str, unit: str) -> str | None:
    """The SIMCONNECT_DATATYPE the recorder asks with: FLOAT64 for numbers (and for a unit the docs leave open, as
    `number`), STRING256 for text, XYZ / LATLONALT for the structs SimConnect has a type for; None: no SimConnect type
    (PBH, latlonaltpbh, PID, FLARM / TCAS / RA structs, the AI waypoint list)."""
    if kind in ("number", "unknown"):
        return "FLOAT64"
    if kind == "string":
        return "STRING256"
    if kind == "struct":
        if "latlonaltpbh" in unit or "pbh" in unit:
            return None
        if "xyz" in unit:
            return "XYZ"
        if "LATLONALT" in name or "LLAF64" in name:
            return "LATLONALT"
    return None


# ------------------------------------------------------------------ index kinds

INDEX_KINDS = [
    ("resolution advisory", "ra"), ("contact point", "contact_point"), ("point", "contact_point"),
    ("landing gear", "gear"), ("external power", "external_power"), ("gas compartment", "gas_compartment"),
    ("ambient light", "ambient_light"), ("engine", "engine"), ("nav", "nav"), ("com", "com"), ("adf", "adf"),
    ("tacan", "tacan"), ("circuit", "circuit"), ("bus", "bus"), ("battery", "battery"), ("generator", "generator"),
    ("alternator", "generator"), ("relay", "relay"), ("line", "line"), ("valve", "valve"), ("pump", "pump"),
    ("tank", "tank"), ("pack", "pack"), ("station", "station"), ("sling", "sling"), ("door", "door"),
    ("scoop", "scoop"), ("area", "area"), ("camera", "camera"), ("altimeter", "altimeter"), ("selector", "selector"),
    ("wing", "wing"), ("transponder", "transponder"), ("actuator", "actuator"), ("ptu", "ptu"),
    ("reservoir", "reservoir"), ("fan", "fan"), ("burner", "burner"), ("accumulator", "accumulator"),
]


def index_kind(text: str) -> tuple[str | None, bool]:
    """(kind, takes a number): None for no index; `component` / `name` kinds need names the recorder cannot list."""
    t = text.lower().strip()
    if not t or t in ("n/a", "-"):
        return None, False
    if "component" in t:
        return "component", False
    for word, kind in INDEX_KINDS:
        if word in t:
            numeric = "index" in t or kind in ("engine", "nav", "com", "adf", "tacan", "gear", "camera", "altimeter",
                                               "transponder", "selector", "wing", "sling", "ra", "ambient_light")
            return kind, numeric
    return ("other", "index" in t)


# ------------------------------------------------------------------ pages

def simvars(page: str, category: str, units: dict) -> list[dict]:
    out = []
    for heading, hd, rows in tables(page):
        if not hd or hd[0] != "Simulation Variable":
            continue
        ix = hd.index("Index") if "Index" in hd else (hd.index("Parameters") if "Parameters" in hd else
                                                       (1 if hd[1] == "" else None))
        ui, si = hd.index("Units"), hd.index("Settable")
        di = hd.index("Description")
        for r in rows:
            if len(r) <= max(ui, si):
                continue
            names = re.findall(r"<code>(.*?)</code>", r[0], re.S)
            name = plain(names[0]) if names else plain(r[0])
            name = re.sub(r":\s*(index|n|\d+|[a-z_ ]+)$", "", name, flags=re.I).strip()
            if not re.match(r"^[A-Z0-9][A-Z0-9 _:\-/().,]*$", name):
                continue
            idx_text = plain(r[ix]) if ix is not None else ""
            kind, numeric = index_kind(idx_text)
            unit_doc = plain(re.split(r"<span class=smallfont-list>", r[ui])[0])
            vkind, unit, si_unit = request_unit(unit_doc, units)
            desc = plain(r[di]).lower()
            if name in ("GEAR POSITION",) and vkind == "unknown":
                vkind, unit = "number", "percent over 100"
            out.append({
                "name": name, "category": category, "section": heading,
                "index": idx_text if kind else None, "index_kind": kind, "index_numeric": numeric,
                "units_doc": unit_doc, "kind": vkind, "unit": unit, "si_unit": si_unit,
                "datatype": datatype(name, vkind, unit),
                "settable": "checkmark_stem" in r[si],
                "deprecated": bool(re.search(r"no longer used|deprecated|not used in the simulation", desc + " " + unit_doc.lower())),
            })
    return out


def environment(page: str, units: dict) -> list[dict]:
    out = []
    for heading, hd, rows in tables(page):
        if hd[:2] != ["Variable", "Units"]:
            continue
        for r in rows:
            name = plain(r[0])
            if not re.match(r"^[A-Z0-9][A-Z0-9 _]*$", name):
                continue
            unit_doc = plain(r[1])
            vkind, unit, si_unit = request_unit(unit_doc, units)
            out.append({"name": name, "category": "environment", "section": heading, "index": None,
                        "index_kind": None, "index_numeric": False, "units_doc": unit_doc, "kind": vkind,
                        "unit": unit, "si_unit": si_unit, "datatype": datatype(name, vkind, unit),
                        "settable": False, "deprecated": False})
    return out


def key_events(page: str, category: str) -> list[dict]:
    out = []
    for heading, hd, rows in tables(page):
        if hd[:2] != ["Key Name", "Event ID"]:
            continue
        for r in rows:
            if len(r) < 3:
                continue
            # "Key Name" is the name SimConnect maps (GEAR_TOGGLE); "Event ID" the C constant (KEY_GEAR_TOGGLE).
            for e in re.split(r"[ ,]+", plain(r[0])):
                if re.match(r"^[A-Z0-9_]+$", e):
                    out.append({"name": e, "key": plain(r[1]), "category": category, "section": heading,
                                "params": plain(r[2])[:80]})
    return out


def first_column(page: str, header: str) -> list[str]:
    out = []
    for _h, hd, rows in tables(page):
        if hd and hd[0] == header:
            out += [plain(r[0]) for r in rows if r]
    return out


def enum_members(page: str, prefix: str) -> list[str]:
    i = page.find("<main")
    text = plain(page[i:])
    m = re.search(r"enum\s+\w+[^{]*\{(.*?)\}", text, re.S)
    if not m:
        return []
    return [re.sub(r"\s*=.*", "", x).strip()[len(prefix):] for x in m.group(1).split(",") if x.strip().startswith(prefix)]


def index_names(page: str) -> list[str]:
    i = page.find("SimVar Index")
    part = page[i:]
    return sorted({plain(x) for x in re.findall(r"<a [^>]*>([A-Z0-9][A-Z0-9 :_\-]+)</a>", part)})


def build(cache: Path, offline: bool) -> dict:
    units = unit_table(fetch(OTHER_PAGES["units"], cache, offline))
    bad = [u for u in SI_BY_DIMENSION.values() if u not in units]
    if bad:
        raise SystemExit(f"SI units not on the units page: {bad}")
    sv: list[dict] = []
    for p in SIMVAR_PAGES:
        cat = p.split("/")[-1].replace("-variables", "").replace("aircraft-", "aircraft-")
        sv += simvars(fetch(p, cache, offline), cat, units)
    seen, uniq = set(), []
    for v in sv:  # a SimVar listed on two pages is asked for once (the first page's category)
        k = (v["name"], v["index_kind"])
        if k not in seen:
            seen.add(k)
            uniq.append(v)
    env = environment(fetch(OTHER_PAGES["environment"], cache, offline), units)
    keys: list[dict] = []
    for p in KEY_PAGES:
        keys += key_events(fetch(p, cache, offline), p.split("/")[-1])
    kseen, kuniq = set(), []
    for k in keys:
        if k["name"] not in kseen:
            kseen.add(k["name"])
            kuniq.append(k)
    listed = index_names(fetch(OTHER_PAGES["index"], cache, offline))
    have = {v["name"] for v in uniq} | {v["name"] for v in env}
    sysev = [x for x in first_column(fetch(OTHER_PAGES["system_events"], cache, offline), "System Event Name") if x]
    states = [x for x in first_column(fetch(OTHER_PAGES["system_states"], cache, offline), "String") if x]
    return {
        "format": "heat3d-msfs-inventory", "version": 1,
        "source": BASE + " (MSFS 2024 SDK documentation, retail)", "built": date.today().isoformat(),
        "counts": {},
        "units": {k: v for k, v in sorted(units.items())},
        "simvars": uniq,
        "environment": env,
        "index_only": [n for n in listed if n not in have],
        "key_events": kuniq,
        "system_events": sysev,
        "system_states": states,
        "flow_events": enum_members(fetch(OTHER_PAGES["flow"], cache, offline), "SIMCONNECT_FLOW_EVENT_"),
        "simobject_types": enum_members(fetch(OTHER_PAGES["objtype"], cache, offline), "SIMCONNECT_SIMOBJECT_TYPE_"),
        "recv_ids": enum_members(fetch(OTHER_PAGES["recv"], cache, offline), "SIMCONNECT_RECV_ID_"),
        "exceptions": enum_members(fetch(OTHER_PAGES["exception"], cache, offline), "SIMCONNECT_EXCEPTION_"),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("--cache", required=True, type=Path)
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("-o", "--out", type=Path, default=Path(__file__).resolve().parents[1] / "heat3d_ext_msfs" / "data" / "inventory.json")
    a = ap.parse_args(argv)
    inv = build(a.cache, a.offline)
    sv = inv["simvars"]
    inv["counts"] = {
        "simvars": len(sv), "simvars_indexed": sum(1 for v in sv if v["index_kind"]),
        "simvars_settable": sum(1 for v in sv if v["settable"]),
        "simvars_by_kind": {k: sum(1 for v in sv if v["kind"] == k) for k in ("number", "string", "struct", "unknown")},
        "environment": len(inv["environment"]), "index_only": len(inv["index_only"]),
        "key_events": len(inv["key_events"]), "system_events": len(inv["system_events"]),
        "flow_events": len(inv["flow_events"]), "simobject_types": len(inv["simobject_types"]),
        "units": len(inv["units"]),
        "categories": {c: sum(1 for v in sv if v["category"] == c) for c in sorted({v["category"] for v in sv})},
    }
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(inv, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(inv["counts"], indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
