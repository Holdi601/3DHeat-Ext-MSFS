"""
Is a converted match complete? The check every 3DHeat replay converter runs after every conversion.

It looks at the table as it is written, never at the converter's own idea of it, and compares it with what the
replay itself announces (roster, scoreboard, length, result: the match document). The answer is `good` or
`incomplete` with a reason in plain words, and is kept in three places:

* the table's Parquet footer, key `heat3d_check` (`stamp`, before the table is written),
* the match document, `selfCheck.check` (the same object),
* one line on stdout per written file, `HEAT3D_CHECK {...}` (`report`, which reads it back from the file).

    {"v": 1, "verdict": "good" | "incomplete", "reasons": ["..."], "unknown": ["winner"],
     "checks": [{"id": "people", "ok": true | false | null, "text": "...", "value": 9, "expected": 10}],
     "game": "wows", "kit": "1.0"}

`ok` is null where the replay cannot say; that is listed under `unknown`. Not knowing about the people or their
positions counts as incomplete. A tool that deletes originals reads the footer and deletes only on `good`.

This file is the same in every converter. Its home is 3DHeat's tools/extractor-kit/check; change it there and copy it
with `python tools/extractor-kit/check/sync_check.py`. By itself it checks files written earlier, changing nothing:

    python heat3d_check.py [--json] <file or folder> ...
"""

from __future__ import annotations

import io
import json
import re
import sys
import zipfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

KEY = "heat3d_check"
VERSION = 1
KIT = "1.0"

#: Without an answer to these a match never counts as good.
REQUIRED = ("people", "positions", "moving")


@dataclass
class Rules:
    """What is plausible in one game, in the units of its table."""

    title: str
    #: No position is further than this from the origin along the ground (the largest map, with room).
    reach: float
    #: Faster than this between two samples is a jump, not a movement.
    speed: float
    #: Moved at least this far = not standing still.
    step: float
    #: Seconds per unit of the time column.
    tick: float = 1.0
    ground: tuple[str, str] = ("x", "z")
    up: str = "y"
    #: Who a row is about, and what tells two lives (tracks) of the same one apart.
    who: str = "player"
    track: tuple[str, ...] = ("life", "round")
    #: The rows that are samples of a position (none named: every row), and which of them are people or units (column -> values).
    position: tuple[str, ...] = ("position",)
    only: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: Rows of these are things in flight or cameras, not the people: left out of who moves and how fast.
    skip: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: Event names of a kill (player killed other) and of a death (player died, by other).
    kill: tuple[str, ...] = ("kill",)
    death: tuple[str, ...] = ("death",)
    #: The replay is one player's own view: enemies nobody saw are not in it.
    own_view: bool = False
    #: Whether a battle has kills and a winner at all.
    kills: bool = True
    winner: bool = True
    #: Where a kill names both in columns of their own (`who` and `other` otherwise).
    killer: str = ""
    victim: str = ""
    noun: str = "players"


GAMES: dict[str, Rules] = {
    "wows": Rules("World of Warships", 1200, 12, 2, own_view=True, track=("entity",)),
    "wot": Rules("World of Tanks", 1100, 45, 5, own_view=True, track=("entity",)),
    "warthunder": Rules("War Thunder", 140_000, 1100, 5, who="player", track=("track", "life"),
                        only={"isPlayer": ("true", "1", "1.0")}, own_view=True,
                        skip={"kind": ("missile", "bomb", "rocket", "torpedo", "camera", "mine")}),
    "cs2": Rules("Counter-Strike 2", 16_400, 3600, 100, ground=("x", "y"), up="z"),
    "valorant": Rules("VALORANT", 30_000, 6000, 200, ground=("x", "y"), up="z", track=("round", "life")),
    "dota": Rules("Dota 2", 11_000, 4000, 300, ground=("x", "y"), up="z"),
    "deadlock": Rules("Deadlock", 16_400, 5000, 300, ground=("x", "y"), up="z"),
    "r6": Rules("Rainbow Six Siege", 400, 25, 2, ground=("x", "y"), up="z", track=("round",),
                only={"pawn": ("operator",)}),
    "squad": Rules("Squad", 1_000_000, 40_000, 200, ground=("x", "y"), up="z", track=("entity",),
                   position=("position", "vehicle")),
    "dcs": Rules("DCS", 3_000_000, 2500, 20, ground=("X", "Y"), up="Altitude", who="Object", track=("Object",),
                 position=("", "spawn", "position"), winner=False, noun="units", killer="Shooter", victim="Target"),
    # A session the watcher recorded while the game ran: one's own vehicle, or everything the feed has.
    "session": Rules("the recording", 1e8, 1e6, 1, who="", track=(), position=(), kills=False, winner=False, noun="vehicles"),
}

# The flight simulators' recorders write the same table as Tacview; a flight may cross the whole globe.
for _id, _title in (("il2", "IL-2 Great Battles"), ("msfs", "Microsoft Flight Simulator"), ("xplane", "X-Plane")):
    GAMES[_id] = replace(GAMES["dcs"], title=_title, reach=2.1e7)

ALIASES = {"worldofwarships": "wows", "worldoftanks": "wot", "wt": "warthunder", "counterstrike2": "cs2",
           "dota2": "dota", "rainbowsixsiege": "r6", "siege": "r6", "tacview": "dcs", "r6siege": "r6",
           "il2greatbattles": "il2", "msfs2024": "msfs", "msfs2020": "msfs", "xplane12": "xplane", "xplane11": "xplane",
           "dcsworld": "dcs"}


@dataclass
class Facts:
    """What the replay announces, apart from the rows: read from the match document, or given by the converter."""

    #: Names of everyone who took part and whose positions the replay holds.
    people: list[str] | None = None
    #: Of those, the ones the recording may lack (own view: enemies never seen).
    maybe: list[str] = field(default_factory=list)
    #: On the roster but never in play (a coach, a substitute).
    bench: list[str] = field(default_factory=list)
    #: Kills whose victim the game itself does not name (a missile shot down).
    nameless: int = 0
    #: Deaths by the game's own scoreboard.
    deaths: int | None = None
    #: Seconds of play the replay holds; where a recording may start late, the time on the table's clock it ends at.
    seconds: float | None = None
    until: float | None = None
    #: The replay breaks off (a crash, a cut file).
    cut: str = ""
    #: The recording started late or stopped early: not the converter's loss, but said.
    part: str = ""
    #: The recording player left, or the recording ended, before the battle did.
    left_early: bool = False
    winner: str | None = None
    #: The match ended in a draw.
    draw: bool = False
    #: What the converter counted: items seen, kept whole but not decoded, lost.
    seen: int | None = None
    raw: int | None = None
    lost: int | None = None
    #: Parts of the replay the converter says it cannot read although the replay has them: check id -> sentence.
    unread: dict[str, str] = field(default_factory=dict)


def game_id(text: Any) -> str:
    t = re.sub(r"[^a-z0-9]", "", str(text or "").lower())
    return ALIASES.get(t, t)


# --- what the match documents say -------------------------------------------------------------------------------------

def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


def _sum(players: list[dict], key: str) -> int | None:
    v = [_num(p.get(key)) for p in players]
    v = [x for x in v if x is not None]
    return int(sum(v)) if v else None


def facts_of(game: str, doc: dict[str, Any] | None) -> Facts:
    f = Facts()
    if not doc:
        return f
    c = (doc.get("selfCheck") or {}).get("completeness") or {}
    types = c.get("types")
    if isinstance(types, dict) and types:
        rows = [t for t in types.values() if isinstance(t, dict)]
        f.seen, f.raw = (int(sum(_num(t.get(k)) or 0 for t in rows)) for k in ("seen", "raw"))
        f.lost = int(_num(c.get("lost")) or 0)
    players = [p for p in doc.get("players") or [] if isinstance(p, dict)]
    names = [str(p.get("name") or "") for p in players]
    # The simulators' rows are about units (`Object`), their roster about people: no roster to compare with.
    if game not in ("squad", "warthunder", "r6", "dcs", "il2", "msfs", "xplane", "session") and players:
        f.people = [n for n in names if n]
    f.seconds = _num(doc.get("duration"))
    f.winner = str(doc.get("winner") or "") or None
    if doc.get("incomplete") or doc.get("truncated"):
        why = (doc.get("selfCheck") or {}).get("incomplete")
        f.cut = str(why.get("reason") if isinstance(why, dict) else "") or "the file breaks off"
    reader = _FACTS.get(game)
    if reader:
        reader(f, doc, players)
    return f


def _wargaming(f: Facts, doc: dict, players: list[dict]) -> None:
    own = {p.get("team") for p in players if p.get("own")}
    f.maybe = [str(p.get("name")) for p in players if p.get("team") not in own]
    f.seconds = _num(doc.get("recordingSeconds"))
    battle, start = _num(doc.get("battleSeconds")) or _num(doc.get("duration")), _num(doc.get("battleStart")) or 0
    if doc.get("format") == "heat3d-wows-match":
        battle = _num(doc.get("battleSeconds"))  # `duration` is the longest it may last
    if battle and f.seconds and battle - (f.seconds - start) > 15:
        f.part = f"The recording stops {(battle - f.seconds + start) / 60:.1f} min before the battle ends."
    f.deaths = len(doc.get("kills") or []) or None
    team = doc.get("winnerTeam")
    if team is not None:
        f.winner, f.draw = (str(team) if team not in (0, "0") else None), team in (0, "0")
    f.left_early = doc.get("complete") is False or (doc.get("complete") is None and team is None)


def _warthunder(f: Facts, doc: dict, players: list[dict]) -> None:
    f.people = [str(p["name"]) for p in players if p.get("uids") and p.get("name")]
    author = str(doc.get("author") or "")
    mine = next((p.get("team") for p in players if p.get("name") and str(p["name"]) in author), None)
    f.maybe = [str(p.get("name")) for p in players if p.get("team") != mine or mine is None]
    # The clock is the battle's: a player who joined late starts late.
    f.seconds, f.until = None, _num(doc.get("replayEnd")) or _num(doc.get("timePlayed"))
    f.nameless = sum(1 for k in doc.get("kills") or [] if k.get("killer") and not k.get("victim"))
    result = doc.get("result") or {}
    f.winner = str(result.get("winner") or "") or None
    f.left_early = not f.winner
    f.deaths = None


def _r6(f: Facts, doc: dict, players: list[dict]) -> None:
    rounds = doc.get("rounds") or []
    seen: dict[str, None] = {}
    for r in rounds:
        for p in r.get("players") or []:
            n = p.get("name") if isinstance(p, dict) else p
            if n:
                seen[str(n)] = None
    f.people = list(seen) or None
    f.seconds = sum(_num(r.get("duration_s")) or 0 for r in rounds) or None
    skipped = doc.get("skipped_files") or []
    if skipped:
        f.cut = f"{len(skipped)} round{'s' if len(skipped) > 1 else ''} could not be read"
    numbers = [int(r["round"]) for r in rounds if r.get("round")]
    holes = sorted(set(range(1, max(numbers) + 1)) - set(numbers)) if numbers else []
    if holes:
        f.part = f"The replay folder has no file for round {', '.join(map(str, holes))}."
    won: dict[str, int] = {}
    for r in rounds:
        if r.get("winner"):
            won[str(r["winner"])] = won.get(str(r["winner"]), 0) + 1
    if rounds and sum(won.values()) == len(rounds):
        f.winner = max(won, key=lambda k: won[k])
    f.lost = f.lost if f.lost is not None else None


def _squad(f: Facts, doc: dict, players: list[dict]) -> None:
    # A player state without a soldier is somebody who only waited, watched or left before spawning.
    # Vehicles and deployables that fire stand in the list under their class (`BP_...`): not people.
    f.people = list({str(p["name"]): None for p in players if p.get("name") and (
        p.get("soldiers") or p.get("on_foot_samples") or (p.get("note") and not str(p["name"]).startswith("BP_")))})
    f.seconds = _num(doc.get("duration_s"))
    cut = (doc.get("diagnostics") or {}).get("stream_errors") or 0
    packets = (doc.get("diagnostics") or {}).get("packets") or 0
    if packets and cut > packets * 0.001:
        f.cut = f"{cut} of {packets} packets could not be followed"
    for line in doc.get("not_read") or []:
        if "killed" in str(line):
            f.unread["kills"] = "Who killed whom is in the demo, but the converter cannot read it yet."
    f.unread["winner"] = "Who won is not read from Squad demos yet."


def _dota(f: Facts, doc: dict, players: list[dict]) -> None:
    f.deaths = _sum(players, "deaths")


def _cs2(f: Facts, doc: dict, players: list[dict]) -> None:
    f.deaths = _sum(players, "deaths")
    rounds = doc.get("rounds") or []
    if rounds:
        # Every round counts from its start to its end; what a demo shows after the last one is not play.
        f.seconds = (_num(rounds[-1].get("end")) or 0) - (_num(rounds[0].get("start")) or 0) or None
    sides: dict[str, list[dict]] = {}
    for p in players:
        sides.setdefault(str(p.get("team")), []).append(p)
    for team in sides.values():
        if len(team) > 5:  # the coach, or a substitute who never played
            f.bench += [str(p.get("name")) for p in team if not p.get("kills") and not p.get("deaths")]
    score = doc.get("score") or {}
    v = list(score.values())
    f.draw = len(v) == 2 and v[0] == v[1]
    missing = doc.get("missing") or []
    broken = [str(m) for m in doc.get("incomplete") or []] if isinstance(doc.get("incomplete"), list) else []
    if missing or broken:
        f.cut, words = "", []
        if missing:
            words.append(f"The demo starts with round {max(missing) + 1}.")
        if broken:
            words.append(f"Round {', '.join(broken)} breaks off in the demo.")
        f.part = " ".join(words)
    f.left_early = bool(f.part) or (bool(v) and max(v) < 13)


def _valorant(f: Facts, doc: dict, players: list[dict]) -> None:
    f.deaths = len(doc.get("kills") or []) or None
    if not f.cut and "gameDecided" not in (doc.get("events") or {}):
        f.left_early, f.part = True, "The file ends before the game is decided."
    f.people = [n for n in ([str(p.get("handle") or "") for p in players]) if n] and f.people


def _deadlock(f: Facts, doc: dict, players: list[dict]) -> None:
    f.deaths = _sum(players, "deaths")
    f.seconds = _num(doc.get("durationSeconds"))


_FACTS = {"wows": _wargaming, "wot": _wargaming, "warthunder": _warthunder, "r6": _r6, "squad": _squad,
          "dota": _dota, "cs2": _cs2, "valorant": _valorant, "deadlock": _deadlock}


# --- the table --------------------------------------------------------------------------------------------------------

class _Cols:
    """The table's columns as numpy arrays; text as codes into its distinct values."""

    def __init__(self, table: Any):
        self.table = table
        self.names = set(table.column_names)
        self.n = table.num_rows
        self._text: dict[str, tuple[Any, list[str]]] = {}

    def num(self, name: str):
        import numpy as np

        if name not in self.names:
            return None
        import pyarrow as pa

        try:
            col = self.table[name].cast(pa.float64())
        except (pa.ArrowInvalid, pa.ArrowNotImplementedError):
            return None
        return np.asarray(col.to_numpy(zero_copy_only=False), dtype=float)

    def text(self, name: str):
        import numpy as np
        import pyarrow as pa
        import pyarrow.compute as pc

        if name not in self.names:
            return None
        if name not in self._text:
            col = self.table[name]
            if pa.types.is_dictionary(col.type):
                col = col.cast(col.type.value_type)
            if not (pa.types.is_string(col.type) or pa.types.is_large_string(col.type)):
                col = pc.cast(col, pa.string())
            enc = pc.fill_null(col, "").combine_chunks()
            if isinstance(enc, pa.ChunkedArray):
                enc = pa.concat_arrays(enc.chunks) if enc.num_chunks else pa.array([], pa.string())
            enc = enc.dictionary_encode()
            self._text[name] = (np.asarray(enc.indices.to_numpy(zero_copy_only=False), dtype=np.int64),
                                enc.dictionary.to_pylist())
        return self._text[name]

    def isin(self, name: str, values: Iterable[str]):
        import numpy as np

        t = self.text(name)
        if t is None:
            return None
        want = {str(v).lower() for v in values}
        keep = np.array([str(v).lower() in want for v in t[1]] or [False])
        return keep[t[0]] if self.n else np.zeros(0, bool)


def _some(names: list[str], n: int = 3) -> str:
    return ", ".join(names[:n]) + (f" and {len(names) - n} more" if len(names) > n else "")


def check(table: Any, doc: dict[str, Any] | None, game: str, facts: Facts | None = None,
          rules: Rules | None = None) -> dict[str, Any]:
    """The verdict on a match: `table` a pyarrow Table as it will be written, `doc` its match document."""
    game = game_id(game)
    rules = rules or GAMES.get(game) or GAMES["session"]
    facts = facts or facts_of(game, doc)
    checks: list[dict[str, Any]] = []

    def add(id_: str, ok: bool | None, text: str, value: Any = None, expected: Any = None) -> None:
        c: dict[str, Any] = {"id": id_, "ok": ok, "text": text}
        if value is not None:
            c["value"] = value
        if expected is not None:
            c["expected"] = expected
        checks.append(c)

    try:
        _look(_Cols(table), rules, facts, add)
    except Exception as e:  # noqa: BLE001  a check that fails must not cost the conversion, and must not say good
        add("check", False, f"The check itself failed: {type(e).__name__}: {e}")
    unknown = [c["id"] for c in checks if c["ok"] is None]
    reasons = [c["text"] for c in checks if c["ok"] is False]
    reasons += [c["text"] for c in checks if c["ok"] is None and c["id"] in REQUIRED]
    return {"v": VERSION, "verdict": "incomplete" if reasons else "good", "reasons": reasons, "unknown": unknown,
            "checks": checks, "game": game or "session", "kit": KIT}


def _look(cols: _Cols, rules: Rules, facts: Facts, add: Any) -> None:
    import numpy as np

    noun = rules.noun
    event = "event" if "event" in cols.names else "Event"
    time = cols.num("time") if "time" in cols.names else cols.num("Time")
    gx, gy, up = cols.num(rules.ground[0]), cols.num(rules.ground[1]), cols.num(rules.up)
    if not cols.n or time is None or gx is None or gy is None:
        add("positions", False, "The table has no rows with a time and a place.", 0)
        add("people", False, f"None of the {noun} are in the table.", 0, len(facts.people) if facts.people else None)
        return
    time = time * rules.tick
    pos = cols.isin(event, rules.position) if rules.position else None
    pos = np.ones(cols.n, bool) if pos is None else pos.copy()
    for name, values in rules.only.items():
        m = cols.isin(name, values)
        if m is not None:
            pos &= m
    for name, values in rules.skip.items():
        m = cols.isin(name, values)
        if m is not None:
            pos &= ~m
    at = np.flatnonzero(pos)

    # People: who is in the rows, against who the replay says took part.
    who = cols.text(rules.who) if rules.who else (np.zeros(cols.n, np.int64), ["own vehicle"])
    if who is None:
        who = (np.zeros(cols.n, np.int64), [""])
    code, names = who
    here = np.unique(code[at]) if len(at) else np.zeros(0, np.int64)
    found = [names[i] for i in here if names[i]]
    if facts.people:
        have = set(found)
        bench = [p for p in dict.fromkeys(facts.bench) if p not in have]
        gone = [p for p in dict.fromkeys(facts.people) if p not in have and p not in bench]
        n = len(set(facts.people) - set(bench))
        hard = [p for p in gone if p not in set(facts.maybe)]
        if hard:
            add("people", False, f"{len(hard)} of {n} {noun} have no position in the table ({_some(hard)}).",
                n - len(gone), n)
        elif gone and not rules.own_view:
            add("people", False, f"{len(gone)} of {n} {noun} are missing.", n - len(gone), n)
        else:
            more = f"; {len(gone)} opponents were never seen by the recording player" if gone else ""
            more += f"; {_some(bench)} never played" if bench else ""
            add("people", True, f"{n - len(gone)} of {n} {noun} are there{more}.", n - len(gone), n)
    elif found:
        known = facts.people is not None
        add("people", True, f"{len(found)} {noun} are there." + ("" if known else " The recording names no roster."),
            len(found))
    else:
        add("people", False, f"None of the {noun} are in the table.", 0)

    # Undecoded data: nothing may be lost; what is only kept whole is counted.
    if facts.lost is None:
        add("undecoded", None, "The converter did not count what it could not read.")
    elif facts.lost > 0:
        add("undecoded", False, f"{facts.lost:,} pieces of the replay were neither read nor kept.", facts.lost, 0)
    else:
        share = round((facts.raw or 0) / facts.seen, 3) if facts.seen else 0.0
        add("undecoded", True, f"Nothing was lost; {share:.0%} is kept whole but not read yet.", share)

    if not len(at):
        add("positions", False, "The table has no positions.", 0)
        add("moving", False, "Nobody moves: there are no positions.", 0)
        return

    # Positions: real numbers, inside the map, not all at the origin.
    x, y, t = gx[at], gy[at], time[at]
    z = up[at] if up is not None else np.zeros(len(at))
    fine = np.isfinite(x) & np.isfinite(y) & np.isfinite(t)
    inside = fine & (np.abs(x) <= rules.reach) & (np.abs(y) <= rules.reach) & ~((x == 0) & (y == 0))
    share = float(inside.mean())
    add("positions", share >= 0.99,
        f"{len(at):,} positions, all inside the map." if share == 1 else
        f"{1 - share:.1%} of {len(at):,} positions are outside the map or empty.", round(share, 4), 1)

    # Movement and speed, per person and life.
    key = code[at].copy()
    for name in rules.track:
        c = cols.text(name)
        if c is not None:
            key = np.unique(key * (len(c[1]) + 1) + c[0][at], return_inverse=True)[1]
    use = np.flatnonzero(inside)
    order = use[np.lexsort((t[use], key[use]))]
    k, ox, oy, oz, ot, oc = key[order], x[order], y[order], np.nan_to_num(z[order]), t[order], code[at][order]
    same = (k[1:] == k[:-1])
    dt = np.diff(ot)
    dist = np.sqrt(np.diff(ox) ** 2 + np.diff(oy) ** 2 + np.diff(oz) ** 2)
    path = np.bincount(oc[1:][same], weights=dist[same], minlength=len(names)) if same.any() else np.zeros(len(names))
    present = [i for i in here if names[i]] or list(here)
    if noun == "players" and len(oc):
        # Somebody seen for a moment only (an enemy in a player's own replay) had no time to move.
        first, last = np.full(len(names), np.inf), np.full(len(names), -np.inf)
        np.minimum.at(first, oc, ot)
        np.maximum.at(last, oc, ot)
        present = [i for i in present if last[i] - first[i] >= 30] or present
    still = [names[i] for i in present if path[i] < rules.step]
    n = len(present)
    moving = n - len(still)
    # Units stand for whole missions (ships at anchor, air defence); people do not.
    enough = moving > 0 if noun != "players" else moving >= 0.7 * n
    add("moving", bool(enough), f"{moving} of {n} {noun} move." if moving else f"None of the {n} {noun} move.", moving, n)
    step = same & (dt > 0.01)
    if step.any():
        fast = step & (dist > rules.speed * np.maximum(dt, 0.05) + rules.step)
        part = float(fast.sum() / step.sum())
        add("speed", part < 0.005, "Speeds are plausible." if part < 0.005 else
            f"{part:.1%} of the movements are faster than anything in the game: positions jump.", round(part, 5), 0)
    else:
        add("speed", None, "Too few positions in a row to tell speeds.")

    # Length: the table spans what the replay holds, without a hole.
    ts = np.unique(np.round(t[fine], 1))
    span = float(ts[-1] - ts[0]) if len(ts) else 0.0
    hole = float(np.diff(ts).max()) if len(ts) > 1 else 0.0
    mins = f"{span / 60:.1f} min"
    if facts.cut:
        add("duration", False, f"The replay is cut short: {facts.cut}.", round(span, 1),
            round(facts.seconds, 1) if facts.seconds else None)
    elif facts.seconds and span < 0.85 * facts.seconds and facts.seconds - span > 60:
        add("duration", False, f"Positions cover {mins} of {facts.seconds / 60:.1f} min.", round(span, 1),
            round(facts.seconds, 1))
    elif facts.until and facts.until - float(ts[-1]) > max(30.0, 0.05 * span):
        add("duration", False, f"The last {(facts.until - float(ts[-1])) / 60:.1f} min of the replay have no positions.",
            round(float(ts[-1]), 1), round(facts.until, 1))
    elif span < 5:
        add("duration", False, f"The table covers only {span:.0f} s.", round(span, 1))
    elif noun == "players" and hole > max(120.0, 0.1 * span):
        add("duration", False, f"Nobody has a position for {hole:.0f} s in the middle.", round(span, 1))
    elif facts.part:
        add("duration", None, f"{mins} covered. {facts.part}", round(span, 1),
            round(facts.seconds, 1) if facts.seconds else None)
    else:
        add("duration", True, f"{mins} covered.", round(span, 1), round(facts.seconds, 1) if facts.seconds else None)

    if rules.kills:
        _kills(cols, event, rules, facts, add)
    if rules.winner:
        _winner(cols, facts, add)


def _sim_kills(cols: _Cols, event: str, rules: Rules, add: Any) -> None:
    """A simulator's kills: a row at the victim or the shooter, both named in columns of their own."""
    kill = cols.isin(event, rules.kill)
    n = int(kill.sum()) if kill is not None else 0
    if not n:
        add("kills", None, "Nobody was shot down, or the recording does not say.", 0)
        return
    sides = [cols.text(c) for c in (rules.killer, rules.victim)]
    full = [cols.n and [bool(v.strip()) for v in c[1]] for c in sides if c is not None]
    both = 0
    if len(full) == 2:
        import numpy as np

        both = int((kill & np.array(full[0])[sides[0][0]] & np.array(full[1])[sides[1][0]]).sum())
    add("kills", both > 0, f"{both} of {n} kills name both killer and victim.", both, n)


def _kills(cols: _Cols, event: str, rules: Rules, facts: Facts, add: Any) -> None:
    if rules.killer:
        _sim_kills(cols, event, rules, add)
        return
    kill, death = cols.isin(event, rules.kill), cols.isin(event, rules.death)
    player, other = cols.text(rules.who), cols.text("other")
    if kill is None or player is None:
        add("kills", False, "The table has no events.", 0)
        return
    blank = [""]

    def named(col: Any, mask: Any) -> int:
        if col is None:
            return 0
        import numpy as np

        full = np.array([v.strip() not in blank for v in col[1]] or [False])
        return int(full[col[0][mask]].sum())

    n_kill, n_death = int(kill.sum()), int(death.sum()) if death is not None else 0
    total = max(n_death, n_kill)
    both = min(named(player, kill), named(other, kill))
    want = facts.deaths
    if "kills" in facts.unread:
        add("kills", False, facts.unread["kills"], both, max(total, want or 0))
    elif want and total < 0.95 * want:
        add("kills", False, f"{want - total} of {want} deaths are missing.", total, want)
    elif not total:
        add("kills", None, "Nobody died, or the replay does not say.", 0)
    elif n_kill and both + facts.nameless < 0.95 * n_kill:
        add("kills", False, f"{n_kill - both} of {n_kill} kills lack the killer or the victim.", both, n_kill)
    elif n_death and named(player, death) < 0.95 * n_death:
        add("kills", False, f"{n_death - named(player, death)} of {n_death} deaths lack the victim.", total, want)
    elif not n_kill:
        add("kills", False, f"{n_death} deaths, but no killer for any of them.", 0, n_death)
    else:
        alone = n_death - n_kill
        add("kills", True, f"{both} kills with killer and victim"
            + (f", {n_kill - both} whose victim the game does not name" if n_kill > both else "") + (f", {alone} deaths without a killer." if alone > 0 else "."), n_kill, want)


def _winner(cols: _Cols, facts: Facts, add: Any) -> None:
    import numpy as np

    won = cols.num("matchWon")
    in_rows = won is not None and bool(np.isfinite(won).any())
    if "winner" in facts.unread and not in_rows:
        add("winner", False, facts.unread["winner"])
        return
    if facts.winner and in_rows:
        add("winner", True, f"Winner known: {facts.winner}.", facts.winner)
    elif in_rows:
        add("winner", True, "Winner known.")
    elif facts.draw:
        add("winner", True, "The match ended in a draw.")
    elif facts.winner:
        add("winner", False, "The winner is known, but not written to the rows, so the viewer cannot tell won from lost.",
            facts.winner)
    elif facts.left_early:
        add("winner", None, "The recording does not show the end, so nobody knows who won.")
    else:
        add("winner", False, "The winner is missing.")


def with_outcome(table: Any, winner: str | None, reason: str = "other", draw: bool = False, team: str = "team") -> Any:
    """
    Who won, on every row of a game without rounds (3DHeat's data-formats page): `won` and `matchWon` (1 the row's team
    won, 0 it lost or drew, empty where nobody knows or the row has no team), `round` 1 and `roundEndReason`. Named in
    the viewer's hints. A table that has the columns already is left alone.
    """
    import numpy as np
    import pyarrow as pa

    if "matchWon" in table.column_names or team not in table.column_names:
        return table
    code, names = _Cols(table).text(team)
    n = table.num_rows
    known = bool(winner) or draw
    of = np.array([-1 if not known or not v else int(not draw and v == winner) for v in names] or [-1], dtype=np.int8)
    won = of[code] if n else np.zeros(0, np.int8)
    col = pa.array(won, type=pa.int8(), mask=won < 0)
    for name, values in (("won", col), ("matchWon", col), ("round", pa.array(np.ones(n, np.int16))),
                         ("roundEndReason", pa.array(["draw" if draw else reason if known else ""] * n,
                                                     pa.string()).dictionary_encode())):
        table = table.append_column(name, values)
    meta = dict(table.schema.metadata or {})
    try:
        hints = json.loads(meta[b"heat3d"])
        extra = hints["columns"].setdefault("extra", [])
        extra += [c for c in ("won", "matchWon", "round", "roundEndReason") if c not in extra]
        meta[b"heat3d"] = json.dumps(hints).encode("utf-8")
    except (KeyError, ValueError, TypeError):
        pass
    return table.replace_schema_metadata(meta)


# --- into the file, and out of it -------------------------------------------------------------------------------------

def recorder_of(doc: dict[str, Any]) -> str:
    """The player whose own recording this is, by the name in the rows; empty for a server's or a spectator's."""
    for p in doc.get("players") or []:
        if isinstance(p, dict) and p.get("name") and (
                p.get("own") or (doc.get("authorUserId") and str(p.get("userId")) == str(doc["authorUserId"]))):
            return str(p["name"])
    return ""


def session_rules(up: str = "y") -> Rules:
    """The rules for a session recorded while a game ran, whose vertical axis is `up` (x, y and z are the others)."""
    ground = tuple(c for c in "xyz" if c != up)
    return replace(GAMES["session"], ground=(ground[0], ground[1]), up=up)


def stamp(table: Any, doc: dict[str, Any] | None, game: str, facts: Facts | None = None, rules: Rules | None = None) -> Any:
    """
    The table with its verdict in the footer metadata; also put into the document as `selfCheck.check`. Call it last,
    just before the table is written: what is checked is what is in the file.
    """
    verdict = check(table, doc, game, facts, rules)
    if doc is not None:
        doc.setdefault("selfCheck", {})["check"] = verdict
        name = recorder_of(doc)
        if name:
            doc.setdefault("recorder", name)
    meta = dict(table.schema.metadata or {})
    meta[KEY.encode()] = json.dumps(verdict, ensure_ascii=False).encode("utf-8")
    return table.replace_schema_metadata(meta)


def stamp_file(path: str | Path, game: str, doc: dict[str, Any] | None = None, facts: Facts | None = None) -> dict[str, Any]:
    """
    The same for a table already on disk, written in pieces: checked, then written again row group by row group with the
    verdict in its footer. Its match document beside it (`<stem>.match.json`), if there is one, is read and gets it too.
    """
    import os

    import pyarrow.parquet as pq

    path = Path(path)
    beside = path.with_name(path.stem + ".match.json")
    mine = doc is None and beside.is_file()
    if mine:
        doc = json.loads(beside.read_text(encoding="utf-8"))
    tmp = path.with_name(path.name + ".checked")
    with pq.ParquetFile(path) as f:
        rules = GAMES.get(game_id(game)) or GAMES["session"]
        have = f.schema_arrow.names
        want = {"time", "Time", "event", "Event", "matchWon", "won", "other", rules.who, rules.up, rules.killer,
                rules.victim, *rules.ground, *rules.track, *rules.only, *rules.skip}
        verdict = check(f.read(columns=[c for c in have if c in want]), doc, game, facts, rules)
        schema = f.schema_arrow
        schema = schema.with_metadata({**(schema.metadata or {}),
                                       KEY.encode(): json.dumps(verdict, ensure_ascii=False).encode("utf-8")})
        with pq.ParquetWriter(tmp, schema, compression="zstd", compression_level=9) as w:
            for i in range(f.num_row_groups):
                w.write_table(f.read_row_group(i).replace_schema_metadata(schema.metadata))
    os.replace(tmp, path)
    if doc is not None:
        doc.setdefault("selfCheck", {})["check"] = verdict
        if mine:
            beside.write_text(json.dumps(doc, indent=1, ensure_ascii=False), encoding="utf-8")
    return verdict


def _open(path: Path) -> list[tuple[Any, dict | None, str]]:
    """The main tables of a file (`.parquet`, or the members of a `.3dheat`) with their document and game."""
    import pyarrow.parquet as pq

    if path.suffix.lower() == ".3dheat":
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            man = json.loads(z.read("manifest.json"))
            tables = [m["name"] for m in man.get("members") or [] if isinstance(m, dict) and m.get("role") == "table"]
            if not tables:
                t = (man.get("roles") or {}).get("table")
                tables = [t] if isinstance(t, str) else list(t or [])
            tables = [t for t in tables if t in names]
            docs = [n for n in names if n.endswith(".match.json")]
            doc = json.loads(z.read(docs[0])) if docs else None
            return [(pq.ParquetFile(io.BytesIO(z.read(t))), doc, str(man.get("game") or "")) for t in tables]
    doc = None
    for beside in (path.with_name(path.stem + ".match.json"), path.with_name("meta.json")):
        if beside.is_file():
            doc = json.loads(beside.read_text(encoding="utf-8"))
            break
    return [(pq.ParquetFile(path), doc, game_of(doc))]


def game_of(doc: dict | None) -> str:
    if not doc:
        return ""
    m = re.fullmatch(r"heat3d-(\w+?)(?:-replay)?-match", str(doc.get("format") or ""))
    return m.group(1) if m else str(doc.get("game") or "")


def read(path: str | Path) -> dict[str, Any] | None:
    """The verdict in a written file's footer (the worst, where it has several tables); None without one."""
    worst = None
    for f, _doc, _game in _open(Path(path)):
        raw = (f.schema_arrow.metadata or {}).get(KEY.encode())
        if raw is None:
            return None
        v = json.loads(raw)
        if worst is None or (worst.get("verdict") == "good" and v.get("verdict") != "good"):
            worst = v
    return worst


def report(path: str | Path, out: Any = None) -> dict[str, Any] | None:
    """One line on stdout for a finished file, read back from it: `HEAT3D_CHECK {"file": ..., ...}`."""
    try:
        verdict = read(path)
    except Exception as e:  # noqa: BLE001  a file that cannot be read back is not good
        verdict = {"v": VERSION, "verdict": "incomplete", "unknown": [], "checks": [], "game": "", "kit": KIT,
                   "reasons": [f"The written file cannot be read back: {type(e).__name__}: {e}"]}
    if verdict is not None:  # ASCII: the line survives any console code page
        print("HEAT3D_CHECK " + json.dumps({"file": str(path), **verdict}), file=out or sys.stdout, flush=True)
    return verdict


SIDECAR = re.compile(r"\.(messages|flight|packets|events|entities|props|units|combatlog|strings|objectives|view|raw|"
                     r"effects)\.parquet$", re.I)


def files(paths: Iterable[str | Path]) -> list[Path]:
    found: list[Path] = []
    for p in map(Path, paths):
        if p.is_dir():
            found += sorted(f for f in p.rglob("*") if f.suffix.lower() in (".parquet", ".3dheat")
                            and not SIDECAR.search(f.name))
        else:
            found.append(p)
    return found


def check_file(path: str | Path, game: str = "") -> dict[str, Any]:
    """Checks a file written earlier, changing nothing."""
    worst: dict[str, Any] | None = None
    for f, doc, g in _open(Path(path)):
        v = check(f.read(), doc, game or g)
        if worst is None or (worst["verdict"] == "good" and v["verdict"] != "good"):
            worst = v
    return worst or {"v": VERSION, "verdict": "incomplete", "reasons": ["The file holds no table."], "unknown": [],
                     "checks": [], "game": game, "kit": KIT}


def main(argv: list[str]) -> int:
    as_json = "--json" in argv
    bad = 0
    for f in files(a for a in argv if a != "--json"):
        try:
            v = check_file(f)
        except Exception as e:  # noqa: BLE001
            v = {"verdict": "incomplete", "reasons": [f"cannot be read: {type(e).__name__}: {e}"], "unknown": []}
        bad += v["verdict"] != "good"
        if as_json:
            print(json.dumps({"file": str(f), **v}))
        else:
            print(f"{v['verdict']:10s} {f.name}" + "".join(f"\n           - {r}" for r in v["reasons"]))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
