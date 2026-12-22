"""
The raw capture: one folder per flight, written while it is flown, safe against a crash or a kill at any moment.

    <captures>/<yyyymmdd-hhmmss>-<pid>/
        cap-000001.bin ...   records, flushed every half second, a new file every `chunk_mb`
        lock                 held open (exclusively) while the recorder writes; gone or free = finished
        done                 written when the flight ended normally (its JSON says why)

Record: kind (1 byte: `M` a SimConnect message whole, `J` a journal entry as JSON), time (float64, unix seconds when
the recorder received it), length (uint32), then the bytes. A record cut short by a crash ends the reading; every
record before it is read.

Journal entries (`J`) say what the messages mean: the session (sim, DLL, settings, inventory), every data definition
item with the send id SimConnect gave it, every request, objects the recorder found, rate changes, its own cost.
"""

from __future__ import annotations

import json
import os
import struct
import time
from pathlib import Path
from typing import Iterator

HEAD = struct.Struct("<cdI")


class Writer:
    def __init__(self, folder: Path, chunk_mb: int = 64):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.chunk = max(1, int(chunk_mb)) << 20
        self.n = 0
        self.f = None
        self.size = 0
        self.last_flush = 0.0
        self.last_sync = 0.0
        self.bytes = 0
        self.records = 0
        self._lock = open(self.folder / "lock", "w")
        try:
            import msvcrt

            msvcrt.locking(self._lock.fileno(), msvcrt.LK_NBLCK, 1)
        except (ImportError, OSError):
            pass
        self._next()

    def _next(self) -> None:
        if self.f:
            self.f.close()
        self.n += 1
        self.f = open(self.folder / f"cap-{self.n:06d}.bin", "ab")
        self.size = 0

    def _write(self, kind: bytes, t: float, data: bytes) -> None:
        if self.size >= self.chunk:
            self._next()
        rec = HEAD.pack(kind, t, len(data)) + data
        self.f.write(rec)
        self.size += len(rec)
        self.bytes += len(rec)
        self.records += 1
        now = time.monotonic()
        if now - self.last_flush >= 0.5:
            self.flush()

    def message(self, t: float, raw: bytes) -> None:
        self._write(b"M", t, raw)

    def journal(self, t: float, entry: dict) -> None:
        self._write(b"J", t, json.dumps(entry, default=str, separators=(",", ":")).encode("utf-8"))

    def flush(self, sync: bool = False) -> None:
        """Into the OS every half second (a killed recorder loses nothing), onto the disk every 5 s."""
        now = time.monotonic()
        if self.f:
            self.f.flush()
            if sync or now - self.last_sync >= 5.0:
                try:
                    os.fsync(self.f.fileno())
                except OSError:
                    pass
                self.last_sync = now
        self.last_flush = now

    def close(self, why: str = "") -> None:
        self.flush(sync=True)
        if self.f:
            self.f.close()
            self.f = None
        (self.folder / "done").write_text(json.dumps({"why": why, "at": time.time(), "records": self.records,
                                                      "bytes": self.bytes}), encoding="utf-8")
        try:
            self._lock.close()
        except OSError:
            pass
        try:
            (self.folder / "lock").unlink()
        except OSError:
            pass


def records(folder: Path) -> Iterator[tuple[str, float, bytes]]:
    """Every record of a capture in order: (kind `M`/`J`, time, bytes). Stops quietly at a record cut short."""
    for f in sorted(Path(folder).glob("cap-*.bin")):
        with open(f, "rb") as fh:
            data = fh.read()
        o = 0
        while o + HEAD.size <= len(data):
            kind, t, n = HEAD.unpack_from(data, o)
            o += HEAD.size
            if o + n > len(data) or kind not in (b"M", b"J"):
                break
            yield kind.decode(), t, data[o:o + n]
            o += n


def is_live(folder: Path) -> bool:
    """True while a recorder holds the capture (its lock file is locked)."""
    lock = Path(folder) / "lock"
    if not lock.exists():
        return False
    try:
        import msvcrt

        with open(lock, "r+") as fh:
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                return False
            except OSError:
                return True
    except ImportError:
        return time.time() - lock.stat().st_mtime < 30
    except OSError:
        return True


def finished(folder: Path) -> bool:
    """Done, or left behind by a recorder that was stopped or crashed (not held any more)."""
    folder = Path(folder)
    return any(folder.glob("cap-*.bin")) and ((folder / "done").exists() or not is_live(folder))
