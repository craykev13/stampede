"""Status LED: one RGB LED that is solid red when all is well and flashes a color per problem.

    solid red            everything's fine (same as a plain power LED)
    red ↔ blue           network (WiFi, Tailscale)
    red ↔ green          NAS share / LinkStation
    red ↔ white          Nextcloud
    red ↔ yellow         Pi (heat, SSD or memory full)
    red ↔ magenta        power (under-voltage, last start was a power cut)
    red ↔ cyan (slow)    maintenance mode is on (always shown, so you don't forget it)
    slow red blink       Stampede itself isn't getting fresh readings

Fast flashes (3 quick ones) mean "bad", slow ones mean "warn". Several problems play one
after another, then a short solid-red pause so you can count them.

Talks to the GPIO pins directly through /dev/gpiomem (Pi 4 and older), so no extra packages.
Falls back to the `pinctrl` command if that isn't there.
"""

from __future__ import annotations

import logging
import mmap
import os
import shutil
import struct
import subprocess
import threading
import time

log = logging.getLogger("stampede.led")

COLORS = {
    "off": (0, 0, 0), "red": (1, 0, 0), "green": (0, 1, 0), "blue": (0, 0, 1),
    "yellow": (1, 1, 0), "cyan": (0, 1, 1), "magenta": (1, 0, 1), "white": (1, 1, 1),
}
AREAS = ("network", "nas", "nextcloud", "pi", "power", "maintenance")
TEST_ORDER = ["red", "green", "blue", "yellow", "cyan", "magenta", "white", "off"]
TEST_STEP = 1.5
STALE_AFTER = 45  # seconds without a fresh reading


# ---------------------------------------------------------------- what to show

def pattern(status: dict | None, cfg: dict, now: float | None = None) -> list[tuple[str, float]]:
    """The loop of (color, seconds) steps the LED should play right now."""
    now = now or time.time()
    base = cfg["idle_color"]
    if not status or now - status.get("ts", 0) > STALE_AFTER:
        return [(base, 1.0), ("off", 1.0)]
    levels = ("bad",) if cfg["show"] == "bad" else ("bad", "warn")
    seen: dict[str, str] = {}
    for p in status.get("problems") or []:      # already sorted worst first
        if p["area"] in AREAS and (p["level"] in levels or p["area"] == "maintenance"):
            seen.setdefault(p["area"], p["level"])
    if not seen:
        return [(base, 2.0)]
    steps: list[tuple[str, float]] = []
    for area, level in seen.items():
        color = cfg[area]
        if level == "bad":
            steps += [(color, 0.25), (base, 0.25)] * 3
        else:
            steps += [(color, 0.8), (base, 0.8)]
        steps.append((base, 0.6))
    steps.append((base, 1.4))
    return steps


# ---------------------------------------------------------------- talking to the pins

class GpioMem:
    """BCM2835-2711 GPIO registers, mapped from /dev/gpiomem (no root-only /dev/mem needed)."""
    GPSET0, GPCLR0 = 0x1C, 0x28

    def __init__(self, pins: list[int]):
        fd = os.open("/dev/gpiomem", os.O_RDWR | os.O_SYNC)
        try:
            self.m = mmap.mmap(fd, 4096, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
        finally:
            os.close(fd)
        for pin in pins:
            reg, shift = (pin // 10) * 4, (pin % 10) * 3
            v = struct.unpack_from("<I", self.m, reg)[0]
            v = (v & ~(0b111 << shift)) | (0b001 << shift)   # 001 = output
            struct.pack_into("<I", self.m, reg, v)

    def write(self, pin: int, high: bool) -> None:
        struct.pack_into("<I", self.m, self.GPSET0 if high else self.GPCLR0, 1 << pin)


class Pinctrl:
    def __init__(self, pins: list[int]):
        for pin in pins:
            subprocess.run(["pinctrl", "set", str(pin), "op", "dl"], check=True, capture_output=True)

    def write(self, pin: int, high: bool) -> None:
        subprocess.run(["pinctrl", "set", str(pin), "op", "dh" if high else "dl"], capture_output=True)


def open_pins(pins: list[int]):
    errors = []
    if os.path.exists("/dev/gpiomem"):
        try:
            model = open("/proc/device-tree/model").read()
        except OSError:
            model = ""
        if "Raspberry Pi 5" not in model:          # the Pi 5 moved its GPIO; use pinctrl there
            try:
                return GpioMem(pins)
            except OSError as e:
                errors.append(f"/dev/gpiomem: {e}")
    if shutil.which("pinctrl"):
        try:
            return Pinctrl(pins)
        except (OSError, subprocess.CalledProcessError) as e:
            errors.append(f"pinctrl: {e}")
    raise OSError("can't drive GPIO pins (" + "; ".join(errors or ["no /dev/gpiomem or pinctrl"]) + ")")


# ---------------------------------------------------------------- the LED thread

class StatusLed(threading.Thread):
    def __init__(self, get_status, cfg: dict, pins=None):
        super().__init__(daemon=True, name="status-led")
        self.get_status = get_status
        self.cfg = cfg
        self.pin_nums = [cfg["red_pin"], cfg["green_pin"], cfg["blue_pin"]]
        self.pins = pins            # tests pass a fake
        self.current = None
        self.stop_event = threading.Event()
        self.test_requested = threading.Event()
        self.wake = threading.Event()    # cuts a wait short

    def set(self, color: str) -> None:
        if color == self.current or self.pins is None:
            return
        on = not self.cfg["common_anode"]           # common anode: pin LOW lights it
        for pin, lit in zip(self.pin_nums, COLORS[color]):
            self.pins.write(pin, on if lit else not on)
        self.current = color

    def _wait(self, seconds: float) -> bool:
        """Sleep; True if we should stop what we're doing (shutdown or a test request)."""
        self.wake.wait(seconds)
        self.wake.clear()
        return self.stop_event.is_set() or self.test_requested.is_set()

    def request_test(self) -> None:
        self.test_requested.set()
        self.wake.set()

    def request_stop(self) -> None:
        self.stop_event.set()
        self.wake.set()

    def run_test(self) -> None:
        self.test_requested.clear()
        for color in TEST_ORDER:
            self.set(color)
            self.wake.wait(TEST_STEP)
            self.wake.clear()
            if self.stop_event.is_set():
                return

    def run(self) -> None:
        if self.pins is None:
            try:
                self.pins = open_pins(self.pin_nums)
            except OSError as e:
                log.error("status LED disabled: %s", e)
                return
        log.info("status LED on GPIO %s (%s)", self.pin_nums,
                 "common anode" if self.cfg["common_anode"] else "common cathode")
        while not self.stop_event.is_set():
            if self.test_requested.is_set():
                self.run_test()
                continue
            for color, secs in pattern(self.get_status(), self.cfg):
                self.set(color)
                if self._wait(secs):
                    break
        self.set("off")

    def stop(self) -> None:
        self.request_stop()
        self.join(timeout=3)
