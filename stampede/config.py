"""Settings: defaults, plus whatever /etc/stampede/stampede.toml overrides."""

from __future__ import annotations

import copy
import os
import tomllib

CONFIG_PATH = os.environ.get("STAMPEDE_CONFIG", "/etc/stampede/stampede.toml")
STATE_DIR = os.environ.get("STAMPEDE_STATE", "/var/lib/stampede")
RUN_DIR = os.environ.get("STAMPEDE_RUN", "/run/stampede")
PASSWORD_FILE = os.environ.get("STAMPEDE_PASSWORD_FILE", "/etc/stampede/web.pass")

DEFAULTS: dict = {
    "nas": {
        "host": "192.168.8.140",        # the LinkStation
        "mount": "/mnt/nas_photos",     # where the share is mounted
        "smb_port": 445,
    },
    "nextcloud": {
        "container": "nextcloud",
        "url": "http://127.0.0.1:8080",  # used for the "is it answering" check
        "update_check_hours": 6,         # asks Nextcloud whether updates exist
    },
    "network": {
        "interface": "",                 # blank = whatever carries the default route
    },
    "web": {
        "bind": "0.0.0.0",
        "port": 8490,
        "session_hours": 12,
    },
    "history": {
        "sample_seconds": 30,
        "keep_days": 30,
    },
    "actions": {
        "docker": True,                  # start / stop / restart containers
        "remount": True,
        "reboot": True,
        "maintenance": True,             # prepare for upgrade / bring back online / emergency detach
    },
    "thresholds": {
        "temp_warn": 70.0,
        "temp_bad": 80.0,
        "disk_warn": 80.0,
        "disk_bad": 90.0,
        "mem_warn": 85.0,
        "mem_bad": 95.0,
        "wifi_warn_dbm": -70,
        "wifi_bad_dbm": -80,
        "nas_ping_warn_ms": 50.0,
        "maintenance_nag_hours": 3.0,    # remind you if maintenance mode is left on this long
    },
    "led": {
        "enabled": False,
        "red_pin": 17,                   # BCM numbers, not physical pin numbers
        "green_pin": 27,
        "blue_pin": 22,
        "common_anode": False,           # true if the LED's long leg goes to 3.3V
        "show": "bad",                   # "bad" = only real problems, "warn" = heads-ups too
        "idle_color": "red",
        "network": "blue",
        "nas": "green",
        "nextcloud": "white",
        "pi": "yellow",
        "power": "magenta",
        "maintenance": "cyan",
    },
}


class ConfigError(Exception):
    pass


def _merge(base: dict, over: dict, path: str = "") -> dict:
    out = copy.deepcopy(base)
    for key, val in over.items():
        where = f"{path}{key}"
        if key not in base:
            raise ConfigError(f"unknown setting '{where}'")
        if isinstance(base[key], dict):
            if not isinstance(val, dict):
                raise ConfigError(f"'{where}' should be a section")
            out[key] = _merge(base[key], val, where + ".")
        else:
            want = type(base[key])
            if want is float and isinstance(val, int) and not isinstance(val, bool):
                val = float(val)
            if not isinstance(val, want) or (want is int and isinstance(val, bool)):
                raise ConfigError(f"'{where}' should be {want.__name__}, got {val!r}")
            out[key] = val
    return out


def load(path: str | None = None) -> dict:
    path = path or CONFIG_PATH
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        data = {}
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from None
    cfg = _merge(DEFAULTS, data)
    if not 1 <= cfg["web"]["port"] <= 65535:
        raise ConfigError("web.port must be 1-65535")
    if cfg["history"]["sample_seconds"] < 5:
        raise ConfigError("history.sample_seconds must be at least 5")
    led = cfg["led"]
    from stampede.led import COLORS
    for key in ("idle_color", "network", "nas", "nextcloud", "pi", "power", "maintenance"):
        if led[key] not in COLORS:
            raise ConfigError(f"led.{key} must be one of: {', '.join(COLORS)}")
    if led["show"] not in ("bad", "warn"):
        raise ConfigError('led.show must be "bad" or "warn"')
    pins = [led["red_pin"], led["green_pin"], led["blue_pin"]]
    if len(set(pins)) != 3 or not all(0 <= p <= 27 for p in pins):
        raise ConfigError("led pins must be three different GPIO numbers from 0 to 27")
    return cfg


def render_example() -> str:
    """The commented config file the installer writes."""
    lines = ["# Stampede settings. Anything left out uses the default shown.", ""]
    for section, vals in DEFAULTS.items():
        lines.append(f"[{section}]")
        for k, v in vals.items():
            if isinstance(v, bool):
                s = "true" if v else "false"
            elif isinstance(v, str):
                s = f'"{v}"'
            else:
                s = repr(v)
            lines.append(f"{k} = {s}")
        lines.append("")
    return "\n".join(lines)
