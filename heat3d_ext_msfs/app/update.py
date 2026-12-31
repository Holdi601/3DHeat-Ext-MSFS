"""
Updates: a newer published GitHub release is announced with its notes, and
applied only when the user says so - or by itself when the user chose
automatic updates (`--auto-update`, the GUI's "Update automatically", which is
`"auto_update": true` in the tool's settings file, or `HEAT3D_AUTO_UPDATE=1`).
"Skip this version" is remembered in the same file.

A standalone copy (the downloaded executable) is replaced by the release's
archive for this platform, after its SHA-256 matched the release's
`SHA256SUMS` and the digest GitHub reports for the file. A copy the 3DHeat
app installed (`HEAT3D_MANAGED=1`) is updated by the app, not by itself. A
checkout or pip install is updated the way the tool always did (`apply_source`).
The check costs one request every few hours at most and never stops a tool:
offline, it carries on with the version it has. `HEAT3D_NO_UPDATE=1` turns it off.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import paths
from .lang import tr
from .spec import load_settings, save_settings

CHECK_EVERY = 6 * 3600
TIMEOUT = 5.0
DOWNLOAD_TIMEOUT = 60.0
_ALLOWED_HOSTS = ("api.github.com", "github.com", "objects.githubusercontent.com",
                  "release-assets.githubusercontent.com", "codeload.github.com")


@dataclass
class Release:
    version: str
    tag: str
    notes: str
    url: str
    archive: str = ""
    #: asset name -> {"url": ..., "digest": "sha256:<hex>" or ""}
    assets: dict = field(default_factory=dict)


@dataclass
class Target:
    """The tool being updated."""

    repo: str
    tool_id: str
    name: str
    version: str
    #: How a checkout / pip install / source copy is updated (the tool's own code); None: not possible.
    apply_source: Callable[[Release], str] | None = None


def parse(version: str) -> tuple[int, ...]:
    core = str(version).strip().lstrip("vV").split("-")[0].split("+")[0]
    out = []
    for part in core.split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out)


def is_newer(candidate: str, current: str) -> bool:
    a, b = parse(candidate), parse(current)
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) > b + (0,) * (width - len(b))


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() not in ("", "0", "false", "no", "off")


def disabled() -> bool:
    return _flag("HEAT3D_NO_UPDATE")


def managed() -> bool:
    return _flag("HEAT3D_MANAGED")


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


#: Set by `--auto-update` on the command line, for this run.
AUTO_THIS_RUN = False


def auto_enabled(tool_id: str) -> bool:
    return AUTO_THIS_RUN or _flag("HEAT3D_AUTO_UPDATE") or bool(load_settings(tool_id).get("auto_update"))


def set_auto(tool_id: str, on: bool) -> None:
    s = load_settings(tool_id)
    s["auto_update"] = bool(on)
    save_settings(tool_id, s)


def skip(tool_id: str, version: str) -> None:
    s = load_settings(tool_id)
    s["skip_version"] = version
    save_settings(tool_id, s)


def skipped(tool_id: str) -> str | None:
    v = load_settings(tool_id).get("skip_version")
    return str(v) if v else None


def _check_url(url: str) -> None:
    from urllib.parse import urlparse

    u = urlparse(url)
    if u.scheme != "https" or (u.hostname or "") not in _ALLOWED_HOSTS:
        raise RuntimeError(f"refusing to download from {u.hostname or url}")


class _Redirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _get(url: str, *, ua: str, timeout: float = TIMEOUT, accept: str = "application/vnd.github+json",
         progress: Callable[[int, int], None] | None = None) -> bytes:
    _check_url(url)
    opener = urllib.request.build_opener(_Redirects())
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": accept})
    with opener.open(req, timeout=timeout) as r:
        if progress is None:
            return r.read()
        total, parts, done = int(r.headers.get("Content-Length") or 0), [], 0
        while part := r.read(1 << 18):
            parts.append(part)
            done += len(part)
            progress(done, total)
        return b"".join(parts)


def _cache(repo: str) -> Path:
    return paths.data_dir() / "update-check" / f"{repo.split('/')[-1]}.json"


def latest(target: Target, *, use_cache: bool = True) -> Release | None:
    """The newest published release (drafts are never seen), or None when it cannot be found out."""
    cache = _cache(target.repo)
    if use_cache:
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if time.time() - float(data.get("checked", 0)) < CHECK_EVERY:
                r = data.get("release")
                return Release(**r) if r else None
        except (OSError, ValueError, TypeError):
            pass
    try:
        info = json.loads(_get(f"https://api.github.com/repos/{target.repo}/releases/latest",
                               ua=f"{target.tool_id}-updater"))
        release = Release(
            version=str(info["tag_name"]).lstrip("vV"),
            tag=str(info["tag_name"]),
            notes=str(info.get("body") or ""),
            url=str(info.get("html_url") or ""),
            archive=str(info.get("zipball_url") or ""),
            assets={str(a["name"]): {"url": str(a["browser_download_url"]), "digest": str(a.get("digest") or "")}
                    for a in info.get("assets", []) if "name" in a and "browser_download_url" in a},
        )
    except urllib.error.HTTPError as e:
        release = None
        if e.code != 404:  # 404: nothing published yet, cached like an answer
            return None
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"checked": time.time(), "release": release.__dict__ if release else None}),
                         encoding="utf-8")
    except OSError:
        pass
    return release


def available(target: Target, *, use_cache: bool = True, include_skipped: bool = False) -> Release | None:
    """A release newer than this copy (and not skipped, unless asked), or None."""
    if disabled():
        return None
    r = latest(target, use_cache=use_cache)
    if not r or not is_newer(r.version, target.version):
        return None
    if not include_skipped and skipped(target.tool_id) == r.version:
        return None
    return r


# ------------------------------------------------------------ verification


def asset_name(tool_id: str, version: str, platform: str | None = None) -> str:
    platform = platform or paths.platform_key()
    ext = "zip" if platform.startswith("windows") else "tar.gz"
    return f"{tool_id}-{version}-{platform}.{ext}"


def parse_sums(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) == 2 and len(parts[0]) == 64:
            out[parts[1].lstrip("*")] = parts[0].lower()
    return out


def verify(blob: bytes, name: str, sums: dict[str, str], digest: str = "") -> str:
    """The blob's SHA-256 when it matches SHA256SUMS (and GitHub's digest when given); raises otherwise."""
    got = hashlib.sha256(blob).hexdigest()
    want = sums.get(name)
    if not want:
        raise RuntimeError(f"{name} is not in SHA256SUMS")
    if got != want:
        raise RuntimeError(f"{name}: SHA-256 {got} does not match SHA256SUMS ({want})")
    if digest:
        algo, _, hexd = digest.partition(":")
        if algo.lower() == "sha256" and hexd.lower() != got:
            raise RuntimeError(f"{name}: SHA-256 does not match the digest GitHub reports")
    return got


def _safe_member(name: str, top: str) -> bool:
    n = name.replace("\\", "/")
    if n.startswith("/") or (len(n) > 1 and n[1] == ":"):
        return False
    parts = [p for p in n.split("/") if p not in ("", ".")]
    return bool(parts) and parts[0] == top and ".." not in parts


def unpack(blob: bytes, name: str, into: Path, top: str) -> Path:
    """Unpack a verified archive into `into`; every member must lie under `top/`. Returns `into/top`."""
    import io

    into.mkdir(parents=True, exist_ok=True)
    if name.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            for info in z.infolist():
                if not _safe_member(info.filename, top):
                    raise RuntimeError(f"archive member outside {top}/: {info.filename}")
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    raise RuntimeError(f"archive member is a link: {info.filename}")
            z.extractall(into)
    else:
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as t:
            for m in t.getmembers():
                if not _safe_member(m.name, top) or not (m.isfile() or m.isdir()):
                    if m.issym() and _safe_member(m.name, top):
                        # a link inside the folder may point only inside it
                        target = (Path(m.name).parent / m.linkname).as_posix()
                        if not m.linkname.startswith("/") and _safe_member(os.path.normpath(target).replace("\\", "/"), top):
                            continue
                    raise RuntimeError(f"archive member not allowed: {m.name}")
            try:
                t.extractall(into, filter="tar")
            except TypeError:  # Python without extraction filters
                t.extractall(into)
    return into / top


# ------------------------------------------------------------------- apply


def install_dir() -> Path:
    """The standalone copy's folder (`<id>/`, holding the executable)."""
    return Path(sys.executable).resolve().parent


def app_folder(here: Path) -> Path | None:
    """The tool's folder in the 3DHeat app's extractors (`<id>/current` names the version, `<id>/<version>/<id>/`
    holds the program), when this copy lies there; None elsewhere."""
    root = here.parent.parent
    if (root / "current").is_file() and root.name == here.name and here.parent.name[:1].isdigit():
        return root
    return None


def apply(target: Target, release: Release, *, restart_args: list[str] | None = None, log=print,
          progress: Callable[..., None] = lambda stage, done=0, total=0: None) -> str:
    """
    Bring this copy to `release`. Returns what was done; raises RuntimeError when it cannot, and then nothing has
    changed. A standalone copy is replaced as a whole: the release's package for this system is fetched, checked,
    laid beside this copy and started once (`--version`); only a program that says it is the new version takes the
    old one's place. On Windows that happens when this process has ended, so the answer says what will be;
    `arrived` tells the next start how it went. `progress(stage, done, total)`: "download" with bytes, "check", "try".
    """
    if not frozen():
        if target.apply_source is None:
            raise RuntimeError(f"update from {release.url}")
        return target.apply_source(release)
    if managed():
        raise RuntimeError(tr("This copy is kept by the 3DHeat app: update it there, under Extractors."))
    name = asset_name(target.tool_id, release.version)
    asset = release.assets.get(name)
    sums_asset = release.assets.get("SHA256SUMS")
    if not asset or not sums_asset:
        raise RuntimeError(tr("Version {version} has no package for this system.", version=release.version))
    here = install_dir()
    kept = app_folder(here)
    base = kept or here.parent
    if kept is not None and _read(kept / "current") == release.version:
        raise RuntimeError(tr("3DHeat has version {version} already: start it from there.", version=release.version))
    if os.name == "nt" and kept is None:
        others = _others_running(here)
        if others:
            raise RuntimeError(tr("{name} is running a second time. Close its other window and the icon by the clock, then try again.",
                                  name=target.name))
    ua = f"{target.tool_id}-updater"
    try:
        sums = parse_sums(_get(sums_asset["url"], ua=ua, timeout=DOWNLOAD_TIMEOUT, accept="application/octet-stream").decode("utf-8", "replace"))
        log(tr("downloading {file}", file=name))
        blob = _get(asset["url"], ua=ua, timeout=DOWNLOAD_TIMEOUT, accept="application/octet-stream",
                    progress=lambda done, total: progress("download", done, total))
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(tr("The download did not finish: {error}", error=getattr(e, "reason", None) or e)) from e
    progress("check")
    verify(blob, name, sums, asset.get("digest", ""))
    log(tr("checksum verified"))
    staging = base / f".{target.tool_id}-{release.version}-new"
    shutil.rmtree(staging, ignore_errors=True)
    try:
        try:
            new = unpack(blob, name, staging, target.tool_id)
        except OSError as e:  # a folder this account may not write to, a full drive
            raise RuntimeError(f"{base}: {e.strerror or e}") from e
        exe = new / (target.tool_id + (".exe" if os.name == "nt" else ""))
        if not exe.is_file():
            raise RuntimeError(tr("The package holds no program."))
        if kept is not None and _needs_app(new) != _needs_app(here):
            raise RuntimeError(tr("Version {version} needs a newer 3DHeat. Update 3DHeat first, then this program under Extractors.",
                                  version=release.version))
        log(tr("trying the new version"))
        progress("try")
        try:
            _prove(exe, target.tool_id, release.version)
        except RuntimeError:
            _failed(target.tool_id, release.version)
            raise
        try:
            if kept is not None:
                _switch(target, release, here, new, staging, kept, restart_args)
            else:
                _swap(target, release, here, new, staging, restart_args)
        except OSError as e:
            raise RuntimeError(f"{here}: {e.strerror or e}") from e
    except RuntimeError:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    if restart_args is not None:
        return tr("Version {version} is ready and starts now.", version=release.version)
    if os.name == "nt" and kept is None:
        return tr("Version {version} is ready and takes its place when this program has ended.", version=release.version)
    return tr("Updated to version {version}.", version=release.version)


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return ""


def _needs_app(folder: Path) -> str:
    """The version of the 3DHeat app a copy asks for (its plugin.json)."""
    try:
        return str(json.loads(_read(folder / "plugin.json") or "{}").get("app") or "")
    except (ValueError, AttributeError):
        return ""


def _clean_env() -> dict:
    """For a packaged program started by another one: PyInstaller must not hand it this program's folder."""
    return dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")


def _prove(exe: Path, tool_id: str, version: str) -> None:
    """The new program starts on this computer and says it is the new version; RuntimeError otherwise."""
    try:
        r = subprocess.run([str(exe), "--version"], env=dict(_clean_env(), HEAT3D_NO_UPDATE="1"), cwd=tempfile.gettempdir(),
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=180,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        said = r.stdout.decode("utf-8", "replace").split()
    except subprocess.TimeoutExpired:
        raise RuntimeError(tr("Version {version} does not start on this computer.", version=version)) from None
    except OSError as e:
        raise RuntimeError(tr("Version {version} does not start on this computer.", version=version) + f" ({e.strerror or e})") from e
    if said[:2] != [tool_id, version]:
        raise RuntimeError(tr("Version {version} does not start on this computer.", version=version) + f" (code {r.returncode})")


def _others_running(here: Path) -> int:
    """Windows: how many other processes run a program from `here` (their files cannot be replaced)."""
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32")
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    pids = (wintypes.DWORD * 8192)()
    got = wintypes.DWORD()
    if not k.K32EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(got)):
        return 0
    inside = os.path.normcase(str(here)) + os.sep
    n = 0
    for pid in pids[: got.value // 4]:
        if not pid or pid == os.getpid():
            continue
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION: its name only
        if not h:
            continue
        buf = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buf))
        if k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            n += os.path.normcase(buf.value).startswith(inside)
        k.CloseHandle(h)
    return n


# How an update went is told by the next start: `<id>.pending.json` names the version that was put in place and its
# folder. The new program takes the note away when it has started. The Windows script renames it to `.failed` when it
# had to put the old program back.


def _note(tool_id: str) -> Path:
    return paths.data_dir() / "update-check" / f"{tool_id}.pending.json"


def _write_note(target: Target, release: Release, was: Path, to: Path) -> Path:
    p = _note(target.tool_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    _failed_note(p).unlink(missing_ok=True)
    p.write_text(json.dumps({"from": target.version, "to": release.version, "was": str(was), "dir": str(to), "at": time.time()}),
                 encoding="utf-8")
    return p


def _failed_note(p: Path) -> Path:
    return p.with_name(p.name + ".failed")


def _failed(tool_id: str, version: str) -> None:
    s = load_settings(tool_id)
    s["failed_update"] = {"version": version, "at": time.time()}
    save_settings(tool_id, s)


def auto_wanted(tool_id: str, version: str) -> bool:
    """Automatic updates are on, and this version did not fail on this computer within the last day (a program that
    comes back after a failed update must not try the same again at once, and again)."""
    if not auto_enabled(tool_id):
        return False
    f = load_settings(tool_id).get("failed_update")
    try:
        return not (f and f["version"] == version and time.time() - float(f["at"]) < 86400)
    except (KeyError, TypeError, ValueError):
        return True


#: How the last update went, in one sentence, when this start is the first after it (`arrived`).
RESULT = ""
WORKED = False


def arrived(target: Target, runs: bool = True) -> str:
    """How the last update went, told by the first start after it ("" at any other), and the note of it taken away.
    A window calls this twice: at its first line with `runs` False (a failed update is known before anything looks
    for updates again), and once it is open: only that says that the new version runs."""
    global RESULT, WORKED
    if not frozen():
        return ""
    p = _note(target.tool_id)
    here = str(install_dir())
    for f, failed in ((p, False), (_failed_note(p), True)):
        try:
            n = json.loads(_read(f) or "null")
            if not n or here not in (n["dir"], n["was"]):
                continue
            if not failed and target.version != n["to"] and time.time() - float(n["at"]) < 600:
                continue  # being put in place right now
            if target.version == n["to"] and not runs:
                continue
            f.unlink(missing_ok=True)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if target.version == n["to"]:
            RESULT, WORKED = tr("Updated to version {version}.", version=target.version), True
        elif target.version == n["from"]:
            _failed(target.tool_id, n["to"])
            RESULT, WORKED = tr("The update to {new} did not work. This is still version {version}, and it runs as before.",
                                new=n["to"], version=target.version), False
    return RESULT


def _swap(target: Target, release: Release, here: Path, new: Path, staging: Path, restart: list[str] | None) -> None:
    """What the new version brings in the place of the old one's files, one entry of the folder after the other;
    anything else in it (matches written beside the program) stays where it is."""
    note = _write_note(target, release, here, here)
    old = staging / "old"
    old.mkdir()
    # Folders first: they hold the files a running program keeps open.
    names = [(p.name, os.path.lexists(here / p.name)) for p in sorted(new.iterdir(), key=lambda p: (p.is_file(), p.name))]
    exe = here / Path(sys.executable).name
    if os.name != "nt":
        done = []
        try:
            for n, had in names:  # a running program's files may be renamed on POSIX
                if had:
                    os.replace(here / n, old / n)
                done.append((n, had))
                os.replace(new / n, here / n)
        except OSError:
            for n, had in reversed(done):
                if os.path.lexists(here / n) and not os.path.lexists(new / n):
                    os.replace(here / n, new / n)
                if had:
                    os.replace(old / n, here / n)
            note.unlink(missing_ok=True)
            raise
        if restart is not None:
            _start_anew(staging, exe, restart)
        shutil.rmtree(staging, ignore_errors=True)
        return
    move, back = [], []
    for n, had in names:
        if had:  # the first one waits until this process has ended
            move += [_mv(here / n, old / n, 10 if move else 120), f"if exist {_q(here / n)} goto back"]
        move += [_mv(new / n, here / n), f"if exist {_q(new / n)} goto back"]
        back[:0] = [*([f"if exist {_q(old / n)} ("] if had else []),
                    f"if exist {_q(here / n)} {_mv(here / n, new / n)}",
                    *([f"if not exist {_q(here / n)} {_mv(old / n, here / n)}", ")"] if had else [])]
    probe = names[0][0]
    _script(note, staging, move=move, back=back, start=exe if restart is not None else None, args=restart or [], again=exe,
            unused=[_mv(here / probe, new / probe, 1), f"if exist {_q(here / probe)} goto done"],
            keep=old, cwd=here)


def _switch(target: Target, release: Release, here: Path, new: Path, staging: Path, root: Path, restart: list[str] | None) -> None:
    """In the 3DHeat app's folder: the new version in its own folder, then `current` names it (as the app does it)."""
    place = root / release.version
    note = _write_note(target, release, here, place / here.name)
    held = staging / "current"
    shutil.copyfile(root / "current", held)
    ready = staging / "v"
    ready.mkdir()
    os.replace(new, ready / here.name)
    if place.exists():
        os.replace(place, staging / "leftover")
    os.replace(ready, place)
    tmp = root / ".current"
    tmp.write_text(release.version, encoding="utf-8")
    os.replace(tmp, root / "current")
    exe = place / here.name / Path(sys.executable).name
    if restart is None:
        shutil.rmtree(staging, ignore_errors=True)
        return
    if os.name != "nt":
        _start_anew(staging, exe, restart)
        return
    _script(note, staging, move=[], back=[f"move /y {_q(held)} {_q(root / 'current')} >NUL 2>&1"], start=exe, args=restart,
            again=here / exe.name, unused=[_mv(place, staging / "bad", 1), f"if exist {_q(place)} goto done"], keep=None,
            cwd=place / here.name)


def _start_anew(staging: Path, exe: Path, args: list[str]) -> None:
    """POSIX: the old files go, and this process becomes the new program."""
    shutil.rmtree(staging, ignore_errors=True)
    try:
        os.execve(str(exe), [str(exe), *args], _clean_env())
    except OSError:
        pass  # the new version is in place; the next start runs it


# ---- the script that works on Windows once this process has ended


def _q(v) -> str:
    return '"' + str(v).replace("%", "%%") + '"'


_WAIT = r"%SystemRoot%\System32\ping.exe -n 2 127.0.0.1 >NUL"


def _mv(a: Path, b: Path, tries: int = 10) -> str:
    """Move within one drive, tried again each second while something (a virus scanner) holds it."""
    return f"for /L %%i in (1,1,{tries}) do if exist {_q(a)} (move {_q(a)} {_q(b)} >NUL 2>&1 || {_WAIT})"


def _script(note: Path, staging: Path, *, move: list[str], back: list[str], start: Path | None, args: list[str], again: Path,
            unused: list[str], keep: Path | None, cwd: Path) -> None:
    """
    `move` puts the new version in place and `start` is started; the program takes `note` away when it runs. If a step
    of `move` fails, or the new program has not said so in a while and is not running (`unused` ends the script when
    it is), `back` restores the old one, which starts `again`: whatever happens, a program that ran runs again.
    """
    try:
        inside = Path(os.getcwd()).is_relative_to(install_dir())
    except OSError:
        inside = True
    folder = cwd if inside else os.getcwd()
    rest = " ".join(_q(a) for a in args)
    lines = ["@echo off", r"%SystemRoot%\System32\chcp.com 65001 >NUL", *move]
    if start is not None:
        lines += [f'start "" /D {_q(folder)} {_q(start)} {rest}',
                  f"for /L %%i in (1,1,60) do if exist {_q(note)} {_WAIT}",
                  f"if not exist {_q(note)} goto done", *unused]
    else:
        lines.append("goto done")
    lines += [":back", *back, f"move /y {_q(note)} {_q(_failed_note(note))} >NUL 2>&1"]
    if keep is not None:  # an old file that could not be put back is not thrown away
        lines += [f"rmdir {_q(keep)} 2>NUL", f"if exist {_q(keep)} goto again"]
    lines += [f"rmdir /s /q {_q(staging)} 2>NUL", ":again"]
    if start is not None:
        lines.append(f'start "" /D {_q(folder if inside is False else again.parent)} {_q(again)} {rest}')
    lines += ["goto end", ":done", f"rmdir /s /q {_q(staging)} 2>NUL", ":end", '(goto) 2>nul & del "%~f0"']
    script = Path(tempfile.gettempdir()) / f"heat3d-swap-{os.getpid()}.cmd"
    script.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8", newline="")
    # A console of its own that nobody sees (without one its programs would each open a window), and not in the
    # program's folder, which could not be moved then.
    subprocess.Popen([os.environ.get("COMSPEC") or "cmd", "/c", str(script)], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                     close_fds=True, cwd=tempfile.gettempdir(), env=_clean_env(),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ----------------------------------------------------------------- the CLI


def notice(target: Target, release: Release, max_lines: int = 15) -> str:
    notes = [l for l in release.notes.strip().splitlines() if l.strip()]
    more = "\n  ..." if len(notes) > max_lines else ""
    body = "\n".join("  " + l for l in notes[:max_lines]) + more
    return f"{target.name} {release.version} is out (this is {target.version}). {release.url}" + (f"\n{body}" if body else "")


def startup(target: Target, *, ask: bool | None = None) -> None:
    """On a tool's start: say when a newer release is out; update when the user says so (or chose automatic)."""
    try:
        release = available(target)
    except Exception:
        return
    if release is None:
        return
    if managed() and frozen():
        print(f"[{target.tool_id}] {target.name} {release.version} is out; update it in the 3DHeat app's Extractors panel.",
              file=sys.stderr)
        return
    print(f"[{target.tool_id}] " + notice(target, release), file=sys.stderr)
    if auto_wanted(target.tool_id, release.version):
        _apply_and_restart(target, release)
        return
    if ask is None:
        ask = sys.stdin.isatty() and sys.stderr.isatty()
    if not ask:
        print(f"[{target.tool_id}] Update with `--update`, or turn on automatic updates with `--auto-update`.",
              file=sys.stderr)
        return
    try:
        answer = input("[U]pdate now, [L]ater, [S]kip this version? [u/L/s] ").strip().lower()
    except EOFError:
        return
    if answer in ("s", "skip"):
        skip(target.tool_id, release.version)
        print(f"[{target.tool_id}] {release.version} skipped; the next newer one will be announced.", file=sys.stderr)
    elif answer in ("u", "update", "y", "yes", "j", "ja"):
        _apply_and_restart(target, release)


def _apply_and_restart(target: Target, release: Release) -> None:
    try:
        msg = apply(target, release, restart_args=sys.argv[1:] if frozen() else None,
                    log=lambda s: print(f"[{target.tool_id}] {s}", file=sys.stderr))
    except RuntimeError as e:
        print(f"[{target.tool_id}] Not updated: {e}", file=sys.stderr)
        return
    print(f"[{target.tool_id}] {msg}", file=sys.stderr)
    if frozen():
        os._exit(0)  # the new copy starts again with the same arguments
    restart()


def restart() -> None:
    """Run the same command again, on the code now on disk."""
    argv = getattr(sys, "orig_argv", None) or [sys.executable, *sys.argv]
    sys.stdout.flush()
    sys.stderr.flush()
    if os.name == "nt":
        os._exit(subprocess.call(argv))
    os.execv(argv[0], argv)
