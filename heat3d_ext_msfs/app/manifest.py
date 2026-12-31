"""
What has been extracted, so a game update or a new map pack is noticed and only
the maps it touched are extracted again.

`<levels>/<game>/.heat3d-extract.json` holds per map the extractor version, the
game build, and size, time and SHA-256 of every game file the map was made from.
Comparing an install against it gives each map a state:

- `new`       in the install, never extracted
- `changed`   a source file differs (size or time changed, and its hash too)
- `outdated`  extracted by an older extractor than the game's `output_version`,
              or extracted before there was a manifest and older than its game files
- `current`   nothing to do
- `missing`   extracted once, no longer in the install (reported, never deleted)

Other content (a catalogue, a model pack: `GameSpec.contents`) gets the same
states; its manifest key is `content:<id>`. The items a catalogue lists are
compared too: ids the install holds that the extracted catalogue lacks are
new items (`items` in the status).

An untracked entry (outputs exist, no manifest entry: extracted before
manifests existed) is first asked of the tool (`GameSpec.adopt`): "current"
records it in the manifest (so `status` may write the manifest), "changed"
reports it changed. Without an answer, outputs that are all newer than every
game file they were made from count as `current` with `"untracked": true`
(not recorded); otherwise the entry is `outdated`.

A source whose size and time match the record is taken as unchanged, unless
its time is within RACY_NS of the record (a file rewritten in the same tick
keeps its time): then its hash decides.

An extract is recorded only when its outputs can be installed (`broken_outputs`):
a .glb must be a whole glTF 2.0 binary, any other file must not be empty. An
output already in the levels folder that is empty or broken makes its entry
`changed` (`"broken"` in the status says which file), so it is extracted again.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import struct
from dataclasses import dataclass
from pathlib import Path

from .spec import GameSpec, MapSource

NAME = ".heat3d-extract.json"
STATES = ("new", "changed", "outdated", "current", "missing")
CONTENT = "content:"
#: What the install's items were read from last time, and the items (`install_items`): `<levels>/.heat3d-status/<id>.items.json`.
ITEMS_FILE = ".heat3d-status/{}.items.json"
#: At most this many item ids per kind in `items.new` (the counts are always complete).
ITEM_IDS = 50
#: A source modified this close to (or after) its record is hashed even when size and time match.
RACY_NS = 2_000_000_000
#: A glTF binary starts "glTF", version 2, its total length; then its JSON chunk (length, type "JSON").
GLB_MAGIC = b"glTF"
GLB_JSON = 0x4E4F534A


def entry_key(m: MapSource) -> str:
    """The manifest key: a map's id, `content:<id>` for other content."""
    return m.id if getattr(m, "kind", "map") == "map" else CONTENT + m.id


def _parse(v: str | None) -> tuple[int, ...]:
    core = str(v or "0").strip().lstrip("vV").split("-")[0].split("+")[0]
    out = []
    for part in core.split("."):
        digits = "".join(c for c in part if c.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out)


def older(a: str | None, b: str | None) -> bool:
    x, y = _parse(a), _parse(b)
    w = max(len(x), len(y))
    return x + (0,) * (w - len(x)) < y + (0,) * (w - len(y))


#: Sources at least this big have their hash kept across runs (a game archive of 100 GB takes minutes to hash,
#: once for every map recorded from it).
HASH_CACHE_MIN = 64 << 20
_HASHES: dict[str, str] = {}


def hash_cache_file() -> Path:
    """Where the hashes of big sources are kept: $HEAT3D_HASH_CACHE, else the data folder's cache."""
    from .paths import data_dir

    given = os.environ.get("HEAT3D_HASH_CACHE")
    return Path(given) if given else data_dir() / "cache" / "source-hashes.json"


def _hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def sha256(path: Path) -> str:
    """A file's SHA-256. A big file's is kept by path, size and modification time (in this run, and on disk for
    the next ones) unless it was modified within RACY_NS: a file that changes gets a new time, so a new hash."""
    path = Path(path)
    try:
        st = path.stat()
    except OSError:
        return _hash_file(path)
    key = f"{os.path.normcase(str(path.resolve()))}|{st.st_size}|{st.st_mtime_ns}"
    if key in _HASHES:
        return _HASHES[key]
    import time

    settled = st.st_mtime_ns < time.time_ns() - RACY_NS
    keep = settled and st.st_size >= HASH_CACHE_MIN
    cache_file = hash_cache_file()
    cached: dict = {}
    if keep:
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = {}
        got = cached.get(key) if isinstance(cached, dict) else None
        if isinstance(got, str) and len(got) == 64:
            _HASHES[key] = got
            return got
    digest = _hash_file(path)
    if settled:
        _HASHES[key] = digest
    if keep:
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))  # another run may have added some
        except (OSError, ValueError):
            cached = {}
        if not isinstance(cached, dict):
            cached = {}
        cached[key] = digest
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_file.with_name(f"{cache_file.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(cached, indent=0), encoding="utf-8")
            os.replace(tmp, cache_file)
        except OSError:
            pass
    return digest


class BrokenOutput(ValueError):
    """An extract wrote an output that cannot be installed: the map failed, nothing recorded."""


def broken_output(path: Path, *, parse: bool = True) -> str | None:
    """Why an output cannot be installed, or None (a folder or a missing file: None).

    A .glb needs at least 20 bytes, the glTF magic, version 2, a header length equal to the file
    size and a JSON chunk inside the file that parses (`parse=False`: the chunk is not read, for
    status checks of many files). Any other file only must not be empty."""
    p = Path(path)
    try:
        if not p.is_file():
            return None
        size = p.stat().st_size
        if p.suffix.lower() != ".glb":
            return None if size > 0 else "empty file"
        if size < 20:
            return "empty or broken glTF"
        with open(p, "rb") as f:
            head = f.read(20)
            magic, version, length, clen, ctype = struct.unpack("<4sIIII", head)
            if magic != GLB_MAGIC or version != 2 or length != size or ctype != GLB_JSON or clen > size - 20:
                return "empty or broken glTF"
            if parse:
                json.loads(f.read(clen).decode("utf-8"))
    except (OSError, ValueError, struct.error):  # unreadable, not UTF-8, not JSON
        return "empty or broken glTF"
    return None


def broken_outputs(outputs, levels: Path | None = None, *, parse: bool = True) -> list[str]:
    """`"<file>: <why>, not installed"` for every output `broken_output` refuses (file relative to `levels`)."""
    bad = []
    for o in outputs:
        why = broken_output(Path(o), parse=parse)
        if why:
            try:
                name = Path(o).resolve().relative_to(Path(levels).resolve()).as_posix()
            except (TypeError, ValueError):
                name = Path(o).name
            bad.append(f"{name}: {why}, not installed")
    return bad


def _rel(path: Path, game: Path) -> str:
    try:
        return path.relative_to(game).as_posix()
    except ValueError:
        return path.name


@dataclass
class MapState:
    id: str
    title: str
    state: str
    extracted_version: str | None = None
    note: str = ""
    source: MapSource | None = None
    kind: str = "map"
    #: Outputs exist without a manifest entry and look current by their times (not recorded).
    untracked: bool = False
    #: Installed outputs that are empty or broken (`broken_outputs`): the entry reads `changed`.
    broken: list[str] | None = None

    def as_json(self) -> dict:
        d = {"id": self.id, "title": self.title, "state": self.state, "extracted_version": self.extracted_version}
        if self.untracked:
            d["untracked"] = True
        if self.broken:
            d["broken"] = self.broken
        if self.kind != "map":
            d = {"id": self.id, "kind": self.kind, **{k: v for k, v in d.items() if k != "id"}}
        return d


class Manifest:
    def __init__(self, folder: Path, extractor: str):
        self.folder = Path(folder)
        self.file = self.folder / NAME
        self.extractor = extractor
        self.entries: dict[str, dict] = {}
        #: Entries added by `state_of` (adopted): the caller saves the manifest.
        self.dirty = False
        try:
            data = json.loads(self.file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("entries"), dict):
                self.entries = data["entries"]
        except (OSError, ValueError):
            pass

    def save(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        doc = {"schema": 1, "extractor": self.extractor, "entries": dict(sorted(self.entries.items()))}
        tmp = self.file.with_name(NAME + ".tmp")
        tmp.write_text(json.dumps(doc, indent=1), encoding="utf-8")
        os.replace(tmp, self.file)

    def record(self, game: Path, m: MapSource, outputs: list[Path], version: str, build: str | None,
               levels: Path) -> None:
        sources = {}
        for s in m.sources:
            st = s.stat()
            sources[_rel(s, game)] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": sha256(s)}
        outs = []
        for o in outputs:
            try:
                outs.append(Path(o).resolve().relative_to(Path(levels).resolve()).as_posix())
            except ValueError:
                outs.append(Path(o).name)
        for k in [k for k in self.entries if k.lower() == entry_key(m).lower() and k != entry_key(m)]:
            del self.entries[k]  # the same map recorded under another case
        self.entries[entry_key(m)] = {
            "extractor_version": version,
            "game_build": build,
            "sources": sources,
            "outputs": outs,
            "extracted_at": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if getattr(m, "kind", "map") != "map":
            self.entries[entry_key(m)]["kind"] = m.kind

    def state_of(self, game: Path, m: MapSource, g: GameSpec, out: Path, *, build: str | None = None,
                 levels: Path | None = None) -> MapState:
        kind = getattr(m, "kind", "map")

        def st(state: str, version: str | None = None) -> MapState:
            return MapState(m.id, m.title, state, version, m.note, m, kind)

        e = self.entries.get(entry_key(m))
        if e is None:  # map ids compare in any case (`MP_Alps` is `mp_alps`)
            key = entry_key(m).lower()
            e = next((v for k, v in self.entries.items() if k.lower() == key), None)
        need = g.output_version
        if kind != "map":
            own = (getattr(g, "content_output_versions", None) or {}).get(m.id)
            if own and older(need, own):
                need = own
        if e is None:
            outs = existing_outputs(g, out, m)
            if not outs:
                return st("new")
            bad = broken_outputs(outs, levels if levels is not None else Path(out).parent, parse=False)
            if bad:
                s = st("changed")
                s.broken = bad
                return s
            answer = None
            if g.adopt is not None:
                try:
                    answer = g.adopt(game, m, out)
                except Exception:
                    answer = None
            if isinstance(answer, (tuple, list)) and len(answer) == 2 and answer[1] in ("current", "changed"):
                version, state = (None if answer[0] is None else str(answer[0])), answer[1]
                if state == "changed":
                    return st("changed", version)
                try:
                    self.record(game, m, outs, version, build,
                                levels if levels is not None else Path(out).parent)
                    self.dirty = True
                except OSError:
                    pass
                return st("outdated" if older(version, need) else "current", version)
            if _outputs_newer(outs, m.sources):
                s = st("current")
                s.untracked = True
                return s
            return st("outdated")
        version = e.get("extractor_version")
        base = Path(levels) if levels is not None else Path(out).parent
        bad = broken_outputs([base / o for o in e.get("outputs") or [] if isinstance(o, str)], base, parse=False)
        if bad:
            s = st("changed", version)
            s.broken = bad
            return s
        recorded = e.get("sources") or {}
        now = {_rel(s, game): s for s in m.sources}
        if set(recorded) != set(now):
            return st("changed", version)
        at = _iso_ns(e.get("extracted_at"))
        for rel, s in now.items():
            r = recorded[rel]
            try:
                stat = s.stat()
            except OSError:
                return st("changed", version)
            if (stat.st_size == r.get("size") and stat.st_mtime_ns == r.get("mtime_ns")
                    and (at is None or stat.st_mtime_ns < at - RACY_NS)):
                continue
            # Touched: only the content says whether it changed.
            if stat.st_size != r.get("size") or sha256(s) != r.get("sha256"):
                return st("changed", version)
        if older(version, need):
            return st("outdated", version)
        return st("current", version)

    def last_build(self) -> str | None:
        """The game build recorded by the latest extract, or None."""
        best = None
        for e in self.entries.values():
            if isinstance(e, dict) and e.get("game_build") is not None:
                if best is None or str(e.get("extracted_at") or "") >= str(best.get("extracted_at") or ""):
                    best = e
        return None if best is None else str(best["game_build"])


def _iso_ns(text) -> int | None:
    """`extracted_at` ("...Z", whole seconds) in nanoseconds since the epoch, or None."""
    try:
        t = _dt.datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)
    except (TypeError, ValueError):
        return None
    return int(t.timestamp()) * 1_000_000_000


def _outputs_newer(outputs: list[Path], sources: list[Path]) -> bool:
    """Every output written after every source file changed (a source that cannot be read: False)."""
    try:
        newest_source = max((Path(s).stat().st_mtime_ns for s in sources), default=None)
        oldest_output = min(Path(o).stat().st_mtime_ns for o in outputs)
    except (OSError, ValueError):
        return False
    return newest_source is None or oldest_output > newest_source


def existing_outputs(g: GameSpec, out: Path, m: MapSource) -> list[Path]:
    """Outputs an untracked map or content entry already has (extracted before manifests existed)."""
    found: list[Path] = []
    if g.existing_outputs is not None:
        try:
            found = [Path(p) for p in g.existing_outputs(out, m) if Path(p).exists()]
        except Exception:
            found = []
    if not found and getattr(m, "kind", "map") == "catalog" and (Path(out) / "catalog.json").is_file():
        found = [Path(out) / "catalog.json"]
    return found


def catalog_file_items(out: Path) -> dict[str, list[str]]:
    """The default `extracted_items`: `<out>/catalog.json` items[] by "id" and "kind" (or "category")."""
    try:
        data = json.loads((Path(out) / "catalog.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    items = data.get("items") if isinstance(data, dict) else data
    got: dict[str, set[str]] = {}
    for it in items if isinstance(items, list) else []:
        if isinstance(it, dict) and it.get("id") is not None:
            kind = it.get("kind") or it.get("category") or "item"
            got.setdefault(str(kind), set()).add(str(it["id"]))
    return {k: sorted(v) for k, v in got.items()}


def item_diff(install: dict[str, list[str]] | None, extracted: dict[str, list[str]] | None) -> dict:
    """`items` of the status: counts per kind, the new ids (at most ITEM_IDS per kind), full new/gone counts."""
    inst = {str(k): {str(i) for i in v} for k, v in (install or {}).items()}
    done = {str(k): {str(i) for i in v} for k, v in (extracted or {}).items()}
    new: dict[str, list[str]] = {}
    new_count = gone_count = 0
    for k in sorted(set(inst) | set(done)):
        add = inst.get(k, set()) - done.get(k, set())
        gone_count += len(done.get(k, set()) - inst.get(k, set()))
        if add:
            new_count += len(add)
            new[k] = sorted(add)[:ITEM_IDS]
    return {"install": {k: len(v) for k, v in sorted(inst.items())},
            "extracted": {k: len(v) for k, v in sorted(done.items())},
            "new": new, "new_count": new_count, "gone_count": gone_count}


def install_items(g: GameSpec, game: Path, levels: Path, extractor: str, version: str, build: str | None,
                  contents: list[MapSource]) -> dict[str, list[str]]:
    """The items the install holds, read again only when the game or the tool changed: reading them parses the game's
    whole item lists, which cost most of a check that found nothing new."""
    seen = []
    for s in sorted({str(s) for c in contents for s in c.sources}):
        try:
            st = os.stat(s)
        except OSError:
            continue
        seen.append([s, st.st_size, st.st_mtime_ns])
    if not seen and build is None:
        return g.catalog_items(game) or {}  # nothing says whether it changed
    key = hashlib.sha256(json.dumps([version, str(game), build, seen]).encode("utf-8")).hexdigest()
    f = Path(levels) / ITEMS_FILE.format(extractor)
    try:
        kept = json.loads(f.read_text(encoding="utf-8"))
        kept = kept if isinstance(kept, dict) else {}
    except (OSError, ValueError):
        kept = {}
    last = kept.get(g.key)
    if isinstance(last, dict) and last.get("key") == key and isinstance(last.get("items"), dict):
        return last["items"]
    items = {str(k): sorted({str(i) for i in v}) for k, v in (g.catalog_items(game) or {}).items()}
    if not items:
        return items
    kept[g.key] = {"key": key, "items": items}
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name(f"{f.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(kept), encoding="utf-8")
        os.replace(tmp, f)
    except OSError:
        pass
    return items


def game_status(g: GameSpec, game: Path | None, levels: Path, extractor: str, version: str = "") -> dict:
    """The state of every map of one game, as `status --json` reports it (plus the sources, for extract)."""
    out = Path(levels) / g.subdir if g.subdir else Path(levels)
    doc: dict = {"game": g.key, "label": g.label, "found": game is not None, "build": None, "maps": [],
                 "counts": {s: 0 for s in STATES}, "content": [], "content_counts": {s: 0 for s in STATES},
                 "items": item_diff({}, {}), "build_changed": False}
    states: list[MapState] = []
    cstates: list[MapState] = []
    contents: list[MapSource] = []
    if game is not None:
        if g.build is not None:
            try:
                doc["build"] = g.build(game)
            except Exception:
                doc["build"] = None
        man = Manifest(out, extractor) if g.maps is not None or g.contents is not None else None
        if g.maps is not None:
            maps = g.maps(game)
            states = [man.state_of(game, m, g, out, build=doc["build"], levels=levels) for m in maps]
            ids = {m.id.lower() for m in maps}
            for mid, e in sorted(man.entries.items()):
                if mid.lower() not in ids and not mid.startswith(CONTENT):
                    states.append(MapState(mid, mid, "missing", e.get("extractor_version")))
        if g.contents is not None:
            contents = [c for c in g.contents(game) if getattr(c, "kind", "map") != "map"]
            cstates = [man.state_of(game, c, g, out, build=doc["build"], levels=levels) for c in contents]
            ids = {entry_key(c) for c in contents}
            for key, e in sorted(man.entries.items()):
                if key.startswith(CONTENT) and key not in ids:
                    cid = key[len(CONTENT):]
                    cstates.append(MapState(cid, cid, "missing", e.get("extractor_version"), kind=str(e.get("kind") or "content")))
        if g.catalog_items is not None:
            try:
                install = install_items(g, game, Path(levels), extractor, version, doc["build"], contents)
                done = (g.extracted_items(out) if g.extracted_items is not None else catalog_file_items(out)) or {}
                doc["items"] = item_diff(install, done)
            except Exception as e:  # a catalogue that cannot be read: no item numbers, said why
                doc["items"]["error"] = f"{type(e).__name__}: {e}"
        if man is not None and man.dirty:
            try:
                man.save()  # adopted entries: extracted before manifests, confirmed by the tool
            except OSError:
                pass
        if man is not None and doc["build"] is not None:
            last = man.last_build()
            doc["build_changed"] = last is not None and last != str(doc["build"])
    for s in states:
        doc["counts"][s.state] += 1
    for s in cstates:
        doc["content_counts"][s.state] += 1
    doc["maps"] = [s.as_json() for s in states]
    doc["content"] = [s.as_json() for s in cstates]
    doc["_states"] = states
    doc["_content_states"] = cstates
    return doc
