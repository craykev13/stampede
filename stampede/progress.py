"""A small terminal progress display: a bison running down a dusty trail.

    with Progress("Preparing for upgrade", total=3) as p:
        p.step("Stopping Nextcloud")
        ...
        p.step("Unmounting the NAS share")
        ...
    # finished steps stay on screen with a ✔ and how long they took

On a terminal it redraws one line in place (\\r) about ten times a second:

    ✔ Stopping Nextcloud                       9.8s
    [·········🦬              ] 2/3  Unmounting the NAS share  ⠼ 3s

Anywhere else (a log, a pipe, systemd) it just prints one plain line per step.
Steps of unknown length still creep forward a little, so it never looks frozen.
"""

from __future__ import annotations

import math
import os
import shutil
import sys
import threading
import time

SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPIN_ASCII = "|/-\\"


def _fancy(stream) -> bool:
    if os.environ.get("STAMPEDE_PLAIN") or os.environ.get("TERM") == "dumb":
        return False
    return hasattr(stream, "isatty") and stream.isatty()


def _utf8(stream) -> bool:
    enc = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
    return enc.startswith("utf8") and not os.environ.get("STAMPEDE_ASCII")


def _fmt_secs(s: float) -> str:
    return f"{s:.1f}s" if s < 10 else f"{s:.0f}s" if s < 60 else f"{int(s // 60)}m{int(s % 60):02d}s"


class Progress:
    def __init__(self, title: str, total: int, stream=None, width: int = 24):
        self.title = title
        self.total = max(1, total)
        self.out = stream or sys.stdout
        self.fancy = _fancy(self.out)
        self.utf = _utf8(self.out)
        self.width = width
        self.i = 0                  # steps started
        self.label = ""
        self.t_start = time.monotonic()
        self.t_step = self.t_start
        self.failed = False
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._frame = 0
        self._color = self.fancy and not os.environ.get("NO_COLOR")

    # ---------------------------------------------------------------- colors
    def _c(self, text: str, code: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self._color else text

    # ---------------------------------------------------------------- public
    def __enter__(self):
        if self.title:
            self._print(self._c(self.title, "1"))
        if self.fancy:
            self.out.write("\033[?25l")   # hide the cursor while we animate
            self._thread = threading.Thread(target=self._animate, daemon=True)
            self._thread.start()
        return self

    def step(self, label: str) -> None:
        """Finish the current step (if any) and start the next one."""
        with self._lock:
            self._finish_current()
            self.i += 1
            self.label = label
            self.t_step = time.monotonic()
            if not self.fancy:
                self._print(f"[{self.i}/{self.total}] {label} ...")
            else:
                self._draw()

    def note(self, text: str) -> None:
        """Print an extra line above the bar (a warning, a detail)."""
        with self._lock:
            self._clear()
            self._print("    " + self._c(text, "2"))
            if self.fancy and self.label:
                self._draw()

    def fail(self, message: str) -> None:
        with self._lock:
            self.failed = True
            self._clear()
            mark = self._c("✘" if self.utf else "x", "31")
            self._print(f"  {mark} {self.label}" + (f"  {self._c('- ' + message, '31')}" if message else ""))
            self.label = ""

    def __exit__(self, exc_type, exc, tb):
        if exc_type and not self.failed:
            self.fail(str(exc) or exc_type.__name__)
        with self._lock:
            if not self.failed:
                self._finish_current()
            self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)
            self._clear()
            self.out.write("\033[?25h")    # cursor back
        took = _fmt_secs(time.monotonic() - self.t_start)
        if not self.failed:
            herd = "🦬 " if self.utf else ""
            self._print(f"  {herd}{self._c('Done', '32')} in {took}")
        self.out.flush()
        return False

    # ---------------------------------------------------------------- drawing
    def _print(self, line: str) -> None:
        self.out.write(line + "\n")
        self.out.flush()

    def _finish_current(self) -> None:
        if not self.label:
            return
        took = _fmt_secs(time.monotonic() - self.t_step)
        self._clear()
        if self.fancy:
            mark = self._c("✔" if self.utf else "+", "32")
            cols = shutil.get_terminal_size((80, 20)).columns
            name = self.label[: max(10, cols - 16)]
            pad = max(1, min(44, cols - 12) - len(name))
            self._print(f"  {mark} {name}{' ' * pad}{self._c(took, '2')}")
        else:
            self._print(f"      done ({took})")
        self.label = ""

    def _fraction(self) -> float:
        """Where the bison is: whole steps done, plus a creep through the current one
        that slows down as it goes, so a long step never quite reaches the next mark."""
        done = max(0, self.i - 1)
        if not self.label:
            return done / self.total
        creep = 1 - math.exp(-(time.monotonic() - self.t_step) / 6.0)
        return min(1.0, (done + 0.9 * creep) / self.total)

    def _clear(self) -> None:
        if self.fancy:
            self.out.write("\r\033[K")

    def _draw(self) -> None:
        if not (self.fancy and self.label):
            return
        cols = shutil.get_terminal_size((80, 20)).columns
        width = max(8, min(self.width, cols - 30))
        pos = min(width - 1, int(self._fraction() * (width - 1)))
        if self.utf:
            trail = self._c("·" * pos, "33")
            # the bison takes 2 columns; the trail ahead is blank
            bar = f"[{trail}🦬{' ' * (width - 1 - pos)}]"
            spin = SPIN[self._frame % len(SPIN)]
        else:
            bar = "[" + "=" * pos + ">" + " " * (width - 1 - pos) + "]"
            spin = SPIN_ASCII[self._frame % len(SPIN_ASCII)]
        elapsed = _fmt_secs(time.monotonic() - self.t_step)
        room = cols - (width + 2) - 18
        label = self.label if len(self.label) <= room else self.label[: max(4, room - 1)] + "…"
        line = f"  {bar} {self.i}/{self.total}  {label}  {self._c(spin, '36')} {self._c(elapsed, '2')}"
        self.out.write("\r\033[K" + line)
        self.out.flush()

    def _animate(self) -> None:
        while not self._stop.wait(0.1):
            with self._lock:
                self._frame += 1
                self._draw()
