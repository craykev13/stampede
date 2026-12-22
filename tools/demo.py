#!/usr/bin/env python3
"""Preview the admin page with made-up data, on any computer. No root, no Pi needed.

    python3 tools/demo.py            # then open http://127.0.0.1:8490  (password: demo)
    python3 tools/demo.py --bad      # pretend the NAS share got stuck

Handy for working on the page itself from your laptop.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import socket
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from stampede import agent, config, health, store, web  # noqa: E402

GB = 1024 ** 3


def fill_history(s: store.Store, now: int, bad: bool) -> None:
    rnd = random.Random(7)
    start = now - 30 * 86400
    rows = []
    used = 1.7 * GB
    t = start
    while t < now:
        step = 300 if now - t > 2 * 86400 else 30
        day = math.sin((t % 86400) / 86400 * 2 * math.pi - 1.8)
        busy = 1 if 18 <= time.localtime(t).tm_hour <= 23 else 0
        wifi = -71 + 4 * day + rnd.gauss(0, 2.2) - (5 if rnd.random() < 0.02 else 0)
        dropped = (t // 3600) % 97 == 0 and (t % 3600) < 600
        used += rnd.random() * 60_000 * (3 if busy else 0.3) * step / 30
        nas_down = (t // 3600) % 211 == 5 and (t % 3600) < 900
        rows.append((t, {
            "cpu": max(0.5, rnd.gauss(4 + 6 * busy, 2) + (40 if rnd.random() < 0.01 else 0)),
            "temp": 41 + 4 * day + 3 * busy + rnd.gauss(0, 0.6),
            "mem_pct": 36 + 3 * busy + rnd.gauss(0, 0.8),
            "load1": max(0.02, rnd.gauss(0.25 + 0.4 * busy, 0.12)),
            "disk_pct": 9.6,
            "wifi_dbm": None if dropped else wifi,
            "wifi_mbit": None if dropped else max(6.5, 72 + 12 * day + rnd.gauss(0, 10)),
            "rx_bps": max(0, rnd.expovariate(1 / (20000 + 300000 * busy))),
            "tx_bps": max(0, rnd.expovariate(1 / (15000 + 900000 * busy))),
            "nas_ms": None if nas_down or dropped else max(1.2, rnd.gauss(3.2, 0.9) + (35 if rnd.random() < 0.01 else 0)),
            "nas_up": 0.0 if nas_down or dropped else 1.0,
            "nas_mounted": 0.0 if nas_down else 1.0,
            "nas_used": used,
            "nc_up": 0.0 if dropped else 1.0,
            "nc_ms": None if dropped else max(40, rnd.gauss(110 + 60 * busy, 25)),
            "nc_mem": (330 + 40 * busy + rnd.gauss(0, 6)) * 1024 ** 2,
        }))
        t += step
    for ts, row in rows:
        s.add_sample(ts, row)
    if bad:
        for i in range(10):
            s.add_sample(now - 270 + i * 30, rows[-1][1] | {"nas_mounted": 0.0})
    ev = [
        (now - 26 * 86400, "boot", "warn", "Pi started after a power cut or crash (no clean shutdown)"),
        (now - 26 * 86400, "unclean", "warn", "unclean shutdown"),
        (now - 19 * 86400, "wifi", "bad", "WiFi disconnected"),
        (now - 19 * 86400 + 540, "wifi", "ok", "WiFi connected to GL-SFT1200"),
        (now - 11 * 86400, "nas", "bad", "LinkStation stopped answering"),
        (now - 11 * 86400 + 840, "nas", "ok", "LinkStation is answering"),
        (now - 6 * 86400, "action", "info", "Restarted nextcloud (admin page, 100.101.4.7)"),
        (now - 3 * 86400, "boot", "info", "Pi started after a clean shutdown"),
        (now - 2 * 86400, "wifi", "bad", "WiFi disconnected"),
        (now - 2 * 86400 + 380, "wifi", "ok", "WiFi connected to GL-SFT1200"),
        (now - 9 * 3600, "power", "warn", "Since boot: under-voltage since boot"),
    ]
    if bad:
        ev.append((now - 280, "nas", "bad", "NAS share got stuck (not answering)"))
    for e in ev:
        s.add_event(e[1], e[2], e[3], ts=e[0])


MAINT: dict = {"state": None}
DEMO_STEPS = {
    "prepare": [("Stopping Nextcloud", 3.0), ("Unmounting the NAS share", 1.5), ("Saving maintenance state", 0.3)],
    "online": [("Mounting the NAS share", 1.5), ("Checking the share answers", 0.6),
               ("Starting Nextcloud", 2.0), ("Waiting for Nextcloud to answer", 4.0)],
    "detach": [("Detaching the NAS share", 1.0), ("Saving maintenance state", 0.3)],
}


def fake_status(bad: bool, boot_at: float) -> dict:
    r = random.random
    now = time.time()
    st = {
        "ts": int(now), "hostname": "Linkstation", "version": "0.1.0", "actions": dict(config.DEFAULTS["actions"]),
        "pi": {
            "cpu": round(3 + r() * 6, 1), "temp": round(42 + r() * 2, 1), "freq_mhz": 1800,
            "mem": {"total": 1887436 * 1024, "used": int(690e6 + r() * 20e6), "percent": round(36.5 + r(), 1),
                    "swap_total": 512 * 1024 ** 2, "swap_used": 0},
            "load": [round(0.2 + r() * 0.3, 2), 0.27, 0.16],
            "disk": {"total": 116 * GB, "used": 11.2 * GB, "free": 99.2 * GB, "percent": 10.1},
            "uptime": now - boot_at,
            "throttled": {"value": 0x50000, "flags": ["under-voltage since boot", "throttled since boot"]},
            "model": "Raspberry Pi 4 Model B Rev 1.5", "os": "Debian GNU/Linux 13 (trixie)",
        },
        "network": {
            "iface": "wlan0", "kind": "wifi", "ip": "192.168.8.50", "gateway": "192.168.8.1",
            "rx_bps": r() * 40000, "tx_bps": r() * 25000, "rx_total": 734 * 1024 ** 2, "tx_total": 2.7 * GB,
            "wifi": {"connected": True, "ssid": "GL-SFT1200", "freq_mhz": 5180, "signal_dbm": -72 + round(r() * 3),
                     "tx_mbit": 86.7, "rx_mbit": 117.0, "quality": 38.0, "bssid": "94:83:c4:11:22:33"},
            "tailscale": {"state": "connected", "ip": "100.84.12.50"},
        },
        "nas": {
            "host": "192.168.8.140", "mount": "/mnt/nas_photos", "state": "stale" if bad else "mounted",
            "source": "//192.168.8.140/share", "fstype": "cifs", "smb_version": "3.0", "readonly": False,
            "usage": None if bad else {"total": 1.82 * 1024 * GB, "used": 2.1 * GB, "free": 1.8 * 1024 * GB, "percent": 0.1},
            "ping_ms": round(2.8 + r(), 2), "smb_open": True, "reachable": True,
            "fstab_hint": "Adding nofail,_netdev to this share's fstab options stops a missing NAS from holding up boot.",
        },
        "nextcloud": {
            "name": "nextcloud",
            "container": {"name": "nextcloud", "state": "running", "started_at": "2026-11-26T09:12:44Z",
                          "restart_count": 0, "health": None, "image": "nextcloud:latest", "oom_killed": False},
            "http": {"answering": True, "code": 200, "ms": int(90 + r() * 40), "version": "31.0.4",
                     "maintenance": False, "installed": True},
            "mem": int(352e6 + r() * 5e6),
            "updates": {"server": "31.0.5", "apps": [{"app": "photos", "version": "4.0.2"}],
                        "checked_at": int(now - 4000)},
        },
        "boot": {"boot_time": int(boot_at), "last_boot_clean": True, "boots_30d": 3, "unclean_30d": 1},
    }
    m = MAINT["state"]
    st["maintenance"] = m
    if m:
        st["nas"].update(state="not mounted", usage=None, source=None, fstype=None, smb_version=None)
        if m["mode"] == "upgrade":
            st["nextcloud"]["container"]["state"] = "exited"
            st["nextcloud"]["http"] = {"answering": False}
            st["nextcloud"]["mem"] = None
    st["problems"] = health.evaluate(st, config.DEFAULTS["thresholds"])
    st["overall"] = health.overall(st["problems"])
    return st


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bad", action="store_true", help="show a stuck NAS share")
    ap.add_argument("--port", type=int, default=8490)
    ap.add_argument("--maint", action="store_true", help="start in maintenance mode (40 min in)")
    args = ap.parse_args()

    tmp = tempfile.mkdtemp(prefix="stampede-demo-")
    config.RUN_DIR = tmp
    config.PASSWORD_FILE = os.path.join(tmp, "pw")
    with open(config.PASSWORD_FILE, "w") as f:
        f.write(web.hash_password("demo", iterations=10_000))
    s = store.Store(os.path.join(tmp, "h.db"))
    now = int(time.time())
    fill_history(s, now, args.bad)
    boot_at = time.time() - 3 * 86400 - 4 * 3600
    if args.maint:
        MAINT["state"] = {"mode": "upgrade", "since": int(time.time()) - 2400, "who": "terminal"}
    print(f"Agent socket: {tmp}/{agent.SOCKET_NAME}  (CLI: STAMPEDE_RUN={tmp} python3 -m stampede ...)")

    srv = socket.socket(socket.AF_UNIX)
    srv.bind(os.path.join(tmp, agent.SOCKET_NAME))
    srv.listen()

    def answer(conn):
        with conn:
            req = json.loads(conn.makefile().readline())
            op = req.get("op")
            if op == "status":
                resp = {"ok": True, "status": fake_status(args.bad, boot_at)}
            elif op == "history":
                try:
                    resp = {"ok": True, "history": s.history(req.get("range", "6h"))}
                except ValueError as e:
                    resp = {"ok": False, "error": str(e)}
            elif op == "events":
                resp = {"ok": True, "events": s.events(req.get("limit", 100))}
            elif op == "containers":
                resp = {"ok": True, "containers": [
                    {"name": "nextcloud", "id": "3f2a9c1d7b44", "image": "nextcloud:latest", "state": "running",
                     "status": "Up 3 days", "ports": ["8080→80/tcp"], "created": now - 90 * 86400}]}
            elif op == "action" and req.get("action") in DEMO_STEPS:
                what = req["action"]
                steps = DEMO_STEPS[what]
                for i, (label, secs) in enumerate(steps, 1):
                    if req.get("stream"):
                        conn.sendall(json.dumps({"progress": label, "step": i, "of": len(steps)}).encode() + b"\n")
                    time.sleep(secs)
                if what == "online":
                    MAINT["state"] = None
                    s.add_event("maintenance", "ok", "Back online: NAS share mounted, Nextcloud answering (demo)")
                    resp = {"ok": True, "message": "Back online. The share is mounted and Nextcloud is answering."}
                elif MAINT["state"] and what == "prepare":
                    resp = {"ok": False, "error": "Already in maintenance mode. Use 'Bring back online' first."}
                else:
                    MAINT["state"] = MAINT["state"] or {
                        "mode": "upgrade" if what == "prepare" else "emergency",
                        "since": int(time.time()) - (2400 if args.maint else 0), "who": "demo"}
                    s.add_event("maintenance", "info" if what == "prepare" else "warn", f"(demo) {what}")
                    resp = {"ok": True, "message": "Ready for the upgrade. Nextcloud is stopped and the share is unmounted."
                            if what == "prepare" else "Share detached."}
            elif op == "action":
                s.add_event("action", "info", f"(demo) {req.get('action')} {req.get('target') or ''}".strip())
                resp = {"ok": True, "message": f"Demo: pretended to {req.get('action')}"}
            else:
                resp = {"ok": False, "error": "unknown request"}
            conn.sendall(json.dumps(resp, default=str).encode() + b"\n")

    def loop():
        while True:
            c, _ = srv.accept()
            threading.Thread(target=answer, args=(c,), daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()
    w = web.Server(("127.0.0.1", args.port), web.Handler)
    w.sessions = web.Sessions(12)
    print(f"Demo running on http://127.0.0.1:{args.port}  (password: demo)  Ctrl+C to stop")
    try:
        w.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
