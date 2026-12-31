"""The window's languages (app/lang.py): every text the window shows has a German one, with the same values in it."""

import ast
import importlib
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
_cfg = REPO / "standalone.json"
PKG = json.loads(_cfg.read_text(encoding="utf-8"))["spec"].split(".")[0] if _cfg.is_file() else None
APP = REPO / PKG / "app" if PKG else REPO / "app"
if PKG is None:  # in the kit itself
    import sys

    sys.path.insert(0, str(REPO))
lang = importlib.import_module(f"{PKG}.app.lang" if PKG else "app.lang")
GERMAN = importlib.import_module(f"{PKG}.app.lang_de" if PKG else "app.lang_de").TEXTS

#: Which arguments of the window's helpers are texts.
SHOWS = {"tr": (0,), "many": (1, 2), "label": (1,), "button": (1,), "link": (1,), "flash": (0,), "heading": (1, 2),
         "_empty": (0, 1, 2), "dialog": (0,), "check": (1,), "_page": (0, 1), "ask": (0, 1, 2, 3)}
SELF_TEST = {"demo", "exercise", "selftest"}


def constants(node) -> list[str]:
    """The texts an argument can be: itself, or the sides of an `a if x else b` / `a or b`."""
    if isinstance(node, ast.Constant):
        return [node.value] if isinstance(node.value, str) else []
    if isinstance(node, ast.IfExp):
        return constants(node.body) + constants(node.orelse)
    if isinstance(node, ast.BoolOp):
        return [t for v in node.values for t in constants(v)]
    if isinstance(node, ast.BinOp):
        return constants(node.left) + constants(node.right)
    return []


def shown(file: Path) -> tuple[set[str], list[str]]:
    """The texts a file shows, and what is put together with values without the table (f"...")."""
    texts: set[str] = set()
    loose: list[str] = []

    def walk(node) -> None:
        for c in ast.iter_child_nodes(node):
            if isinstance(c, ast.FunctionDef) and c.name in SELF_TEST:
                continue
            if isinstance(c, ast.Call):
                name = c.func.attr if isinstance(c.func, ast.Attribute) else getattr(c.func, "id", "")
                args = [c.args[i] for i in SHOWS.get(name, ()) if i < len(c.args)]
                args += [k.value for k in c.keywords if k.arg in ("text", "title") and name not in ("PhotoImage",)]
                for a in args:
                    texts.update(t for t in constants(a) if re.search(r"[A-Za-z]{2}", t))
                    for f in ast.walk(a):
                        if isinstance(f, ast.JoinedStr) and re.search(r"[A-Za-z]{3}", "".join(
                                v.value for v in f.values if isinstance(v, ast.Constant))):
                            loose.append(f"{file.name}:{f.lineno}")
            walk(c)

    walk(ast.parse(file.read_text(encoding="utf-8")))
    return texts, loose


def test_every_text_of_the_window_is_in_german():
    missing, loose = set(), []
    for name in ("gui.py", "dialogs.py", "update.py", "spec.py", "tray.py"):
        t, f = shown(APP / name)
        missing |= t - set(GERMAN) - set(lang.SWITCH.values())
        loose += f
    assert not missing, f"no German text for: {sorted(missing)}"
    assert not loose, f"texts put together outside tr(): {loose}"


def test_the_german_texts_are_in_use_and_keep_their_values():
    source = "".join(f.read_text(encoding="utf-8") for f in APP.glob("*.py") if f.name != "lang_de.py")
    said = {n.value for f in APP.glob("*.py") if f.name != "lang_de.py"
            for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    assert source and not [k for k in GERMAN if k not in said]
    for en, de in GERMAN.items():
        assert set(re.findall(r"\{\w+\}", de)) <= set(re.findall(r"\{\w+\}", en)), en
        assert de.strip() and de[:1].isspace() == en[:1].isspace(), en


def test_a_language_needs_the_tools_own_texts(monkeypatch):
    monkeypatch.delenv("HEAT3D_LANG", raising=False)
    try:
        assert lang.use("de") == "en" and lang.tr("Close") == "Close"  # the tool has none: no half German window
        own = {"de": {"My job": "Meine Aufgabe"}}
        assert lang.use("de", own) == "de" and lang.other(own) == "en"
        assert (lang.tr("Close"), lang.tr("My job"), lang.tr("C:/a file")) == ("Schließen", "Meine Aufgabe", "C:/a file")
        assert lang.many(1, "{n} map", "{n} maps") == "1 Karte" and lang.many(3, "{n} map", "{n} maps") == "3 Karten"
        assert lang.num(1234.5, 1) == "1.234,5"
        assert lang.use("en", own) == "en" and lang.other(own) == "de" and lang.num(1234.5, 1) == "1,234.5"
        monkeypatch.setattr(lang, "system", lambda: "de")
        assert lang.use(None, own) == "de" and lang.use("system", own) == "de"
        monkeypatch.setenv("HEAT3D_LANG", "en")
        assert lang.use(None, own) == "en"
    finally:
        lang.use("en")
