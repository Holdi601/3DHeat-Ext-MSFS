"""The window's small windows (app/dialogs.py): release notes as text, the update window's ways, questions."""

import importlib
import json
import queue
import re
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PKG = json.loads((ROOT / "standalone.json").read_text(encoding="utf-8"))["spec"].split(".")[0]
hidden, dialogs, gui, update, spec = (importlib.import_module(f"{PKG}.app.{m}") for m in ("hidden", "dialogs", "gui", "update", "spec"))
hidden.guard()  # no window of a test on the user's screen

NOTES = """<!-- made by hand -->
Needs 3DHeat 1.2 or newer.

## What is new

- **Copies of replays:** World of Warships keeps
  its newest 30 replays; see `copies`
  and [the page](https://example.invalid/copies).
  - only finished ones
* Fixed: _nothing_ blinks, snake_case_names stay

---
### Thanks
"""


def test_release_notes_are_read_not_shown_as_markdown():
    blocks = dialogs.notes_blocks(NOTES)
    assert [(k, d) for k, d, _ in blocks] == [("text", 0), ("head", 2), ("item", 0), ("item", 1), ("item", 0), ("head", 3)]
    assert blocks[2][2].startswith("**Copies of replays:** World of Warships keeps its newest 30 replays; see")
    parts = dialogs.spans(blocks[2][2])
    assert parts[0] == ("Copies of replays:", "b", "") and ("copies", "code", "") in parts
    assert ("the page", "link", "https://example.invalid/copies") in parts
    assert "".join(t for t, _, _ in dialogs.spans(blocks[4][2])) == "Fixed: nothing blinks, snake_case_names stay"
    assert dialogs.spans("see https://github.com/x/y.") == [("see ", "", ""), ("github.com/x/y", "link", "https://github.com/x/y"), (".", "", "")]
    assert dialogs.spans("[local](file:///c:/x)") == [("local", "", "")]  # only the web is opened
    assert dialogs.notes_blocks("") == dialogs.notes_blocks("\n---\n") == []


@pytest.fixture
def app(tmp_path, monkeypatch):
    tk = pytest.importorskip("tkinter")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "appdata"))
    monkeypatch.setenv("HEAT3D_LEVELS", str(tmp_path / "levels"))
    monkeypatch.setenv("HEAT3D_LANG", "en")
    for v in ("HEAT3D_MANAGED", "HEAT3D_AUTO_UPDATE", "HEAT3D_DATA_DIR"):
        monkeypatch.delenv(v, raising=False)
    for again in range(4):
        try:
            root = tk.Tk()
            break
        except tk.TclError as e:  # no display; on Windows now and then one of Tk's own files cannot be read just now
            if again == 3 or "display" in str(e):
                pytest.skip(f"no window: {e}")
            time.sleep(0.5)
    s = spec.Spec("heat3d-fake", "Fake", "Holdi601/3DHeat-Fake", "1.0.0", tools={}, default_tool="", games=[], module="x")
    a = gui.App(root, s, update.Target(s.repo, s.id, s.name, s.version), gui.Model(s), check_updates=False)
    root.update()
    yield a
    root.destroy()


RELEASE = update.Release("2.0.0", "v2.0.0", NOTES, "https://example.invalid/r")


def texts(w):
    if "text" in w.keys() and str(w.cget("text")).strip():
        yield str(w.cget("text"))
    if w.winfo_class() == "Text":
        yield w.get("1.0", "end")
    for c in w.winfo_children():
        yield from texts(c)


def test_the_update_window_is_as_high_as_what_it_says(app):
    long = update.Release("2.0.0", "v2.0.0", "- a line of text that is long enough to need a second line in the box, and some more words\n## Head\n" * 30, "")
    high, none = {}, None
    for name, r in (("notes", RELEASE), ("long", long), ("none", update.Release("2.0.0", "v2.0.0", "", ""))):
        box = app.update_window(r)
        app.root.update()
        said = list(texts(box.win))
        assert "Fake 2.0.0 is available" in said and "You have 1.0.0." in said
        assert not re.search(r"\*\*|^#|\]\(", "\n".join(said), re.M)
        text = [w for w in box.win.winfo_children()[0].winfo_children() if w.winfo_class() == "TFrame"]
        high[name] = text[0].winfo_height() if text else 0
        assert box.win.winfo_height() == box.win.winfo_reqheight()  # nothing cut off, nothing empty
        # one colour from edge to edge
        body = box.win.winfo_children()[0]
        assert (body.winfo_x(), body.winfo_width(), body.winfo_height()) == (0, box.win.winfo_width(), box.win.winfo_height())
        assert body.cget("bg") == box.win.cget("bg") == app.c("bg")
        if name == "long":  # the box ends with a whole line
            t = [w for w in text[0].winfo_children()[0].winfo_children() if w.winfo_class() == "Text"][0]
            x, y, w, h, _ = t.dlineinfo(f"@0,{t.winfo_height() - app.theme.px(2) - 1}")
            assert y + h <= t.winfo_height() - app.theme.px(2) + 1
        none = said
        box.close()
    assert high["none"] == 0 < high["notes"] < high["long"] <= app.theme.px(280)
    assert any("without a description" in t for t in none)


def test_while_the_window_is_closed_the_icon_says_it(app):
    told = []
    app.tray = types.SimpleNamespace(notify=told.append, close=lambda: None, show=lambda *a: None)
    app.root.withdraw()
    app.offer_update(RELEASE)
    assert app.update_win is None and told == ["Fake 2.0.0 is available. Open the window to update."]
    app._tray_action("open")
    app.root.update()
    assert app.update_win.r is RELEASE and app.offered is None
    app.update_win.skip()
    assert app.update_win is None and update.skipped("heat3d-fake") == "2.0.0"


def pump(app, until):
    end = time.time() + 10
    while not until() and time.time() < end:
        app.root.update()
        time.sleep(0.01)
    assert until()


def test_an_update_shows_how_far_it_is_and_why_it_failed(app, monkeypatch):
    go = queue.Queue()
    seen = []

    def apply(target, release, *, restart_args, log, progress):
        progress("download", 5 << 20, 20 << 20)
        go.get(timeout=10)
        progress("download", 20 << 20, 20 << 20)
        progress("check")
        raise RuntimeError("no room")

    monkeypatch.setattr(update, "apply", apply)
    box = app.update_window(RELEASE)
    box.start()
    pump(app, lambda: "Downloading: 5 of 20 MB" in texts(box.win))
    go.put(1)
    pump(app, lambda: box.stage == "failed")
    seen = list(texts(box.win))
    assert "no room" in seen and "Nothing has changed: Fake 1.0.0 goes on as before." in seen and "Try again" in seen
    # Again, and cancelled this time: nothing is said to have failed.
    box.start()
    pump(app, lambda: "Downloading: 5 of 20 MB" in texts(box.win))
    box.close()
    go.put(1)
    pump(app, lambda: app.update_win is None)


def test_a_job_that_runs_is_finished_first(app, monkeypatch):
    started = []
    monkeypatch.setattr(dialogs.UpdateWindow, "start", lambda self, _s=dialogs.UpdateWindow.start: started.append(1) or _s(self))
    monkeypatch.setattr(update, "apply", lambda *a, **k: "done")
    app.proc, app.run = object(), {"kind": "task", "title": "x", "t0": time.time()}
    app.update_window(RELEASE).start()
    assert app.waiting is RELEASE and app.update_win is None and started == [1]
    app._exited(0)
    pump(app, lambda: started == [1, 1])
    assert app.waiting is None


def test_a_question_is_answered_by_its_buttons(app):
    def press(which):
        box = [w for w in app.root.winfo_children() if w.winfo_class() == "Toplevel"][-1]

        def buttons(w):
            return ([w] if w.winfo_class() == "TButton" else []) + [b for c in w.winfo_children() for b in buttons(c)]

        if which is None:
            box.destroy()
        else:
            next(b for b in buttons(box) if b.cget("text") == which).invoke()

    for which, answer in (("Stop and close", True), ("Go on working", False), (None, False)):
        app.root.after(50, press, which)
        assert app.ask("Still working", "A job is still running. Stop it and close?", "Stop and close", "Go on working") is answer
