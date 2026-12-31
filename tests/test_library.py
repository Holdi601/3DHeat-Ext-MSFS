"""The user's library as the tools see it: the same rules as the app's, one settings file for all, and the folders that follow from it."""

from __future__ import annotations

import importlib
import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if (ROOT / "standalone.json").is_file():
    PKG = json.loads((ROOT / "standalone.json").read_text(encoding="utf-8"))["spec"].split(".")[0] + "."
else:  # the kit itself
    PKG = ""
    sys.path.insert(0, str(ROOT))
library = importlib.import_module(f"{PKG}app.library")
paths = importlib.import_module(f"{PKG}app.paths")
CASES = json.loads((ROOT / "tests" / "library-rules.json").read_text(encoding="utf-8"))["cases"]


@pytest.fixture(autouse=True)
def _own_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("HEAT3D_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("HEAT3D_LEVELS", raising=False)


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_the_shared_cases(case):
    now: dict = {}
    for s in case["steps"]:
        now = library.settle(library.merge(now, s["patch"]), now, s["now"])
        for game, want in s["rules"].items():
            got = library.rule(now, game)
            assert {k: got[k] for k in want} == want, f"{game} after {s['patch']}"


def test_two_windows_change_different_things():
    def window(k):
        for _ in range(4):
            library.change({"replays": {"games": {f"g{k}": {"convert": True}}}})

    all = [threading.Thread(target=window, args=(k,)) for k in range(6)]
    [t.start() for t in all]
    [t.join() for t in all]
    library.change({"newer": {"x": 1}})
    s = library.change({"maxJobs": 2})
    assert len(s["replays"]["games"]) == 6 and s["newer"] == {"x": 1}
    assert not list(library.file().parent.glob("*.tmp"))


def test_a_broken_file_is_never_written_over():
    library.file().parent.mkdir(parents=True)
    library.file().write_text("{ half")
    with pytest.raises(OSError):
        library.change({"maxJobs": 1})
    assert library.file().read_text() == "{ half" and library.read() == {}


def test_the_folders_follow_the_library(tmp_path, monkeypatch):
    data = tmp_path / "data"
    assert paths.converted_dir("cs2") == data / "converted" / "cs2"
    root = tmp_path / "My library"
    library.change(library.root_patch(root))
    assert paths.converted_dir("cs2") == root / "Matches" / "Counter-Strike 2"
    assert paths.converted_dir("a-new-game") == root / "Matches" / "a-new-game"
    assert paths.levels_dir() == root / "Levels"
    # One game with a folder of its own.
    library.change({"replays": {"games": {"cs2": {"output": str(tmp_path / "demos")}}}})
    assert paths.converted_dir("cs2") == tmp_path / "demos"
    # The app names the levels folder to the tools it starts.
    monkeypatch.setenv("HEAT3D_LEVELS", str(tmp_path / "named"))
    assert paths.levels_dir() == tmp_path / "named"


def test_without_a_root_the_folders_keep_the_games_ids(tmp_path):
    library.change({"outputDir": str(tmp_path / "old"), "setupDone": True})
    assert paths.converted_dir("cs2") == tmp_path / "old" / "cs2"
