"""The install guard: an empty or broken .glb (or any other empty output) is never recorded as extracted, an
entry whose installed .glb is empty or broken reads `changed`. Synthetic files only."""

from __future__ import annotations

import importlib
import json
import struct
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = json.loads((ROOT / "standalone.json").read_text(encoding="utf-8"))["spec"].split(".")[0]
app_entry = importlib.import_module(f"{PKG}.app.entry")
app_manifest = importlib.import_module(f"{PKG}.app.manifest")
app_spec = importlib.import_module(f"{PKG}.app.spec")

BROKEN = "empty or broken glTF"


def glb(doc=None, payload: bytes = b"") -> bytes:
    """A tiny glTF 2.0 binary: a JSON chunk, and a BIN chunk when `payload` is given."""
    js = json.dumps(doc if doc is not None else {"asset": {"version": "2.0"}}).encode("utf-8")
    js += b" " * (-len(js) % 4)
    body = struct.pack("<II", len(js), 0x4E4F534A) + js
    if payload:
        b = payload + b"\0" * (-len(payload) % 4)
        body += struct.pack("<II", len(b), 0x004E4942) + b
    return struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body


def test_broken_output_judges_each_kind(tmp_path):
    def f(name: str, data: bytes) -> Path:
        p = tmp_path / name
        p.write_bytes(data)
        return p

    good = glb(payload=b"\1\2\3")
    check = app_manifest.broken_output
    assert check(f("good.glb", good)) is None
    assert check(f("empty.glb", b"")) == BROKEN
    assert check(f("short.glb", good[:19])) == BROKEN
    assert check(f("truncated.glb", good[:-4])) == BROKEN  # header length no longer the file size
    assert check(f("magic.glb", b"gltf" + good[4:])) == BROKEN
    assert check(f("v1.glb", good[:4] + struct.pack("<I", 1) + good[8:])) == BROKEN
    bad_json = glb({"asset": {"version": "2.0"}}).replace(b'"asset"', b'{asset"')
    assert check(f("json.glb", bad_json)) == BROKEN
    assert check(tmp_path / "json.glb", parse=False) is None  # the light status check reads only the header
    assert check(f("empty.json", b"")) == "empty file"
    assert check(f("table.parquet", b"PAR1")) is None
    assert check(tmp_path / "missing.glb") is None
    assert check(tmp_path) is None
    assert app_manifest.broken_outputs([tmp_path / "empty.glb", tmp_path / "good.glb"], tmp_path) == [
        f"empty.glb: {BROKEN}, not installed"]


def fake_game(tmp_path: Path, writes: dict):
    """A game with maps alpha and bravo whose extract writes `writes[id]` to `<out>/<id>/<id>.glb`."""
    game = tmp_path / "game"
    (game / "maps").mkdir(parents=True)
    for m in ("alpha", "bravo"):
        (game / "maps" / f"{m}.map").write_bytes(m.encode())

    def maps(root: Path):
        return [app_spec.MapSource(p.stem, p.stem.title(), [p]) for p in sorted((root / "maps").glob("*.map"))]

    def extract(root: Path, m, out: Path, log):
        dest = out / m.id / f"{m.id}.glb"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(writes[m.id])
        return [dest]

    g = app_spec.GameSpec("fake", "Fake Game", lambda given: game, subdir="fake", maps=maps, extract=extract,
                          existing_outputs=lambda out, m: [out / m.id / f"{m.id}.glb"], output_version="1.0.0")
    return game, g


def extract_all(g, game: Path, levels: Path):
    st = app_manifest.game_status(g, game, levels, "heat3d-fake")
    jobs = [(g, game, m, None, False) for m in st["_states"]]
    return app_entry.run_jobs(_Spec(), levels, jobs, lambda d: None, lambda s: None)


class _Spec:
    id = "heat3d-fake"
    version = "1.0.0"


def test_a_broken_glb_is_not_recorded_and_reads_changed(tmp_path):
    levels = tmp_path / "levels"
    writes = {"alpha": glb(), "bravo": glb()}
    game, g = fake_game(tmp_path, writes)
    done, failed = extract_all(g, game, levels)
    assert done == ["alpha", "bravo"] and failed == []
    man = app_manifest.Manifest(levels / "fake", "heat3d-fake")
    before = dict(man.entries["bravo"])

    writes["alpha"] = glb()[:-6]  # truncated
    writes["bravo"] = b""  # the 0-byte level
    done, failed = extract_all(g, game, levels)
    assert done == []
    assert failed == [{"id": "alpha", "detail": f"fake/alpha/alpha.glb: {BROKEN}, not installed"},
                      {"id": "bravo", "detail": f"fake/bravo/bravo.glb: {BROKEN}, not installed"}]
    man = app_manifest.Manifest(levels / "fake", "heat3d-fake")
    assert man.entries["bravo"] == before  # the record of the good extract stays

    st = app_manifest.game_status(g, game, levels, "heat3d-fake")
    by = {m["id"]: m for m in st["maps"]}
    assert by["bravo"]["state"] == "changed" and by["bravo"]["broken"] == [f"fake/bravo/bravo.glb: {BROKEN}, not installed"]
    assert by["alpha"]["state"] == "changed"

    writes["alpha"] = writes["bravo"] = glb()
    assert extract_all(g, game, levels) == (["alpha", "bravo"], [])
    st = app_manifest.game_status(g, game, levels, "heat3d-fake")
    assert [m["state"] for m in st["maps"]] == ["current", "current"] and "broken" not in st["maps"][0]


def test_an_untracked_broken_glb_reads_changed(tmp_path):
    levels = tmp_path / "levels"
    game, g = fake_game(tmp_path, {})
    for m, data in (("alpha", b""), ("bravo", glb())):
        (levels / "fake" / m).mkdir(parents=True)
        (levels / "fake" / m / f"{m}.glb").write_bytes(data)
    st = app_manifest.game_status(g, game, levels, "heat3d-fake")
    by = {m["id"]: m for m in st["maps"]}
    assert by["alpha"]["state"] == "changed" and by["alpha"]["broken"]
    assert by["bravo"]["state"] in ("current", "outdated") and "broken" not in by["bravo"]
