"""
The user's library: one settings file, `<data>/library/settings.json`, shared by
the 3DHeat app, the Watcher and every extractor's own window. Whoever changes
something changes it for all; there is no second store.

A change is a patch (RFC 7386: None takes a key out) put onto what the file says
at that moment under a lock, so two windows open at once never undo each other's
changes. The app's side is native/crates/library/src/settings.rs; both sides are
held to the same cases (tests/library-rules.json).

What happens to new replays is a rule per game over one default. Deleting
originals is never a default: only a game's own rule can say it.
"""

from __future__ import annotations

import json
import os
import sys
import time
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

from . import paths

KEEP, MOVE, DELETE = "keep", "move", "delete"
OWN = ("watch", "convert", "after", "output", "copy")

# A game's folder in the library's own folder, by its id (the plugins' names; the app's tests compare them).
GAME_FOLDERS = {
    "acrally": "Assetto Corsa Rally",
    "arma3": "Arma 3",
    "assetto-corsa-competizione": "Assetto Corsa Competizione",
    "assetto-corsa-evo": "Assetto Corsa EVO",
    "assettocorsa": "Assetto Corsa",
    "bc2": "Battlefield Bad Company 2",
    "beamng": "BeamNG.drive",
    "bf1": "Battlefield 1",
    "bf1942": "Battlefield 1942",
    "bf2": "Battlefield 2",
    "bf2042": "Battlefield 2042",
    "bf2142": "Battlefield 2142",
    "bf3": "Battlefield 3",
    "bf4": "Battlefield 4",
    "bf6": "Battlefield 6",
    "bfh": "Battlefield Hardline",
    "bfheroes": "Battlefield Heroes",
    "bfv": "Battlefield V",
    "bfvietnam": "Battlefield Vietnam",
    "cs2": "Counter-Strike 2",
    "dcs": "DCS World",
    "deadlock": "Deadlock",
    "dota2": "Dota 2",
    "forza": "Forza Horizon and Forza Motorsport",
    "il2": "IL-2 Sturmovik",
    "lol": "League of Legends",
    "r6": "Rainbow Six Siege",
    "readyornot": "Ready or Not",
    "reforger": "Arma Reforger",
    "squad": "Squad",
    "valorant": "VALORANT",
    "warthunder": "War Thunder",
    "wot": "World of Tanks",
    "wows": "World of Warships",
}


def data_dir() -> Path:
    """The app's data folder: `HEAT3D_DATA_DIR`, else where it always is."""
    given = os.environ.get("HEAT3D_DATA_DIR", "").strip()
    return Path(given) if given else paths.data_dir()


def file() -> Path:
    return data_dir() / "library" / "settings.json"


def _load() -> dict | None:
    """What the file says, None when there is none. One that cannot be read is an error, never "no settings"."""
    last: Exception | None = None
    for _ in range(20):  # a writer puts a new file in place of the old one; Windows may refuse the moment between
        try:
            v = json.loads(file().read_text(encoding="utf-8-sig"))
            if isinstance(v, dict):
                return v
            last = ValueError("not a settings file")
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            last = e
        time.sleep(0.015)
    raise OSError(f"reading {file()}: {last}")


def read() -> dict:
    """The settings as they are now; {} when there are none, or they cannot be read."""
    try:
        return _load() or {}
    except OSError as e:
        print(f"3DHeat library: {e}", file=sys.stderr)
        return {}


def merge(v, patch):
    """RFC 7386: `patch` onto `v`."""
    if not isinstance(patch, dict):
        return deepcopy(patch)
    v = dict(v) if isinstance(v, dict) else {}
    for k, x in patch.items():
        if x is None:
            v.pop(k, None)
        else:
            v[k] = merge(v.get(k), x)
    return v


# ---------------------------------------------------------------------- rules


def default_rule(replays: dict) -> dict:
    d = replays.get("default") or {}
    after = d.get("after", KEEP)
    return {"watch": d.get("watch", True), "convert": d.get("convert", False),
            "after": KEEP if after == DELETE else after, "since": d.get("since"), "copy": d.get("copy", False)}


def rule(replays: dict, game: str) -> dict:
    """What counts for one game now. `since` None: nothing is new yet."""
    g = (replays.get("games") or {}).get(game) or {}
    d = default_rule(replays)
    since = g.get("since")
    after = g.get("after", d["after"])
    return {
        "watch": g.get("watch", d["watch"]), "convert": g.get("convert", d["convert"]), "after": after,
        # Safety copies of a game that deletes its own replays; none where the user wants the originals gone.
        "copy": g.get("copy", d["copy"]) and after != DELETE,
        "folders": list(g.get("folders") or []), "output": g.get("output"),
        "since": d["since"] if since is None else since, "deleteSince": g.get("deleteSince"),
        "own": any(g.get(k) not in (None, []) for k in OWN),
    }


def settle(new: dict, old: dict, now: int) -> dict:
    """After a change from `old`: the stamps of what came on, and no deleting by default."""
    new = deepcopy(new)
    a, b = default_rule(new), default_rule(old)
    a["since"] = None if not (a["watch"] and a["convert"]) else (b["since"] or now) if b["watch"] and b["convert"] else now
    new["default"] = merge(new.get("default"), a)
    games = dict(new.get("games") or {})
    for id in sorted(set(games) | set(old.get("games") or {})):
        was, r = rule(old, id), rule(new, id)
        g = dict(games.get(id) or {})
        on, before = r["watch"] and r["convert"], was["watch"] and was["convert"]
        if not on:
            since = None
        elif before:  # it stays on: what counted before counts on, also where the default's stamp changed
            since = was["since"] if was["since"] != a["since"] else None
        else:
            since = now
        gone = None if r["after"] != DELETE else (was["deleteSince"] or now) if was["after"] == DELETE else now
        for k, v in (("since", since), ("deleteSince", gone)):
            if v is None:
                g.pop(k, None)
            else:
                g[k] = v
        if g:
            games[id] = g
        else:
            games.pop(id, None)
    new["games"] = games
    return new


# ---------------------------------------------------------------------- changes


@contextmanager
def _lock(seconds: float = 10.0):
    """The lock the app holds too while it changes the file; it goes with the program that held it."""
    p = file().with_name("settings.lock")
    p.parent.mkdir(parents=True, exist_ok=True)
    f = open(p, "a+b")
    end = time.monotonic() + seconds
    try:
        while True:
            try:
                f.seek(0)
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > end:
                    raise OSError("the settings are in use by another program") from None
                time.sleep(0.02)
        yield
        if sys.platform == "win32":
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        f.close()


def change(patch: dict) -> dict:
    """Changes only what `patch` names; gives the settings as they are now."""
    with _lock():
        old = _load() or {}
        new = merge(old, patch)
        new["replays"] = settle(new.get("replays") or {}, old.get("replays") or {}, int(time.time() * 1000))
        if new.get("root"):
            new["gameFolders"] = {**GAME_FOLDERS, **(new.get("gameFolders") or {})}
        p = file()
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        with open(tmp, "wb") as f:
            f.write(json.dumps(new, indent=2, ensure_ascii=False).encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        for left in range(40, -1, -1):
            try:
                os.replace(tmp, p)
                break
            except OSError:
                if not left:
                    tmp.unlink(missing_ok=True)
                    raise
                time.sleep(0.015)
        return new


def root_patch(root: Path) -> dict:
    """The patch that makes `root` the library's folder."""
    r = Path(root)
    return {"root": str(r), "setupDone": True, "outputDir": str(r / "Matches"), "levelsDir": str(r / "Levels"),
            "originalsDir": str(r / "Originals"), "libraryDir": str(r / "Originals")}


# ---------------------------------------------------------------------- folders


def game_folder(settings: dict, game: str) -> str:
    """A game's folder: its readable name in a library's root, else its id."""
    if not settings.get("root"):
        return game
    return (settings.get("gameFolders") or {}).get(game) or GAME_FOLDERS.get(game, game)


def originals_dir(game: str) -> Path:
    """Where the library has a game's original replays (the app's rule, `Settings::originals_of`)."""
    s = read()
    base = s.get("originalsDir")
    if not base:
        levels = os.environ.get("HEAT3D_LEVELS")
        out = Path(s["outputDir"]) if s.get("outputDir") else (Path(levels).parent if levels else data_dir()) / "converted"
        base = out.parent / "Originals"
    return Path(base) / game_folder(s, game)


def matches_dir(game: str) -> Path | None:
    """Where the user's library has a game's matches; None when nothing was ever set."""
    s = read()
    own = rule(s.get("replays") or {}, game)["output"]
    if own:
        return Path(own)
    return Path(s["outputDir"]) / game_folder(s, game) if s.get("outputDir") else None


def levels_dir() -> Path | None:
    """The levels folder the user set; None when none is."""
    given = read().get("levelsDir")
    return Path(given) if given else None
