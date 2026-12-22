"""
What a converted match is called, the same for every 3DHeat converter:

    <game>/<Map>/<Map>_<Mode>_<Type>[_<Event>-<Year>][_<TeamA>-vs-<TeamB>]_[<date>-]<id>.3dheat

- `_` stands only between fields, `-` inside a field; letters and digits otherwise, dots only before the ending. Files sort by map, mode, type.
- The first three fields are always there. What a match does not say is `unknown-mode`, `unknown-type`: never a guess.
- Event and teams are there only when the match (or its source) names them. Reading a name: first three fields, last
  field = the id, a field between with `-vs-` = the teams, one ending in a four-digit year = the event (`parse`).
- The id is whole (the game's or the source's own match id), with the date in front where the date is known.
- Every file of a match has the same name: `<name>.3dheat`, `<name>.match.json`, `<name>.messages.parquet` ...
- The full names (event, teams, the game's own map id, the source's file name) stay inside the match and in its index.

Names of maps, teams and events: `match_names.py` beside this file; a name it does not have gets one by rule.
This file and its table are the same in every converter; a change goes into all of them.

Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from dataclasses import dataclass, field as _field
from pathlib import Path

from . import match_names

UNKNOWN_MAP, UNKNOWN_MODE, UNKNOWN_TYPE = "unknown-map", "unknown-mode", "unknown-type"

#: The longest name (without what follows the first dot): with a long folder path in front and the longest ending below 240.
LONGEST = 150

_TABLES = json.loads(match_names.TABLES)
MAPS: dict[str, dict[str, str]] = _TABLES["maps"]
TEAMS: dict[str, dict[str, str]] = _TABLES["teams"]
EVENTS: dict[str, dict[str, str]] = _TABLES["events"]
NOT_TEAMS = set(_TABLES["notTeams"])

#: Folder per game, by every name the converters and the viewer use for it.
GAMES = {
    "r6": "r6", "r6siege": "r6", "rainbow six siege": "r6", "cs2": "cs2", "counter-strike 2": "cs2",
    "dota2": "dota2", "dota": "dota2", "dota 2": "dota2", "wows": "wows", "world of warships": "wows",
    "wot": "wot", "world of tanks": "wot", "warthunder": "warthunder", "wt": "warthunder", "war thunder": "warthunder",
    "dcs": "dcs", "deadlock": "deadlock", "valorant": "valorant", "lol": "lol", "squad": "squad", "arma3": "arma3",
    "bf6": "bf6", "sc2": "sc2",
}


# ---------------------------------------------------------------- one field

_LETTERS = str.maketrans({"ø": "o", "Ø": "O", "ł": "l", "Ł": "L", "đ": "d", "Đ": "D", "ß": "ss", "æ": "ae", "Æ": "AE",
                          "œ": "oe", "Œ": "OE", "ı": "i", "þ": "th", "Þ": "Th", "ð": "d", "&": "-and-", "+": "-plus-",
                          "'": "", "\u2019": ""})


def text(s) -> str:
    """Any text as one field: plain letters and digits, `-` for everything else, no `_`. "" when nothing is left."""
    s = unicodedata.normalize("NFKD", ("" if s is None else str(s)).translate(_LETTERS))
    s = s.encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-")


def key(s) -> str:
    """The same name in any spelling of case, spaces, dots and accents."""
    return re.sub(r"[^a-z0-9]", "", text(s).lower()) or str(s or "").strip().lower()


def game_folder(game) -> str:
    g = str(game or "").strip().lower()
    return GAMES.get(g) or text(g) or "unknown-game"


def map_name(game, map_id) -> str:
    """`de_mirage` -> `Mirage`, `spaces/52_Britain` -> `Crash-Zone-Alpha`: the game's own name for the map where known."""
    g = game_folder(game)
    s = str(map_id or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].strip()
    if not s:
        return UNKNOWN_MAP
    known = MAPS.get(g, {}).get(s.lower())
    if known:
        return known
    if g == "warthunder":  # the ground map of a place is not its air map
        s = re.sub(r"^avn_", "naval_", re.sub(r"^avg_", "", s))
    t = re.sub(r"^(de|cs|ar|dl)_", "", s) if g in ("cs2", "deadlock") else s
    return "-".join(w[:1].upper() + w[1:] for w in text(t).split("-")) or UNKNOWN_MAP


def team_name(game, name) -> str:
    """One spelling per team: `NaVi`, `NAVI` and `Natus Vincere` -> `NaVi`. "" for what is no team's name (`team 1`)."""
    k = key(name)
    if not k or k in NOT_TEAMS or re.fullmatch(r"(team|side)?[0-9ab]?", k):
        return ""
    return TEAMS.get(game_folder(game), {}).get(k) or TEAMS["all"].get(k) or text(name).replace("-vs-", "-")


def teams_field(game, teams, keep_order: bool = True) -> str:
    """`TeamA-vs-TeamB`, "" unless both are known. `keep_order`: as the source lists them; else by name (a game that
    only knows sides, which swap from match to match)."""
    t = [team_name(game, x) for x in teams or []]
    if len(t) != 2 or not all(t) or t[0].lower() == t[1].lower():
        return ""
    return "-vs-".join(t if keep_order else sorted(t, key=str.lower))


# ---------------------------------------------------------------- the event

_PHRASES = [(r"\bclosed qualifiers?\b", "CQ"), (r"\bopen qualifiers?\b", "OQ"), (r"\blast chance qualifiers?\b", "LCQ"),
            (r"\bqualifiers?\b", "Q"), (r"\bnorth america\b", "NA"), (r"\bsouth america\b", "SA"), (r"\blatin america\b", "LATAM"),
            (r"\basia[- ]pacific\b", "APAC"), (r"\beurope\b", "EU"), (r"\boceania\b", "OCE"), (r"\bmiddle east\b", "ME"),
            (r"\bchallenger league\b", "CL"), (r"\bpro league\b", "PL"), (r"\bworld championship\b", "Worlds"),
            (r"\bchampionships?\b", "Champ"), (r"\binvitational\b", "Inv"), (r"\btournament\b", ""), (r"\bseason (\d+)\b", r"S\1"),
            (r"\b(stage|cup|split|week|phase|group|division) (\d+)\b", r"\1\2"), (r"\bseries (\d+)\b", r"\1"),
            (r"\bepisode (\d+)\b", r"Ep\1"), (r"\b(presented|powered|sponsored) by .*$", ""), (r"\b(the|of|by|and|for|a)\b", ""),
            (r"\b(cs2|csgo|cs:go|dota 2|valorant|counter-strike 2)\b", "")]
_SMALL = 20


def event_field(game, event, date=None) -> str:
    """
    `IEM Cologne Major 2026` -> `IEM-Cologne-2026`: the table's handle, else one by rule (short words, sponsors and
    filler dropped, at most about 20 letters). The year is the event's own; a name without one gets the match date's.
    "" without a year (the name could not be read back). Two events never share a handle by rule: what had to be cut
    leaves three letters of the full name's hash.
    """
    full = str(event or "").strip()
    if not full:
        return ""
    known = EVENTS.get(game_folder(game), {}).get(key(full))
    if known:
        return known
    y = re.search(r"\b(20\d\d)\b", full)
    year = y[1] if y else (day_of(date) or "")[:4]
    if not year:
        return ""
    s = re.sub(rf"\b{year}\b", " ", full)
    for a, b in _PHRASES:
        s = re.sub(a, b, s, flags=re.I)
    s = text(s)
    if len(s) > _SMALL:
        s = f"{s[: _SMALL + 1].rsplit('-', 1)[0][:_SMALL]}-{hashlib.sha1(key(full).encode()).hexdigest()[:3]}"
    return f"{s}-{year}" if s else ""


# ---------------------------------------------------------------- the name

@dataclass(repr=False)
class Name:
    """A match's name in its fields. `teams` and `event` as they stand in the name ("": not there)."""
    map: str = UNKNOWN_MAP
    mode: str = UNKNOWN_MODE
    type: str = UNKNOWN_TYPE
    id: str = ""
    event: str = ""
    teams: str = ""
    notes: list = _field(default_factory=list)

    def __repr__(self) -> str:
        return f"Name({str(self)!r})"

    def __str__(self) -> str:
        s = self._join(self.teams)
        if len(s) > LONGEST and self.teams:  # the teams give way, never the id
            each = max(6, (len(self.teams) - (len(s) - LONGEST) - 4) // 2)
            s = self._join("-vs-".join(t[:each].rstrip("-") for t in self.teams.split("-vs-")))
        return s

    def _join(self, teams: str) -> str:
        return "_".join(x for x in (self.map, self.mode, self.type, self.event, teams, self.id) if x)


def parse(name) -> Name | None:
    """The fields of a file's name (with or without folder and endings); None for a name of another kind."""
    f = stem_of(str(name).replace("\\", "/").rsplit("/", 1)[-1]).split("_")
    if not 4 <= len(f) <= 6 or not all(f):
        return None
    # A game's or a recorder's own name may have as many parts: `Tacview-..-BlueFlag_Syria_2014_01`, `Narva_RAAS_v1_2026`.
    if not re.match(r"[A-Z0-9]|unknown-map$", f[0]) or re.match(r"Tacview-\d|\d+$", f[0]) or re.match(r"v?\d+$", f[1]) or re.match(r"v?\d+$", f[2]):
        return None
    n = Name(f[0], f[1], f[2], f[-1])
    for x in f[3:-1]:
        if "-vs-" in x and not n.teams:
            n.teams = x
        elif re.search(r"-20\d\d$", x) and not n.event:
            n.event = x
        else:
            return None
    return n


_ENDS = re.compile(r"\.(?:3dheat|parquet|json|jsonl|gz|csv|txt)$", re.I)
_ROLES = ("match", "meta", "units", "entities", "events", "props", "packets", "strings", "view", "combatlog", "messages",
          "effects", "summary", "objectives", "flight", "tracks", "damage", "chat")


def stem_of(name: str) -> str:
    """The match's name: `a.entities.parquet`, `a.match.json`, `a.3dheat` -> `a` (dots inside a name stay)."""
    s = _ENDS.sub("", name)
    low = s.lower()
    for r in _ROLES:
        if low.endswith("." + r):
            return s[: -len(r) - 1]
    return s


# ---------------------------------------------------------------- the id

def day_of(started) -> str | None:
    """`2026-12-20` of any date the converters write; None for no date."""
    s = str(started or "").strip()
    if re.fullmatch(r"\d{10}(\.\d+)?", s):  # seconds since 1970
        from datetime import datetime, timezone

        return datetime.fromtimestamp(float(s), tz=timezone.utc).strftime("%Y-%m-%d")
    m = re.match(r"(20\d\d)-(\d\d)-(\d\d)", s) or re.match(r"(20\d\d)(\d\d)(\d\d)[-T_]", s)
    if m:
        return f"{m[1]}-{m[2]}-{m[3]}"
    m = re.match(r"(\d\d)\.(\d\d)\.(20\d\d)\b", s)
    return f"{m[3]}-{m[2]}-{m[1]}" if m else None


_WT = re.compile(r"^(?P<map>.+?)(?:_(?P<diff>AB|RB|SB)(?:_(?P<mission>[A-Za-z]+\d*))?)?"
                 r"_(?:(?P<day>\d{4}-\d\d-\d\d)_(?P<h>\d\d-\d\d-\d\d)|unknown)_(?P<id>[0-9a-f]+)(?P<rest>(?:_.*)?)$")
_DCS = re.compile(r"^Tacview-(\d{4})(\d\d)(\d\d)-(\d{6})-DCS(?:-(Host|Client))?(?:-(.+))?$", re.I)
#: The usual name of a CS2 match's demo: number, pairing, map number, map name, a second file of it (`-1`), part;
#: `-b`, `-c`: the converter found more than one match in the files.
_SERIES = re.compile(r"^(?:(?P<n>\d{6,})-)?(?P<pair>.+?)-(?P<m>m\d+)(?:-(?!p\d+(?:-|$))(?=[a-z0-9]*[a-z])[a-z0-9]{2,})?(?P<x>-\d\d?)?(?P<p>-p\d+)?(?P<c>-[a-z])?$")
_ONE_MAP = re.compile(r"^(\d{6,})-.+-vs-(?:(?!-m\d).)+$")  # a match of one map has no map number


def match_id(game, source: str, started=None) -> str:
    """
    The id field from the name the source or converter gave a match (`source`), the date in front where known:
    `8447807379` -> `2025-09-05-8447807379`, `2391560-ecstatic-vs-johnny-speeds-m2-ancient` -> `2026-04-01-2391560-m2`.
    Everything that tells two matches apart stays; what the other fields say goes.
    """
    g, s, day = game_folder(game), str(source), day_of(started)
    if g == "warthunder" and (m := _WT.match(s)):
        server = m["rest"].endswith("_server")
        rest = text(m["rest"][: -len("_server")] if server else m["rest"])
        return "-".join(x for x in (m["day"] or day, m["id"], rest, "" if server else "client") if x)
    if g == "r6" and (m := re.match(r"^r6_.+?_(\d{4}-\d\d-\d\d)-(\d\d)-(\d\d)-(\d\d)(.*)$", s)):
        return "-".join(x for x in (m[1], m[2] + m[3] + m[4], text(m[5])) if x)
    if g == "dcs" and (m := _DCS.match(s)):
        return "-".join(x for x in (m[1], m[2], m[3], m[4], dcs_mission(m[6])[1]) if x)
    if g == "cs2" and re.search(r"-vs-|^\d{6,}-", s) and (m := _SERIES.match(s)):
        k = re.match(r"^.*-bo\d-(.+?)--", m["pair"])  # a series page's own key
        # Without a number the pairing is all the id there is, and the teams' field says it already: eight hex digits of it,
        # the same for every map of the series.
        s = f"{m['n'] or (k and k[1]) or hashlib.sha1(m['pair'].lower().encode()).hexdigest()[:8]}-{m['m']}{m['x'] or ''}{m['p'] or ''}{m['c'] or ''}"
    elif g == "cs2" and (m := _ONE_MAP.match(s)):
        s = m[1]
    s = text(s) or "unnamed"
    return s if not day or re.match(r"20\d\d-\d\d-\d\d(?:-|$)", s) else f"{day}-{s}"


# ---------------------------------------------------------------- mode and type, per game

DOTA_MODES = {
    1: "All-Pick", 2: "Captains-Mode", 3: "Random-Draft", 4: "Single-Draft", 5: "All-Random", 8: "Reverse-Captains-Mode",
    11: "Mid-Only", 12: "Least-Played", 16: "Captains-Draft", 17: "Balanced-Draft", 18: "Ability-Draft",
    20: "All-Random-Deathmatch", 21: "1v1-Mid", 22: "All-Draft", 23: "Turbo", 24: "Mutation",
}
DOTA_LOBBIES = {0: "Public", 1: "Practice", 2: "Tournament", 4: "Coop", 7: "Ranked", 12: "Event"}
WOWS_TYPES = {"rankedbattle": "Ranked", "clanbattle": "Clan", "randombattle": "Random", "cooperativebattle": "Coop",
              "brawlbattle": "Brawl", "eventbattle": "Event", "trainingbattle": "Training", "trainingroom": "Training",
              "ranked": "Ranked", "clan": "Clan", "random": "Random", "pvp": "Random", "pve": "Coop", "coop": "Coop"}
WOWS_SCENARIOS = {"domination": "Domination", "armsrace": "Arms-Race", "epicenter": "Epicenter", "skirmish": "Standard",
                  "standard": "Standard", "airship": "Airship-Escort", "convoy": "Convoy"}
WOT_TYPES = {1: "Random", 2: "Training"}  # the other numbers are named by their number
WOT_MODES = {"ctf": "Standard", "domination": "Encounter", "assault": "Assault"}
WT_MISSIONS = {"dom": "Domination", "conq": "Conquest", "bttl": "Battle"}
WT_DIFFICULTY = {"ab": "Arcade", "arcade": "Arcade", "rb": "Realistic", "realistic": "Realistic", "sb": "Simulator",
                 "simulator": "Simulator", "hardcore": "Simulator"}
R6_TYPES = {"ranked": "Ranked", "quick match": "Quick-Match", "standard": "Standard", "unranked": "Unranked"}
RIOT_QUEUES = {0: "Custom", 400: "Normal", 420: "Ranked", 430: "Normal", 440: "Ranked-Flex", 450: "Normal", 490: "Quickplay",
               700: "Clash"}
LOL_MAPS = {10: "Twisted-Treeline", 11: "Summoners-Rift", 12: "Howling-Abyss", 21: "Nexus-Blitz", 30: "Rings-of-Wrath"}
LOL_MODES = {"classic": "Classic", "aram": "ARAM", "urf": "URF", "cherry": "Arena"}


def mode_type_warthunder(difficulty, battle, mission, clan_battle=False) -> tuple[str, str]:
    """
    (`Conquest`, `Realistic-Ground`). `battle`: anything naming the battle's kind (`RB ground`, `air_ground_Conq`, the
    listing's `tank`); `mission`: the mission's short name (`Conq2`; its number, the point layout, stays in the match).
    """
    m = re.fullmatch(r"([A-Za-z]+?)(\d*)", str(mission or ""))
    mode = (WT_MISSIONS.get(m[1].lower()) or text(m[1])) if m else ""
    b = str(battle or "").lower()
    where = ("Naval" if re.search("naval|ship|fleet", b) else "Helicopter" if "heli" in b
             else "Ground" if re.search("ground|tank", b) else "Air" if re.search("air|aviation", b) else "")
    how = WT_DIFFICULTY.get(str(difficulty or "").lower(), "")
    if not how and not where:
        return mode or UNKNOWN_MODE, UNKNOWN_TYPE
    return mode or UNKNOWN_MODE, "-".join(x for x in (how or "unknown-difficulty", where, clan_battle and "Squadron") if x)


def _cs2_rounds(doc: dict) -> int | None:
    for e in reversed(doc.get("events") if isinstance(doc.get("events"), list) else []):
        if isinstance(e, dict) and "mp_maxrounds" in (e.get("name"), e.get("type"), e.get("cvarname")):
            for k in ("value", "cvarvalue", "decoded"):
                try:
                    return int(float(e[k]))
                except (KeyError, TypeError, ValueError):
                    continue
    return 2 * int(doc["halfLength"]) if doc.get("halfLength") else None  # measured from the sides' swap itself


def mode_type_cs2(doc: dict, pro: bool = False) -> tuple[str, str]:
    """
    A demo does not name its mode; it holds the rules the server ran and who played. Competitive: ten players (more
    with substitutes), 24 rounds at most (30 before CS2). Wingman: four, 16. The type: `Pro` where the source says so
    (an event, a pro archive); on Valve's servers `Premier` with ratings above the 18 ranks, else `Matchmaking`;
    `FACEIT` on its servers.
    """
    rounds, n = _cs2_rounds(doc), len(doc.get("players") or [])
    mode = "Competitive" if rounds in (24, 30) and n >= 9 else "Wingman" if rounds == 16 and 3 <= n <= 5 else UNKNOWN_MODE
    if pro:
        return mode, "Pro"
    server = str((doc.get("header") or {}).get("server_name") or "").lower()
    if server.startswith("valve"):
        ranks = [int((p or {}).get("rank") or 0) for p in (doc.get("profiles") or {}).values()]
        return mode, "Premier" if any(r > 18 for r in ranks) else "Matchmaking"
    return mode, "FACEIT" if "faceit" in server else UNKNOWN_TYPE


def mode_type_wows(game_type, scenario, tiers=()) -> tuple[str, str]:
    """(`Domination`, `Clan-T8`): the tier is the battle's, its highest ship's; left out when no ship's tier is known."""
    raw = str(game_type or "")
    t = WOWS_TYPES.get(raw.lower()) or text(re.sub(r"Battle$", "", raw))
    base = re.sub(r"^(ranked|cvc|clan)_", "", str(scenario or "").lower())
    base = re.sub(r"_(\d+point|localweather|romb|\d+x\d+)", "", base)
    known = [int(x) for x in tiers or () if str(x).isdigit()]
    kind = f"{t}-T{max(known)}" if t and known else t
    return WOWS_SCENARIOS.get(base) or text(scenario) or UNKNOWN_MODE, kind or UNKNOWN_TYPE


def dcs_mission(name) -> tuple[str, str]:
    """
    DCS has no game modes: what is played is the server's campaign or mission, which the recording's name says.
    (`BlueFlag-2014`, what else the name holds: the campaign round, the mission's version, the server's number).
    """
    s = str(name or "")
    if not s:
        return UNKNOWN_MODE, ""
    m = re.match(r"^BlueFlag_[A-Za-z]+_(\d{4})(?:_(\d+))?$", s)
    if m:
        return f"BlueFlag-{m[1]}", f"round{m[2]}" if m[2] else ""
    m = re.match(r"^SPS-Contention-(?:(?:Caucasus|Syria|PG|PersianGulf|GermanyCW|Sinai|Kola|Marianas\w*|Normandy\w*|Nevada|Afghanistan|"
                 r"Iraq)-)?([A-Za-z]+)(?:-(E\d*))?$", s)
    if m:
        return f"SPS-Contention-{m[1]}", m[2] or ""
    rest = []
    if m := re.match(r"^(Server_\d+)_", s):
        rest.append(text(m[1]))
        s = s[m.end():]
    if m := re.search(r"[_ ](?:Version[_ ]?|v\.?)?(\d+(?:\.\d+)+)$", s, flags=re.I):
        rest.append("v" + text(m[1]))
        s = s[: m.start()]
    s = re.sub(r"_Version$", "", s, flags=re.I)
    s = re.sub(r"_(?:Cauc|Caucasus|Syria|PG|Germany\w*)(?=_|$)", "", s)
    return text(s) or UNKNOWN_MODE, "-".join(rest)


def mode_type_r6(mode, match_type, pro: bool = False) -> tuple[str, str]:
    """(`Bomb`, `Pro` | `Ranked` | `Custom` ...): the header's mode and match type; `Pro` where the source says so."""
    t = str(match_type or "").strip()
    kind = "Pro" if pro else R6_TYPES.get(t.lower()) or ("Custom" if t.lower().startswith("custom") else text(t))
    m = text(mode)
    if m.lower().startswith("quick-match-"):  # some matches name the playlist in front of the mode
        m, kind = m[len("quick-match-"):], kind if pro else "Quick-Match"
    return m or UNKNOWN_MODE, kind or UNKNOWN_TYPE


def mode_type_dota(mode, league=None, lobby=None) -> tuple[str, str]:
    """(`Captains-Mode`, `Pro` in a league, else the lobby's kind: `Ranked`, `Public` ...)."""
    try:
        m = DOTA_MODES.get(int(mode), f"Mode-{int(mode)}")
    except (TypeError, ValueError):
        m = UNKNOWN_MODE
    return m, "Pro" if league else DOTA_LOBBIES.get(lobby, UNKNOWN_TYPE)


def mode_type_race(session=None, weather=None, laps=None, minutes=None, car_class=None) -> tuple[str, str]:
    """(`Race`, `Dry-12-Laps-GT3`): every racing game; the car where its class is not told. What is not known is left out;
    nothing known: `unknown-type`."""
    s = str(session or "").lower()
    names = (("race", "Race"), ("quali", "Qualifying"), ("practice", "Practice"), ("hotlap", "Hotlap"), ("hot lap", "Hotlap"),
             ("hotstint", "Hotstint"), ("time", "Time-Attack"), ("rally", "Rally"), ("drift", "Drift"))
    mode = next((v for k, v in names if k in s), text(session))
    w = str(weather or "").lower()
    wet = "Wet" if re.search("wet|rain|storm|snow|ice", w) else "Dry" if w else ""
    length = f"{int(laps)}-Laps" if laps else f"{int(minutes)}-Min" if minutes else ""
    return mode or UNKNOWN_MODE, "-".join(x for x in (wet, length, text(car_class)) if x) or UNKNOWN_TYPE


_SQUAD_MODES = r"R?AAS|Invasion|Insurgency|TC|TerritoryControl|Destruction|Skirmish|Seed|Training|Tanks|FogOfWar|Tutorial"


def map_mode_type_squad(layer) -> tuple[str, str, str]:
    """A layer's (map, mode, type): `Narva_RAAS_v1` -> (`Narva`, `RAAS`, `Layer-v1`)."""
    p = [x for x in str(layer or "").split("_") if x]
    v = p.pop() if len(p) > 1 and re.fullmatch(r"v\d+", p[-1], re.I) else ""
    i = next((k for k, x in enumerate(p) if k and re.fullmatch(_SQUAD_MODES, x, re.I)), 0)
    if not i:
        return "-".join(map(text, p)) or UNKNOWN_MAP, UNKNOWN_MODE, UNKNOWN_TYPE
    return "-".join(map(text, p[:i])), text("-".join(p[i:])), f"Layer-{v.lower()}" if v else UNKNOWN_TYPE


# ---------------------------------------------------------------- a match's name from what it says

def describe(game, source: str, doc: dict | None = None, man: dict | None = None, meta: dict | None = None) -> Name:
    """
    The name of a converted match. `source`: the name its source or converter gave it; `doc`: the match document;
    `man`: the container's manifest; `meta`: what is known from elsewhere (event, teams, started, tags ...). Any may be empty.
    """
    doc, man, meta = doc or {}, man or {}, meta or {}
    g = game_folder(game or man.get("game") or doc.get("game"))
    n = Name(mode=text(doc.get("mode") or man.get("mode")) or UNKNOWN_MODE)
    started = meta.get("started") or doc.get("started") or doc.get("recorded") or doc.get("recorded_unix") or man.get("started")
    esports = doc.get("esports") if isinstance(doc.get("esports"), dict) else {}
    event = meta.get("event") or doc.get("tournament") or (esports.get("tournament") or {}).get("name")
    pro = bool(event) or "pro" in (meta.get("tags") or []) or meta.get("type") == "Pro"
    teams = _names(meta.get("teams"))
    if not teams_field(g, teams):
        teams = _names(doc.get("teams")) or teams
    order = True
    where = doc.get("map") or man.get("map") or meta.get("map")
    if g == "warthunder":
        m = _WT.match(source)
        n.mode, n.type = mode_type_warthunder(
            (m and m["diff"]) or doc.get("difficulty") or meta.get("battle"), doc.get("battleClass") or man.get("mode") or meta.get("vehicle"),
            (m and m["mission"]) or str(doc.get("mission") or "").rsplit("_", 1)[-1], meta.get("clanBattle"))
        event, where = meta.get("tournament"), where or (m and m["map"])
        teams = _names(meta.get("teams"))
    elif g == "cs2":
        n.mode, n.type = mode_type_cs2(doc, pro)
        if m := re.search(r"(?:^|--|^\d+-)(?!\d{6,}-)([^_]+?)-vs-([^_]+?)(?:-m\d|$)", source):  # the fixture's order, not the sides'
            teams.sort(key=lambda t: 0 if same_team(t, m[1]) else 2 if same_team(t, m[2]) else 1)
        elif not pro:
            teams = []
    elif g == "wows":
        where = doc.get("mapName") or where
        tiers = [p.get("tier") for p in doc.get("players") or []]
        if not any(tiers):
            tiers = meta.get("tiers") or [p.get("tier") for p in meta.get("players") or []]
        n.mode, n.type = mode_type_wows(doc.get("gameType") or meta.get("mode"), doc.get("scenario"), tiers)
        event = event if re.search(r"\d", str(event or "")) else None  # `Ranked`, `Clan Battles`: the type, no event
        teams, order = wows_clans(doc) if n.type.startswith("Clan") else [], False
    elif g == "dcs":
        m = _DCS.match(source)
        n.mode = dcs_mission(m[6] if m else doc.get("mission"))[0]
        n.type = {"host": "Server", "client": "Client"}.get((m[5] or "").lower(), "Single-Player") if m else UNKNOWN_TYPE
        teams = []
    elif g == "r6":
        n.mode, n.type = mode_type_r6(doc.get("mode") or man.get("mode"), doc.get("match_type"), pro)
        teams, order = teams if pro else [], False
    elif g == "dota2":
        league = doc.get("league") or (doc.get("gem") or {}).get("leagueid") or meta.get("leagueTier")
        n.mode, n.type = mode_type_dota(doc.get("gameMode"), league, doc.get("lobbyType"))
        where, order = where or "dota", False
    elif g == "deadlock":
        where = where or "dl_midtown"
        n.mode = text(doc.get("gameMode") or meta.get("gameMode")) or UNKNOWN_MODE
        n.type = "Pro" if pro else text(doc.get("matchMode") or meta.get("matchMode") or meta.get("mode")) or UNKNOWN_TYPE
        teams, order = teams if pro else [], False
    elif g == "lol":
        pro = pro or bool(esports)
        where = LOL_MAPS.get(doc.get("mapId")) or where
        n.mode = LOL_MODES.get(str(doc.get("gameMode") or "").lower()) or text(doc.get("gameMode")) or n.mode
        n.type = "Pro" if pro else RIOT_QUEUES.get(doc.get("queueId")) or UNKNOWN_TYPE
        teams, order = teams if pro else [], False
    elif g == "valorant":
        pro = pro or bool(esports)
        where = doc.get("mapTitle") or where
        n.mode = "Standard" if doc.get("roundsToWin") == 13 else text(doc.get("mode") or doc.get("gameMode")) or UNKNOWN_MODE
        n.type = "Pro" if pro else text(doc.get("queue") or doc.get("queueId")) or UNKNOWN_TYPE
        teams, order = teams if pro else [], False
    elif g == "squad":
        told, n.mode, n.type = map_mode_type_squad(doc.get("layer") or where)
        where = told if n.mode != UNKNOWN_MODE else where or told
        teams = []
    elif g == "wot":
        play = re.match(r"[a-z]*", str(doc.get("gameplay") or "").lower())[0]
        n.mode = WOT_MODES.get(play) or text(play) or n.mode
        n.type = WOT_TYPES.get(doc.get("battleType")) or (f"Type-{doc['battleType']}" if doc.get("battleType") else UNKNOWN_TYPE)
        teams = []
    elif g == "arma3":
        n.mode, n.type = text(doc.get("mission")) or n.mode, "Server" if doc.get("server") else UNKNOWN_TYPE
        teams = []
    elif doc.get("track") or doc.get("session"):  # racing, whichever game
        where = " ".join(str(x) for x in (doc.get("track") or where, doc.get("trackLayout") or doc.get("layout")) if x)
        car = doc["car"].get("name") if isinstance(doc.get("car"), dict) else doc.get("car")
        n.mode, n.type = mode_type_race(doc.get("sessionType") or doc.get("session"), doc.get("weather"), doc.get("laps") if isinstance(doc.get("laps"), int) else None,
                                        doc.get("minutes"), doc.get("carClass") or car)
        teams = []
    elif not pro:
        teams = []
    n.map = map_name(g, where)
    n.id = match_id(g, source, started)
    n.event = event_field(g, event, started)
    n.teams = teams_field(g, teams, order)
    if event and not n.event:
        n.notes.append(f"no year for the event {event!r}")
    if any(teams) and not n.teams:
        n.notes.append(f"no two team names in {teams!r}")
    return n


def _names(teams) -> list[str]:
    if isinstance(teams, dict):
        teams = list(teams.values())
    return [str((x.get("name") or x.get("tag") or "") if isinstance(x, dict) else x or "") for x in teams or []]


def same_team(a, b) -> bool:
    """Two spellings of one team, by the table or one inside the other (`Lynn Vision Gaming`, `lynn-vision`)."""
    x, y = key(team_name("", a)), key(team_name("", b))
    return bool(x and y) and (x == y or x.startswith(y) or y.startswith(x) or key(a) == key(b))


def wows_clans(doc: dict) -> list[str]:
    """The two clans of a clan battle: a side's tag when more than half of its ships carry it (others may fill in)."""
    sides: dict[str, list[str]] = {}
    for p in doc.get("players") or []:
        sides.setdefault(str(p.get("team")), []).append(str(p.get("clanTag") or (p.get("record") or {}).get("6") or ""))
    out = []
    for tags in sides.values():
        top = max(sorted(set(tags)), key=tags.count)
        out.append(top if top and tags.count(top) * 2 > len(tags) else "")
    return out if len(out) == 2 else []


# ---------------------------------------------------------------- files

def files_of(path: Path) -> list[Path]:
    """Every file of the match a table or container belongs to, itself included."""
    stem = stem_of(path.name)
    return sorted(p for p in path.parent.iterdir() if p.is_file() and stem_of(p.name) == stem)


def find(root, game, match: str) -> list[Path]:
    """
    The stored tables and containers of a match under `<root>/<game>/`, by its name, the name its source gave it, or
    its id (with or without the date; `match` may hold `*`). Older `<map>/<match>` and `<map>/<mode>/<match>` too.
    """
    return find_in(Path(root) / game_folder(game), game, match)


def find_in(folder, game, match: str) -> list[Path]:
    """The same under a converter's output folder, which has no folder per game."""
    from fnmatch import translate

    named = parse(match)
    ident = named.id if named else match if "*" in match else match_id(game, match)
    either = {ident, _undated(ident)}
    like = re.compile("|".join(f"(?:{translate(x)})" for x in (match, f"*_{ident}", f"*_????-??-??-{ident}"))) if "*" in match else None

    def is_it(stem: str) -> bool:
        if like:
            return bool(like.match(stem))
        n = parse(stem)
        i = n.id if n else match_id(game, stem)
        return stem == match or i == ident or i in either or (i != ident and _undated(i) == ident)

    out = []
    for f in _tables(Path(folder)):
        if is_it(stem_of(f.name)):
            out.append(f)
    return sorted(out)


def _undated(ident: str) -> str:
    m = re.match(r"\d{4}-\d\d-\d\d-(.+)", ident)
    return m[1] if m else ident


def _tables(base: Path, least: int = 1):
    """The tables and containers one or two folders below `base` (`least=0`: also in it), each folder listed once."""
    level = [base]
    for depth in range(3):
        below = []
        for d in level:
            try:
                with os.scandir(d) as it:
                    for e in it:
                        if e.is_dir():
                            below.append(Path(e.path))
                        elif depth >= least and (e.name.endswith(".3dheat") or (e.name.endswith(".parquet") and stem_of(e.name) == e.name[:-8])):
                            yield Path(e.path)
            except OSError:
                continue
        level = below


def ids(game, name: str) -> set[str]:
    """The ids a match may be stored under: with its date and without (the date may not have been known)."""
    n = parse(name)
    i = n.id if n else match_id(game, name)
    return {i, _undated(i)}


def held(folder, game) -> set[str]:
    """The ids of every match under a converter's output folder, whatever its files are called (`is_held`)."""
    return {i for f in _tables(Path(folder), 0) for i in ids(game, stem_of(f.name))}


def is_held(game, name: str, have: set[str]) -> bool:
    """Whether the match a source or converter calls `name` is among `held`: then it is not converted again."""
    return match_id(game, name) in have


def _sides(game, name: str) -> list[str]:
    """The two teams a match's name says, as its source or as this rule writes it; [] where it says none."""
    n = parse(name)
    if n:
        return n.teams.split("-vs-") if n.teams else []
    m = _SERIES.match(name) if game_folder(game) == "cs2" else None
    pair = re.sub(r"^.*-bo\d-.+?--", "", m["pair"]).split("-vs-") if m else []
    return pair if len(pair) == 2 else []


def other_teams(folder, game, names) -> list[tuple[str, Path]]:
    """
    Of the matches `names` (as their source calls them) that are held already: those stored with other teams, each with
    its file. A converter that skips one says so: two matches with one id would be a match silently lost. A team may be
    spelled longer or shorter in the file (`kooking`, `Kooking-Esports`).
    """
    at: dict[str, Path] = {}
    for f in _tables(Path(folder), 0):
        for i in ids(game, stem_of(f.name)):
            at.setdefault(i, f)
    out = []
    for name in names:
        f = at.get(match_id(game, name))
        a, b = _sides(game, name), _sides(game, stem_of(f.name)) if f else []
        known = [{key(x), key(team_name(game, x))} - {""} for x in b]

        def in_it(x: str) -> bool:
            mine = {key(x), key(team_name(game, x))} - {""}
            return any(p in q or q in p for t in known for q in t for p in mine)
        # A match number is one match: only two quite other teams are worth a word there, one may be misspelled.
        if a and b and not (any if re.match(r"\d{6,}-", name) else all)(in_it(x) for x in a):
            out.append((name, f))
    return out


def settle(table, out, game, doc: dict | None = None, man: dict | None = None, meta: dict | None = None, *, by_map: bool = True,
           prune: bool = True) -> list[Path]:
    """
    What a converter does with each match it wrote: the match's files to `<out>/<Map>/<name>...`. `table`: its table or
    container; `doc`, `man`: the match document and the container's manifest (read from the files when not given);
    `meta`: what else is known. File names the match document lists are brought up to date. `by_map=False`: into `out`
    itself. `prune=False`: folders left empty stay (another process may be about to write there). The new paths, the
    table or container first.
    """
    table = Path(table)
    stem = stem_of(table.name)
    side = table.with_name(stem + ".match.json")
    if table.suffix == ".3dheat" and (doc is None or man is None):
        import zipfile

        with zipfile.ZipFile(table) as z:
            man = man if man is not None else json.loads(z.read("manifest.json"))
            told = (man.get("roles") or {}).get("match")
            doc = doc if doc is not None else json.loads(z.read(told)) if told else {}
    elif doc is None and side.is_file():
        doc = json.loads(side.read_text(encoding="utf-8"))
    name = describe(game, stem, doc, man, meta)
    if side.is_file() and str(name) != stem:
        told = side.read_text(encoding="utf-8")
        new = told.replace(f'"{stem}.', f'"{name}.')
        if new != told:
            side.write_text(new, encoding="utf-8")
    files = files_of(table)
    return rename_files([table, *(f for f in files if f != table)], out, name, by_map=by_map, prune=prune)


def rename_files(files, out, name: Name, *, by_map: bool = True, prune: bool = True) -> list[Path]:
    """One match's files, as a converter wrote them, to `<out>/<Map>/<name>...`; an older copy of the same files is
    replaced. The new paths, in the order given. A folder left empty goes."""
    dest = Path(out) / name.map if by_map else Path(out)
    dest.mkdir(parents=True, exist_ok=True)
    moves = [(f, dest / (str(name) + f.name[len(stem_of(f.name)):])) for f in map(Path, files)]
    # The table or container last: a reader that sees it finds the rest.
    for f, t in sorted(moves, key=lambda m: m[0].suffix == ".3dheat" or m[0].name == stem_of(m[0].name) + ".parquet"):
        if f != t:
            os.replace(f, t)
    if prune:
        for d in {f.parent for f, _t in moves} - {Path(out), dest}:
            try:
                d.rmdir()
            except OSError:
                pass
    return [t for _f, t in moves]
