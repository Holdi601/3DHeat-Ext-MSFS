"""
The window's language. The code is written in English; `tr("English text")` gives the text in the
language in use, `tr("{n} free", n=...)` one with values, `many(n, "{n} map", "{n} maps")` a count.
A text no table knows stays as it is, so names, paths and what a tool reports pass through.

The language is the system's until the user picks one in the window. The command line stays English.
A tool brings the texts of its own pages and jobs as `Spec.texts`; one without them stays English
throughout (no half-translated window).
"""

from __future__ import annotations

import os
import sys

NAMES = {"en": "English", "de": "Deutsch"}
#: What the link that switches to a language says, in that language.
SWITCH = {"en": "In English", "de": "Auf Deutsch"}
_table: dict[str, str] = {}
_now = "en"


def system() -> str:
    """The language the user's system speaks, "en" when there is no table for it."""
    code = ""
    if sys.platform == "win32":
        try:
            import ctypes

            code = {0x07: "de"}.get(ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF, "")
        except (AttributeError, OSError):
            pass
    else:
        code = next((os.environ[v] for v in ("LC_ALL", "LC_MESSAGES", "LANG") if os.environ.get(v)), "")[:2].lower()
    return code if code in NAMES else "en"


def use(choice: str | None, texts: dict[str, dict[str, str]] | None = None) -> str:
    """Speak `choice` (None or "system": the system's language), if the tool has texts for it. Gives the language in use."""
    global _table, _now
    want = choice if choice in NAMES else os.environ.get("HEAT3D_LANG") or system()
    own = (texts or {}).get(want)
    if want == "en" or own is None:
        _table, _now = {}, "en"
    else:
        from . import lang_de

        _table, _now = {**{"de": lang_de.TEXTS}[want], **own}, want
    return _now


def now() -> str:
    return _now


def other(texts: dict[str, dict[str, str]]) -> str | None:
    """The language the window's link switches to; None when the tool speaks only English."""
    return next((c for c in NAMES if c != _now and (c == "en" or c in texts)), None)


def tr(text: str, **values) -> str:
    out = _table.get(text, text)
    return out.format(**values) if values else out


def many(n: int, one: str, more: str, **values) -> str:
    return tr(one if n == 1 else more, n=n, **values)


def num(x: float, digits: int = 0) -> str:
    """1,234.5 in English, 1.234,5 in German."""
    s = f"{x:,.{digits}f}"
    return s.translate(str.maketrans(",.", ".,")) if _now == "de" else s
