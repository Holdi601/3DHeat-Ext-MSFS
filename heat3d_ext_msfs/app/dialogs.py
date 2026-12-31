"""
The window's small windows: a text, a question, and "a new version is available" with its notes and its progress.

Each is built out of sight, as high as its content, in one colour from edge to edge, and shown when it is finished.
"""

from __future__ import annotations

import re
import threading
import webbrowser

from . import update
from .lang import tr
from .theme import HeatBar, load_png, title_bar


# ------------------------------------------------------------ release notes
_BULLET = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)")
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_INLINE = re.compile(r"\*\*(?P<b>.+?)\*\*|__(?P<b2>.+?)__|`(?P<code>[^`]+)`|!?\[(?P<text>[^\]]*)\]\((?P<url>[^)\s]+)[^)]*\)"
                     r"|<?(?P<bare>https?://[^\s<>)]+[^\s<>).,;:])>?|(?<![\w*])[*_](?P<i>[^\s*_][^*_]*)[*_](?![\w*])")


def spans(text: str) -> list[tuple[str, str, str]]:
    """A line of Markdown as (text, "" | "b" | "code" | "link", address)."""
    out, at = [], 0
    for m in _INLINE.finditer(text):
        if m.start() > at:
            out.append((text[at:m.start()], "", ""))
        at = m.end()
        if m["b"] or m["b2"]:
            out += [(t, k or "b", u) for t, k, u in spans(m["b"] or m["b2"])]
        elif m["code"]:
            out.append((m["code"], "code", ""))
        elif m["url"] is not None:
            if m["text"] and m["url"].startswith("https://"):
                out.append((m["text"].replace("`", "").replace("**", ""), "link", m["url"]))
            elif m["text"]:
                out.append((m["text"], "", ""))
        elif m["bare"]:
            out.append((re.sub(r"^https?://(www\.)?", "", m["bare"]), "link", m["bare"]))
        elif m["i"]:
            out.append((m["i"], "", ""))
    if at < len(text):
        out.append((text[at:], "", ""))
    return out


def notes_blocks(md: str) -> list[tuple[str, int, str]]:
    """Release notes as ("head" | "item" | "text", depth, one line of text): wrapped lines joined, the rest left out."""
    out: list[list] = []
    fresh = True
    for line in re.sub(r"<!--.*?-->", "", md, flags=re.S).replace("\r", "").split("\n"):
        if not line.strip() or re.match(r"^\s*([-*_]\s*){3,}$", line) or line.strip().startswith("```"):
            fresh = True
        elif m := _HEADING.match(line):
            out.append(["head", len(m[1]), m[2]])
            fresh = True
        elif m := _BULLET.match(line):
            out.append(["item", min(2, len(m[1].expandtabs(4)) // 2), m[3].strip()])
            fresh = False
        elif fresh or not out:
            out.append(["text", 0, line.strip()])
            fresh = False
        else:
            out[-1][2] += " " + line.strip()
    return [tuple(b) for b in out if b[2]]


class Dialogs:
    """Part of the window (gui.py `App`)."""

    update_win = None  #: the window that offers a version, while it is open
    offered = None  #: a version found while the window was closed: shown when it is opened
    waiting = None  #: a version to install when the job that runs has ended

    # --------------------------------------------------------- the frame of all
    def dialog(self, title: str, width: int = 480):
        """A small window, not shown yet, and the frame its content goes in; `show_dialog` when it is built."""
        px = self.theme.px
        win = self.tk.Toplevel(self.root, bg=self.c("bg"))
        win.withdraw()
        win.title(tr(title))
        win.resizable(False, False)
        try:
            win.iconphoto(False, *self._icons)
        except Exception:
            pass
        win.bind("<Escape>", lambda e: win.destroy())
        body = self.frame(win, padx=px(24), pady=px(22))
        body.pack(fill="both", expand=True)
        win.wide = px(width)
        self.frame(body, width=win.wide - 2 * px(24), height=0).pack()  # as wide as it is meant to be
        return win, body

    def show_dialog(self, win) -> None:
        """As high as what is in it, over the middle of the window (or of the screen while that is closed)."""
        win.update_idletasks()
        w, h = win.winfo_reqwidth(), win.winfo_reqheight()
        root = self.root
        if root.winfo_viewable():
            win.transient(root)
            x = root.winfo_rootx() + (root.winfo_width() - w) // 2
            y = root.winfo_rooty() + max(0, (root.winfo_height() - h) // 3)
        else:
            x, y = (win.winfo_screenwidth() - w) // 2, (win.winfo_screenheight() - h) // 3
        x = min(max(0, x), max(0, win.winfo_screenwidth() - w))
        y = min(max(0, y), max(0, win.winfo_screenheight() - h - self.theme.px(60)))
        win.geometry(f"+{x}+{y}")
        title_bar(win, self.theme.dark, self.c("bg"))
        win.deiconify()
        win.lift()

    def retint(self) -> None:
        """The dark/light switch while a small window is open: it closes (none holds anything that would be lost)."""
        for w in self.root.winfo_children():
            if isinstance(w, self.tk.Toplevel) and w is not getattr(self.update_win, "win", None):
                w.destroy()
        if self.update_win is not None:
            self.update_win.redraw()

    def icon(self, size: int = 48):
        """The tool's own icon, the size that comes nearest on this screen."""
        want = self.theme.px(size)
        for s in sorted((48, 64, 128, 256), key=lambda s: (abs(s - want), -s)):
            img = load_png(self.root, f"tool-{s}.png") or load_png(self.root, f"icon-{s}.png")
            if img is not None:
                return img
        return None

    # ------------------------------------------------------- a text, a question
    def text_dialog(self, title: str, text: str) -> None:
        px = self.theme.px
        win, body = self.dialog(title, 560)
        self.label(body, title, size=14, weight="bold", family=self.theme.display, wrap=510).pack(anchor="w", pady=(0, px(12)))
        self._text_box(body, [("text", 0, line) for line in text.split("\n")], plain=True)
        row = self.frame(body)
        row.pack(fill="x", pady=(px(18), 0))
        close = self.button(row, "Close", win.destroy, "Primary")
        close.pack(side="right", ipadx=px(6), ipady=px(3))
        win.bind("<Return>", lambda e: win.destroy())
        self.show_dialog(win)
        close.focus_set()

    def ask(self, title: str, text: str, yes: str, no: str = "Cancel", danger: bool = False) -> bool:
        """A question with two answers; closing it means no. What it does is written on the button."""
        px = self.theme.px
        win, body = self.dialog(title, 420)
        said = [False]

        def answer(v: bool) -> None:
            said[0] = v
            win.destroy()

        self.label(body, title, size=13, weight="bold", family=self.theme.display, wrap=372).pack(anchor="w")
        self.label(body, text, size=10, fg="dim", wrap=372).pack(anchor="w", pady=(px(6), 0))
        row = self.frame(body)
        row.pack(fill="x", pady=(px(20), 0))
        self.button(row, yes, lambda: answer(True), "Danger" if danger else "Primary").pack(side="right", ipadx=px(6), ipady=px(3))
        stay = self.button(row, no, lambda: answer(False), "Secondary")
        stay.pack(side="right", padx=px(8), ipady=px(3))
        self.show_dialog(win)
        stay.focus_set()
        try:
            win.grab_set()
        except self.tk.TclError:  # not on the screen yet: it is a question all the same
            pass
        self.root.wait_window(win)
        return said[0]

    # ------------------------------------------------------------ text with a box
    def _text_box(self, parent, blocks: list[tuple[str, int, str]], *, limit: int = 260, plain: bool = False):
        """Text on a card, as high as it is up to `limit`; beyond that it scrolls."""
        from tkinter import ttk

        px, c, th, win = self.theme.px, self.c, self.theme, parent.winfo_toplevel()
        card = self.card(parent, pad=2)
        card.pack(fill="x")
        inside = self.frame(card, "panel")
        inside.pack(fill="both", expand=True, padx=px(10), pady=px(8))
        t = self.tk.Text(inside, wrap="word", bg=c("panel"), fg=c("text"), bd=0, highlightthickness=0, padx=px(4), pady=px(2),
                         font=th.font(9.5), width=10, height=1, cursor="arrow", spacing2=px(2), selectbackground=c("accent_fill"),
                         selectforeground=c("text"), inactiveselectbackground=c("accent_fill"))
        t.tag_configure("head", font=th.font(10.5, "bold", th.display), spacing1=px(10), spacing3=px(4))
        t.tag_configure("first", spacing1=0)
        t.tag_configure("text", spacing3=0 if plain else px(6))
        for d in range(3):
            left = px(2 + 16 * d)
            t.tag_configure(f"item{d}", lmargin1=left, lmargin2=left + px(14), spacing3=px(5), tabs=(left + px(14),))
        t.tag_configure("dot", foreground=c("accent"))
        t.tag_configure("b", font=th.font(9.5, "bold"))
        t.tag_configure("code", background=c("panel2"))
        t.tag_configure("link", foreground=c("accent"))
        for i, (kind, depth, text) in enumerate(blocks):
            tag = f"item{depth}" if kind == "item" else kind
            tags = (tag, "first") if i == 0 else (tag,)
            if i:
                t.insert("end", "\n")
            if kind == "item":
                t.insert("end", "•\t", (*tags, "dot"))
            for n, (s, style, url) in enumerate([(text, "", "")] if plain else spans(text)):
                extra = (style,) if style and not (style == "b" and kind == "head") else ()
                if style == "link":
                    name = f"link{i}.{n}"
                    t.tag_bind(name, "<Button-1>", lambda e, u=url: webbrowser.open(u))
                    t.tag_bind(name, "<Enter>", lambda e: t.config(cursor="hand2"))
                    t.tag_bind(name, "<Leave>", lambda e: t.config(cursor="arrow"))
                    extra += (name,)
                t.insert("end", s, tags + extra)
        t.config(state="disabled")
        bar = ttk.Scrollbar(inside, orient="vertical", command=t.yview)
        t.config(yscrollcommand=bar.set)
        # How high it is, is known once it has its width: laid out by hand while the window is still out of sight.
        wide, most = win.wide - 2 * px(24) - 2 * px(14), px(limit)

        def down(index: str) -> int:
            n = t.count("1.0", index, "update", "ypixels")
            return int((n[0] if isinstance(n, tuple) else n) or 0)

        for w in (wide, wide - bar.winfo_reqwidth() - px(6)):  # without, then with the bar
            t.place(x=0, y=0, width=w, height=most)
            t.update_idletasks()
            high = down("end") + 2 * px(2)
            if high <= most:
                break
        else:  # the box ends with a whole line, not in the middle of one
            last = f"@0,{most - px(2) - 1}"
            if down(f"{last} + 1 display lines display linestart") + 2 * px(2) > most:
                most = down(f"{last} display linestart") + 2 * px(2)
        t.place_forget()
        inside.pack_propagate(False)
        inside.config(height=min(high, most), width=wide)
        if high > most:
            bar.pack(side="right", fill="y", padx=(px(6), 0))
        t.pack(side="left", fill="both", expand=True)
        return t

    # ------------------------------------------------------------ a new version
    def offer_update(self, r: update.Release) -> None:
        if update.managed():
            self.flash(tr("Version {version} is out. Update it in 3DHeat: Extractors.", version=r.version), "accent", 20)
            return
        if update.auto_wanted(self.spec.id, r.version):
            self.apply_update(r)
            return
        if self.root.state() == "withdrawn" and self.tray is not None:  # working in the background: no window over a game
            self.offered = r
            self.tray.notify(tr("{name} {version} is available. Open the window to update.", name=self.spec.name, version=r.version))
            return
        self.update_window(r)

    def update_window(self, r: update.Release) -> "UpdateWindow":
        self.offered = None
        if self.update_win is not None:
            self.update_win.close()
        self.update_win = UpdateWindow(self, r)
        return self.update_win

    def apply_update(self, r: update.Release) -> None:
        """Without a question (automatic updates): the same window shows how far it is, when the main one is open."""
        self.update_window(r).start()


class UpdateWindow:
    """A new version: what is new, the three answers, then how far the update is."""

    def __init__(self, app, release: update.Release):
        self.app, self.r = app, release
        self.stage = "offer"  # offer | work | failed
        self.why = ""
        self.stop = threading.Event()
        self.win = None
        self.redraw()

    def redraw(self) -> None:
        old, self.win = self.win, None
        getattr(self, f"_{self.stage}")()
        if old is not None:
            old.destroy()

    def close(self) -> None:
        if self.stage == "work":
            if self.stop.is_set() or self.app.update_win is not self:
                return
            self.stop.set()  # the download ends; what already checks or starts the new version goes on
            return
        self._gone()

    def _gone(self) -> None:
        if self.win is not None:
            self.win.destroy()
        if self.app.update_win is self:
            self.app.update_win = None

    # --------------------------------------------------------------- its pages
    def _page(self, headline: str, under: str):
        a, px = self.app, self.app.theme.px
        win, body = a.dialog(headline, 500)
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.bind("<Escape>", lambda e: self.close())
        top = a.frame(body)
        top.pack(fill="x")
        img = a.icon(48)
        if img is not None:
            win.icon = img
            a.tk.Label(top, image=img, bg=a.c("bg"), bd=0).pack(side="left", anchor="n", padx=(0, px(16)))
        words = a.frame(top)
        words.pack(side="left", fill="x", expand=True)
        a.label(words, headline, size=14, weight="bold", family=a.theme.display, wrap=384).pack(anchor="w")
        a.label(words, under, size=10, fg="dim", wrap=384).pack(anchor="w", pady=(px(3), 0))
        self.win = win
        return win, body

    def _offer(self) -> None:
        a, r, px = self.app, self.r, self.app.theme.px
        win, body = self._page(tr("{name} {version} is available", name=a.spec.name, version=r.version),
                               tr("You have {version}.", version=a.spec.version))
        blocks = notes_blocks(r.notes)
        if blocks:
            a.label(body, "What's new", size=10, weight="bold").pack(anchor="w", pady=(px(18), px(6)))
            a._text_box(body, blocks)
        else:
            a.label(body, "This version comes without a description.", size=10, fg="dim").pack(anchor="w", pady=(px(16), 0))
        if a.proc is not None:
            live = a.run.get("kind") == "live"
            a.label(body, "The recording stops for the update and what is recorded so far is kept." if live
                    else "A job is running. The update starts when it has finished.", size=9.5, fg="warn", wrap=452).pack(
                anchor="w", pady=(px(14), 0))
        self._auto(body)
        row = a.frame(body)
        row.pack(fill="x", pady=(px(20), 0))
        now = a.button(row, "Update now", self.start, "Primary")
        now.pack(side="right", ipadx=px(6), ipady=px(3))
        a.button(row, "Later", self.close, "Secondary").pack(side="right", padx=px(8), ipady=px(3))
        a.button(row, "Skip this version", self.skip, "Quiet").pack(side="left", ipady=px(3))
        win.bind("<Return>", lambda e: self.start())
        a.show_dialog(win)
        now.focus_set()

    def _auto(self, body) -> None:
        from tkinter import ttk

        a, px = self.app, self.app.theme.px
        ttk.Checkbutton(body, text=tr("Update automatically from now on"), variable=a.auto_var, style="TCheckbutton",
                        command=lambda: update.set_auto(a.spec.id, a.auto_var.get())).pack(anchor="w", pady=(px(16), 0))
        a.label(body, "New versions then install themselves when the program starts. You can change this in the window at any time.",
                size=9, fg="faint", wrap=426).pack(anchor="w", padx=(px(23), 0), pady=(px(2), 0))

    def _work(self) -> None:
        a, px = self.app, self.app.theme.px
        win, body = self._page(tr("Updating to {version}", version=self.r.version), tr("You have {version}.", version=a.spec.version))
        self.bar = HeatBar(body, a.theme, a.c("bg"), 10)
        self.bar.cv.pack(fill="x", pady=(px(20), px(8)))
        self.bar.busy()
        self.line = a.label(body, "Starting…", size=9.5, fg="dim", wrap=452)
        self.line.pack(anchor="w")
        row = a.frame(body)
        row.pack(fill="x", pady=(px(16), 0))
        self.cancel = a.button(row, "Cancel", self.close, "Secondary")
        self.cancel.pack(side="right", ipady=px(3))
        a.show_dialog(win)

    def _failed(self) -> None:
        a, px = self.app, self.app.theme.px
        win, body = self._page(tr("The update did not work"),
                               tr("Nothing has changed: {name} {version} goes on as before.", name=a.spec.name, version=a.spec.version))
        card = a.card(body, "BadCard", 12)
        card.pack(fill="x", pady=(px(18), 0))
        a.label(card, self.why, size=9.5, bg="bad_fill", wrap=420).pack(anchor="w")
        row = a.frame(body)
        row.pack(fill="x", pady=(px(20), 0))
        again = a.button(row, "Try again", self.start, "Primary")
        again.pack(side="right", ipadx=px(6), ipady=px(3))
        a.button(row, "Close", self.close, "Secondary").pack(side="right", padx=px(8), ipady=px(3))
        if self.r.url.startswith("https://"):
            a.button(row, "Open download page", lambda: webbrowser.open(self.r.url), "Quiet").pack(side="left", ipady=px(3))
        a.show_dialog(win)
        again.focus_set()

    # --------------------------------------------------------------- the answers
    def skip(self) -> None:
        update.skip(self.app.spec.id, self.r.version)
        self._gone()

    def start(self) -> None:
        a = self.app
        if a.proc is not None:  # first the job that runs: a recording is ended, anything else is waited for
            a.waiting = self.r
            if a.run.get("kind") == "live":
                a.stop()
            else:
                a.flash("The update starts when the job has finished.", "accent", 20)
            self._gone()
            return
        a.waiting = None
        self.stop.clear()
        self.stage = "work"
        self.redraw()
        frozen = update.frozen()

        def tell(stage: str, done: int = 0, total: int = 0) -> None:
            if self.stop.is_set() and stage == "download":
                raise RuntimeError("cancelled")
            a.events.put(("updating", (self, stage, done, total)))

        def work() -> None:
            try:
                update.apply(a.target, self.r, restart_args=[] if frozen else None, log=lambda s: a.events.put(("log", s)), progress=tell)
                a.events.put(("updating", (self, "ready", 0, 0)))
            except Exception as e:  # noqa: BLE001 - whatever it was, the window says that nothing changed
                a.events.put(("updating", (self, "cancelled" if self.stop.is_set() and str(e) == "cancelled" else "failed",
                                           str(e) or type(e).__name__, 0)))

        threading.Thread(target=work, daemon=True).start()

    def progress(self, stage: str, done, total) -> None:
        """From the update's thread, through the window's events (`App.pump`)."""
        a = self.app
        if stage == "cancelled":
            self._gone()
            a.flash("The update was cancelled.", "dim")
        elif stage == "failed":
            self.why, self.stage = done, "failed"
            self.redraw()
        elif self.stage != "work":
            return
        elif stage == "download":
            if total:
                self.bar.set(0.9 * done / total)
                self.line.config(text=tr("Downloading: {done} of {total} MB", done=done >> 20, total=max(1, total >> 20)))
            else:
                self.line.config(text=tr("Downloading…"))
        else:
            self.cancel.state(["disabled"])
            self.bar.set({"check": 0.92, "try": 0.95, "ready": 1.0}.get(stage, 0.9))
            if stage != "ready":
                self.line.config(text=tr("Checking the download…") if stage == "check" else tr("Trying the new version…"))
            elif update.frozen():
                self.line.config(text=tr("Done. The new version starts now…"))
                a.root.after(800, a.leave_for_update)
            else:
                self.line.config(text=tr("Done. Close the program and start it again."))
                self.stage = "offer"
