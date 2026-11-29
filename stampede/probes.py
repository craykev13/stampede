"""Readers for everything Stampede watches.

Each `parse_*` function takes text and returns plain data so it can be tested without a Pi.
The `read_*` functions do the actual reading and never raise: on trouble they return None.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.request

ROOT = os.environ.get("STAMPEDE_ROOT", "")  # lets tests point /proc and /sys elsewhere


def _p(path: str) -> str:
    return ROOT + path


def _read(path: str) -> str | None:
    try:
        with open(_p(path)) as f:
            return f.read()
    except OSError:
        return None


def _run(cmd: list[str], timeout: float = 5.0) -> str | None:
    if not shutil.which(cmd[0]):
        return None
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


# ---------------------------------------------------------------- CPU / memory / load

def parse_cpu_times(stat: str) -> tuple[int, int] | None:
    """(busy, total) jiffies from the first line of /proc/stat."""
    for line in stat.splitlines():
        if line.startswith("cpu "):
            v = [int(x) for x in line.split()[1:]]
            idle = v[3] + (v[4] if len(v) > 4 else 0)
            total = sum(v[:8])
            return total - idle, total
    return None


def cpu_percent(prev: tuple[int, int] | None, now: tuple[int, int] | None) -> float | None:
    if not prev or not now:
        return None
    busy = now[0] - prev[0]
    total = now[1] - prev[1]
    if total <= 0:
        return None
    return round(100.0 * busy / total, 1)


def parse_meminfo(text: str) -> dict:
    vals = {}
    for line in text.splitlines():
        k, _, rest = line.partition(":")
        parts = rest.split()
        if parts:
            vals[k] = int(parts[0]) * 1024
    total = vals.get("MemTotal", 0)
    avail = vals.get("MemAvailable", vals.get("MemFree", 0))
    swap_total = vals.get("SwapTotal", 0)
    swap_used = swap_total - vals.get("SwapFree", 0)
    return {
        "total": total,
        "used": total - avail,
        "percent": round(100.0 * (total - avail) / total, 1) if total else None,
        "swap_total": swap_total,
        "swap_used": swap_used,
    }


def read_load() -> list[float] | None:
    t = _read("/proc/loadavg")
    if not t:
        return None
    return [float(x) for x in t.split()[:3]]


def read_uptime() -> float | None:
    t = _read("/proc/uptime")
    return float(t.split()[0]) if t else None


def read_boot_id() -> str | None:
    t = _read("/proc/sys/kernel/random/boot_id")
    return t.strip() if t else None


def read_temp() -> float | None:
    t = _read("/sys/class/thermal/thermal_zone0/temp")
    try:
        return round(int(t) / 1000.0, 1) if t else None
    except ValueError:
        return None


def read_cpu_freq() -> int | None:
    t = _read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
    try:
        return int(t) // 1000 if t else None  # MHz
    except ValueError:
        return None


def read_model() -> str | None:
    t = _read("/proc/device-tree/model")
    return t.strip("\x00\n ") if t else None


def read_os_name() -> str | None:
    t = _read("/etc/os-release")
    if not t:
        return None
    m = re.search(r'^PRETTY_NAME="?([^"\n]*)"?', t, re.M)
    return m.group(1) if m else None


def disk_usage(path: str) -> dict | None:
    try:
        s = os.statvfs(path)
    except OSError:
        return None
    total = s.f_blocks * s.f_frsize
    free = s.f_bavail * s.f_frsize
    used = total - s.f_bfree * s.f_frsize
    return {
        "total": total,
        "used": used,
        "free": free,
        "percent": round(100.0 * used / (used + free), 1) if used + free else None,
    }


# ---------------------------------------------------------------- throttling (Pi only)

THROTTLE_BITS = {
    0: "under-voltage now",
    1: "CPU speed capped now",
    2: "throttled now",
    3: "temperature limit now",
    16: "under-voltage since boot",
    17: "CPU speed capped since boot",
    18: "throttled since boot",
    19: "temperature limit since boot",
}


def parse_throttled(text: str) -> int | None:
    m = re.search(r"throttled=(0x[0-9a-fA-F]+)", text or "")
    return int(m.group(1), 16) if m else None


def describe_throttled(value: int | None) -> list[str]:
    if value is None:
        return []
    return [msg for bit, msg in THROTTLE_BITS.items() if value & (1 << bit)]


def read_throttled() -> int | None:
    return parse_throttled(_run(["vcgencmd", "get_throttled"]) or "")


# ---------------------------------------------------------------- network

def parse_default_iface(route: str) -> tuple[str | None, str | None]:
    """(interface, gateway) from /proc/net/route."""
    for line in route.splitlines()[1:]:
        f = line.split()
        if len(f) >= 3 and f[1] == "00000000":
            gw = int(f[2], 16)
            gw_ip = ".".join(str((gw >> (8 * i)) & 0xFF) for i in range(4))
            return f[0], gw_ip
    return None, None


def parse_net_dev(text: str) -> dict[str, tuple[int, int]]:
    """{iface: (rx_bytes, tx_bytes)}"""
    out = {}
    for line in text.splitlines()[2:]:
        name, _, rest = line.partition(":")
        f = rest.split()
        if len(f) >= 9:
            out[name.strip()] = (int(f[0]), int(f[8]))
    return out


def parse_wireless(text: str, iface: str) -> dict | None:
    """Signal from /proc/net/wireless (no extra tools needed)."""
    for line in text.splitlines()[2:]:
        name, _, rest = line.partition(":")
        if name.strip() == iface:
            f = rest.split()
            try:
                return {"quality": float(f[1].rstrip(".")), "signal_dbm": float(f[2].rstrip("."))}
            except (IndexError, ValueError):
                return None
    return None


def parse_iw_link(text: str) -> dict:
    out: dict = {"connected": False}
    if not text or text.startswith("Not connected"):
        return out
    out["connected"] = True
    if m := re.search(r"SSID: (.*)", text):
        out["ssid"] = m.group(1).strip()
    if m := re.search(r"freq: ([\d.]+)", text):
        out["freq_mhz"] = float(m.group(1))
    if m := re.search(r"signal: (-?\d+)", text):
        out["signal_dbm"] = float(m.group(1))
    if m := re.search(r"tx bitrate: ([\d.]+) MBit/s", text):
        out["tx_mbit"] = float(m.group(1))
    if m := re.search(r"rx bitrate: ([\d.]+) MBit/s", text):
        out["rx_mbit"] = float(m.group(1))
    if m := re.search(r"Connected to ([0-9a-f:]{17})", text):
        out["bssid"] = m.group(1)
    return out


def read_iface_addr(iface: str) -> str | None:
    """IPv4 address of an interface, straight from the kernel (no `ip` command needed)."""
    import fcntl
    import struct
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            raw = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", iface[:15].encode()))  # SIOCGIFADDR
        return socket.inet_ntoa(raw[20:24])
    except OSError:
        return None


def read_tailscale() -> dict:
    """{'state': 'connected'|'stopped'|'logged out'|'not installed'|..., 'ip': ...}"""
    if not shutil.which("tailscale"):
        return {"state": "not installed"}
    out = _run(["tailscale", "status", "--json"], timeout=5)
    if not out:
        return {"state": "not running"}
    try:
        d = json.loads(out)
    except ValueError:
        return {"state": "unknown"}
    backend = d.get("BackendState", "")
    ips = d.get("TailscaleIPs") or []
    state = {"Running": "connected", "Stopped": "stopped", "NeedsLogin": "logged out",
             "Starting": "starting"}.get(backend, backend.lower() or "unknown")
    return {"state": state, "ip": next((i for i in ips if "." in i), None)}


def ping_ms(host: str, timeout_s: int = 1) -> float | None:
    out = _run(["ping", "-n", "-c", "1", "-W", str(timeout_s), host], timeout=timeout_s + 2)
    if out and (m := re.search(r"time[=<]([\d.]+)", out)):
        return float(m.group(1))
    return None


def tcp_open(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------- the NAS mount

def parse_mount(mounts: str, mountpoint: str) -> dict | None:
    """The /proc/mounts entry for `mountpoint`, if mounted. Reading /proc/mounts never hangs."""
    found = None
    target = mountpoint.rstrip("/") or "/"
    for line in mounts.splitlines():
        f = line.split()
        if len(f) >= 4 and f[1].replace("\\040", " ") == target:
            opts = dict(o.split("=", 1) if "=" in o else (o, True) for o in f[3].split(","))
            found = {"source": f[0], "fstype": f[2], "smb_version": opts.get("vers"),
                     "readonly": "ro" in opts}
    return found  # last one wins, like the kernel


class StatProbe:
    """Checks a network mount without ever getting stuck on it.

    A dead CIFS share can make `df` or `os.statvfs` hang for minutes. The check runs in a
    background thread; if it hasn't answered in `timeout` seconds the mount is called stale,
    and while that old check is still stuck no new one is started (so nothing piles up).
    """

    def __init__(self, path: str, timeout: float = 3.0):
        self.path = path
        self.timeout = timeout
        self._busy = threading.Event()

    def check(self) -> tuple[str, dict | None]:
        """('ok', usage) or ('stale', None) or ('error', None)."""
        if self._busy.is_set():
            return "stale", None
        result: list = []
        self._busy.set()

        def work():
            try:
                result.append(disk_usage(self.path))
            finally:
                self._busy.clear()

        threading.Thread(target=work, daemon=True).start()
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            if result:
                break
            time.sleep(0.02)
        if not result:
            return "stale", None
        return ("ok", result[0]) if result[0] else ("error", None)


# ---------------------------------------------------------------- Nextcloud

def http_status(url: str, timeout: float = 5.0) -> dict:
    """Asks Nextcloud's status.php. Any HTTP answer counts as 'answering'."""
    t0 = time.monotonic()
    try:
        req = urllib.request.Request(url.rstrip("/") + "/status.php",
                                     headers={"User-Agent": "stampede"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(4096)
            code = r.status
    except urllib.error.HTTPError as e:
        return {"answering": True, "code": e.code,
                "ms": round((time.monotonic() - t0) * 1000)}
    except (OSError, ValueError):
        return {"answering": False}
    out = {"answering": True, "code": code, "ms": round((time.monotonic() - t0) * 1000)}
    try:
        d = json.loads(body)
        out.update(version=d.get("versionstring"), maintenance=bool(d.get("maintenance")),
                   installed=bool(d.get("installed")))
    except ValueError:
        pass
    return out


def parse_update_check(text: str) -> dict:
    """Reads `occ update:check` output."""
    server = None
    apps = []
    for line in (text or "").splitlines():
        line = line.strip()
        if m := re.match(r"Nextcloud ([\d.]+) is available", line):
            server = m.group(1)
        elif m := re.match(r"Update for (\S+) to version ([\w.\-]+) is available", line):
            apps.append({"app": m.group(1), "version": m.group(2)})
    return {"server": server, "apps": apps}


def occ(container: str, *args: str, timeout: float = 60) -> str | None:
    return _run(["docker", "exec", "-u", "33", container, "php", "occ", *args], timeout=timeout)
