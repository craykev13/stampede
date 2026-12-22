"""`stampede` command line."""

from __future__ import annotations

import argparse
import getpass
import grp
import json
import logging
import os
import sys
import time

from stampede import __version__, config

USE_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
COLORS = {"ok": "32", "warn": "33", "bad": "31", "dim": "2", "bold": "1", "accent": "38;5;208", "cyan": "36"}


def c(text: str, kind: str) -> str:
    return f"\033[{COLORS[kind]}m{text}\033[0m" if USE_COLOR and kind in COLORS else text


def dot(level: str) -> str:
    return c("●", level) if level in ("ok", "warn", "bad") else c("●", "dim")


def human_bytes(n) -> str:
    if n is None:
        return "—"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return "—"


def human_dur(sec) -> str:
    if sec is None:
        return "—"
    sec = int(sec)
    d, h, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    return f"{d}d {h}h" if d else f"{h}h {m}m" if h else f"{m}m"


def _ask(req: dict, timeout: float = 10, on_progress=None) -> dict:
    from stampede.agent import ask
    try:
        return ask(req, timeout=timeout, on_progress=on_progress)
    except PermissionError:
        sys.exit("Permission denied talking to the agent. Try: sudo stampede " + " ".join(sys.argv[1:]))
    except OSError:
        sys.exit("The Stampede agent isn't running. Check: systemctl status stampede-agent")


def cmd_status(args) -> int:
    r = _ask({"op": "status"})
    st = r.get("status") or {}
    if not st:
        print("The agent is still starting up. Try again in a few seconds.")
        return 1
    if args.json:
        print(json.dumps(st, indent=2, default=str))
        return 0
    pi, net, nas, nc, boot = st["pi"], st["network"], st["nas"], st["nextcloud"], st["boot"]
    wifi = net.get("wifi") or {}
    head = {"ok": "All quiet on the range 🦬", "warn": "Heads up ⚠️", "bad": "Needs attention 🚨"}[st["overall"]]
    print()
    print(f"  {c('STAMPEDE', 'accent')} {c(st['hostname'], 'bold')}  {dot(st['overall'])} {head}")
    print()
    m = st.get("maintenance")
    if m:
        since = time.strftime("%b %d %H:%M", time.localtime(m["since"]))
        print(f"    {c('●', 'cyan')} Maintenance mode since {since}. "
              f"Run 'stampede nas online' when done.")
    for p in st["problems"]:
        if p["area"] == "maintenance":
            continue
        print(f"    {dot(p['level'])} {p['text']}")
    if st["problems"]:
        print()

    def row(label, value, level=""):
        print(f"  {dot(level) if level else ' '} {label:<12} {value}")

    if net.get("kind") == "wifi":
        if wifi.get("connected"):
            sig = wifi.get("signal_dbm")
            lvl = "ok" if sig is None or sig > -70 else "warn" if sig > -80 else "bad"
            row("WiFi", f"{wifi.get('ssid', '?')}  {sig:.0f} dBm  {wifi.get('tx_mbit') or '?'} Mbit/s"
                if sig is not None else wifi.get("ssid", "connected"), lvl)
        else:
            row("WiFi", c("disconnected", "bad"), "bad")
    row("Address", f"{net.get('ip') or '—'} on {net.get('iface') or '—'} (gateway {net.get('gateway') or '—'})")
    ts = net.get("tailscale") or {}
    row("Tailscale", f"{ts.get('state', '—')}  {ts.get('ip') or ''}",
        "ok" if ts.get("state") == "connected" else "" if ts.get("state") == "not installed" else "warn")
    print()
    u = nas.get("usage") or {}
    row("NAS share", f"{nas['state']}  {nas['mount']}", "ok" if nas["state"] == "mounted" else "bad")
    if u:
        row("", f"{human_bytes(u.get('used'))} used, {human_bytes(u.get('free'))} free ({u.get('percent')}%)")
    ping = nas.get("ping_ms")
    row("LinkStation", f"{nas['host']}  " + (f"{ping:.1f} ms" if ping is not None else "no ping reply")
        + ("" if nas.get("smb_open") else "  SMB closed"), "ok" if nas.get("reachable") else "bad")
    print()
    cont = (nc.get("container") or {}).get("state", "?")
    http = nc.get("http") or {}
    row("Nextcloud", f"container {cont}, web " + (f"answering in {http.get('ms')} ms" if http.get("answering")
        else "not answering") + (f"  v{http['version']}" if http.get("version") else ""),
        "ok" if cont == "running" and http.get("answering") else "bad")
    if (nc.get("updates") or {}).get("server"):
        row("", c(f"Nextcloud {nc['updates']['server']} is available", "warn"))
    print()
    mem, disk = pi.get("mem") or {}, pi.get("disk") or {}
    row("CPU", f"{pi.get('cpu') if pi.get('cpu') is not None else '—'}%  {pi.get('temp') or '—'} °C  "
        f"load {' '.join(f'{x:.2f}' for x in pi.get('load') or [])}")
    row("Memory", f"{human_bytes(mem.get('used'))} / {human_bytes(mem.get('total'))} ({mem.get('percent')}%)")
    row("SSD", f"{human_bytes(disk.get('used'))} / {human_bytes(disk.get('total'))} ({disk.get('percent')}%)")
    clean = boot.get("last_boot_clean")
    row("Uptime", f"{human_dur(pi.get('uptime'))}  (last start: "
        + {True: "clean", False: c("power cut", "warn"), None: "unknown"}[clean]
        + f", {boot.get('unclean_30d', 0)} power cuts in 30 days)")
    flags = (pi.get("throttled") or {}).get("flags") or []
    if flags:
        row("Power", c(", ".join(flags), "warn"), "warn")
    print()
    return 0 if st["overall"] == "ok" else 1


def cmd_events(args) -> int:
    r = _ask({"op": "events", "limit": args.n})
    for e in reversed(r.get("events", [])):
        t = time.strftime("%b %d %H:%M", time.localtime(e["ts"]))
        lvl = e["level"] if e["level"] in ("ok", "warn", "bad") else ""
        print(f"{c(t, 'dim')}  {dot(lvl)} {e['message']}")
    return 0


def cmd_led_test(args) -> int:
    r = _ask({"op": "led_test"})
    if not r.get("ok"):
        sys.exit(r.get("error", "LED test failed"))
    from stampede.progress import Progress
    with Progress("Watch the LED. It should show each of these in turn:", total=len(r["order"])) as p:
        for color in r["order"]:
            p.step(color)
            time.sleep(r["step"])
    print("It's back to normal now. Wrong color? See the README's LED section.")
    return 0


NAS_TITLES = {
    "prepare": "Preparing for upgrade: stopping Nextcloud and unmounting the NAS share",
    "online": "Bringing it back online: mounting the share and starting Nextcloud",
    "detach": "Emergency detach: lazy-unmounting the NAS share (Nextcloud is left alone)",
}


def cmd_nas(args) -> int:
    from stampede.progress import Progress
    if args.what == "show":
        st = (_ask({"op": "status"}).get("status") or {})
        nas, m = st.get("nas") or {}, st.get("maintenance")
        print(f"NAS share {nas.get('mount', '?')}: {nas.get('state', '?')}")
        if m:
            since = time.strftime("%b %d %H:%M", time.localtime(m["since"]))
            print(f"Maintenance mode ({m['mode']}) since {since}. Run 'stampede nas online' when done.")
        else:
            print("Not in maintenance mode.")
        return 0
    if args.what == "detach" and not args.yes:
        if input("Detach the NAS share now? Nextcloud won't see the photos until it's back. [y/N] ").strip().lower() != "y":
            print("Left as it was.")
            return 1
    p = Progress(NAS_TITLES[args.what], total={"prepare": 3, "online": 4, "detach": 2}[args.what])
    with p:
        def on_progress(label, step, total):
            p.total = total or p.total
            p.step(label)
        r = _ask({"op": "action", "action": args.what, "who": "terminal"}, timeout=200, on_progress=on_progress)
        if not r.get("ok"):
            p.fail(r.get("error", "failed"))
    if r.get("ok"):
        print(r.get("message", "Done."))
        if args.what == "prepare":
            print("Now run your upgrade, then: stampede nas online  (or just reboot)")
        return 0
    return 1


def cmd_password(args) -> int:
    from stampede.web import hash_password
    if os.geteuid() != 0:
        sys.exit("Run this with sudo: sudo stampede password")
    pw = getpass.getpass("New admin page password: ")
    if len(pw) < 8:
        sys.exit("Use at least 8 characters.")
    if getpass.getpass("Same again: ") != pw:
        sys.exit("Those didn't match.")
    os.makedirs(os.path.dirname(config.PASSWORD_FILE), exist_ok=True)
    tmp = config.PASSWORD_FILE + ".new"
    with open(tmp, "w") as f:
        f.write(hash_password(pw) + "\n")
    try:
        os.chown(tmp, 0, grp.getgrnam("stampede").gr_gid)
    except KeyError:
        pass
    os.chmod(tmp, 0o640)
    os.replace(tmp, config.PASSWORD_FILE)
    print("Password saved. Sign in again on the admin page.")
    return 0


def cmd_config(args) -> int:
    if args.example:
        print(config.render_example())
        return 0
    try:
        cfg = config.load()
    except config.ConfigError as e:
        sys.exit(f"Config problem: {e}")
    print(json.dumps(cfg, indent=2))
    return 0


def _load_cfg() -> dict:
    try:
        return config.load()
    except config.ConfigError as e:
        sys.exit(f"Config problem: {e}")


def cmd_agent(args) -> int:
    from stampede import agent
    agent.serve(_load_cfg())
    return 0


def cmd_web(args) -> int:
    from stampede import web
    web.serve(_load_cfg())
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="stampede", description="Watch and manage the Pi NAS server.")
    p.add_argument("--version", action="version", version=f"stampede {__version__}")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    sp = sub.add_parser("status", help="show how everything is doing")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_status)
    sp = sub.add_parser("events", help="show the event log")
    sp.add_argument("-n", type=int, default=30)
    sp.set_defaults(fn=cmd_events)
    sub.add_parser("password", help="set the admin page password").set_defaults(fn=cmd_password)
    sub.add_parser("led-test", help="cycle the status LED through every color").set_defaults(fn=cmd_led_test)
    sp = sub.add_parser("nas", help="maintenance: prepare (before upgrades), online, detach, show")
    sp.add_argument("what", choices=["prepare", "online", "detach", "show"], nargs="?", default="show")
    sp.add_argument("-y", "--yes", action="store_true", help="don't ask before an emergency detach")
    sp.set_defaults(fn=cmd_nas)
    sp = sub.add_parser("config", help="print the settings in use")
    sp.add_argument("--example", action="store_true", help="print a full example settings file")
    sp.set_defaults(fn=cmd_config)
    sub.add_parser("agent", help="run the agent (systemd does this)").set_defaults(fn=cmd_agent)
    sub.add_parser("web", help="run the admin page (systemd does this)").set_defaults(fn=cmd_web)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(message)s")
    if not getattr(args, "fn", None):
        args = p.parse_args(["status"])
    return args.fn(args)
