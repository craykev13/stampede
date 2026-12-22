#!/usr/bin/env python3
"""Stampede installer.

    sudo python3 install.py              # install or update (asks a few questions)
    sudo python3 install.py --yes        # accept the detected answers
    sudo python3 install.py --dry-run    # show what it would do, change nothing
    sudo python3 install.py --uninstall  # remove it (keeps settings and history)
    sudo python3 install.py --uninstall --purge   # remove settings and history too

Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = "/opt/stampede"
BIN = "/usr/local/bin/stampede"
ETC = "/etc/stampede"
CONF = f"{ETC}/stampede.toml"
STATE = "/var/lib/stampede"
UNITS = ["stampede-agent.service", "stampede-web.service"]
UNIT_DIR = "/etc/systemd/system"
USER = "stampede"

WRAPPER = f"""#!/usr/bin/python3 -I
import sys
sys.path.insert(0, "{APP_DIR}")
from stampede.cli import main
raise SystemExit(main())
"""

DRY = False
P = None          # the progress display while steps run

sys.path.insert(0, HERE)
from stampede.progress import Progress  # noqa: E402  (stdlib only, ships in this repo)


def say(msg: str = "") -> None:
    print(msg, flush=True)


def step(msg: str) -> None:
    """One low-level action. Shown in a dry run; in a real run only failures are shown."""
    if DRY:
        (P.note if P else say)("would: " + msg)


def run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess | None:
    step(" ".join(cmd))
    if DRY:
        return None
    return subprocess.run(cmd, check=check, capture_output=True, text=True)


def ask(question: str, default: str, yes: bool) -> str:
    if yes or not sys.stdin.isatty():
        say(f"  {question}: {default}")
        return default
    ans = input(f"  {question} [{default}]: ").strip()
    return ans or default


def write(path: str, text: str, mode: int = 0o644) -> None:
    step(f"write {path}")
    if DRY:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".new"
    with open(tmp, "w") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def agent_answers(within: float = 25.0) -> bool:
    """True once the freshly started agent answers a status request."""
    from stampede import agent
    import time
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            if agent.ask({"op": "status"}, timeout=3).get("ok"):
                return True
        except (OSError, ValueError):
            pass
        time.sleep(1)
    return False


# ---------------------------------------------------------------- detection

def detect_share() -> tuple[str | None, str | None]:
    """First CIFS/NFS share in /etc/fstab: (host, mountpoint)."""
    try:
        text = open("/etc/fstab").read()
    except OSError:
        return None, None
    for line in text.splitlines():
        f = line.split()
        if len(f) >= 3 and not f[0].startswith("#") and f[2] in ("cifs", "smb3", "nfs", "nfs4"):
            m = re.match(r"(?://)?([^/:]+)", f[0])
            return (m.group(1) if m else None), f[1]
    return None, None


def detect_nextcloud() -> tuple[str | None, str | None]:
    """(container name, local URL) for a container whose image mentions nextcloud."""
    if not shutil.which("docker"):
        return None, None
    try:
        out = subprocess.run(["docker", "ps", "-a", "--format", "{{json .}}"],
                             capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    for line in out.splitlines():
        try:
            c = json.loads(line)
        except ValueError:
            continue
        if "nextcloud" in c.get("Image", "").lower():
            port = None
            for m in re.finditer(r"(?:[\d.]+|\[::\]):(\d+)->80/tcp", c.get("Ports", "")):
                port = m.group(1)
            url = f"http://127.0.0.1:{port}" if port else "http://127.0.0.1"
            return c.get("Names"), url
    return None, None


def toml_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


# ---------------------------------------------------------------- install / uninstall

def preflight() -> None:
    if not sys.platform.startswith("linux"):
        sys.exit("Stampede only runs on Linux.")
    if sys.version_info < (3, 11):
        sys.exit("Stampede needs Python 3.11 or newer.")
    if os.geteuid() != 0 and not DRY:
        sys.exit("Run with sudo: sudo python3 install.py")
    if not shutil.which("systemctl"):
        sys.exit("Stampede needs systemd.")
    missing = [t for t in ("mount",) if not shutil.which(t)]
    if missing:
        sys.exit("Missing tools: " + ", ".join(missing))
    for opt, why in (("ping", "NAS ping times"), ("iw", "WiFi link speed (sudo apt install iw)"), ("vcgencmd", "Pi power/throttle flags"),
                     ("docker", "Nextcloud and container checks"), ("tailscale", "Tailscale status")):
        if not shutil.which(opt):
            say(f"  note: '{opt}' not found, so no {why}")


def install(args) -> None:
    preflight()
    say("\nStampede installer\n")
    host, mount = detect_share()
    name, url = detect_nextcloud()
    fresh = not os.path.exists(CONF)
    if fresh:
        say("A few settings (press Enter to keep what's in brackets):")
        host = ask("NAS address", host or "192.168.8.140", args.yes)
        mount = ask("Where the share is mounted", mount or "/mnt/nas_photos", args.yes)
        name = ask("Nextcloud container name", name or "nextcloud", args.yes)
        url = ask("Nextcloud local address", url or "http://127.0.0.1:8080", args.yes)
        port = ask("Admin page port", "8490", args.yes)
        if not port.isdigit():
            sys.exit("Port must be a number.")
    else:
        say(f"Keeping your settings in {CONF}")
    say("")

    global P
    title = "Installing Stampede" + (" (dry run, nothing is changed)" if DRY else "")
    with Progress(title, total=6) as P:
        P.step("Creating the stampede user")
        if subprocess.run(["id", USER], capture_output=True).returncode != 0:
            run(["useradd", "--system", "--no-create-home", "--home-dir", "/nonexistent",
                 "--shell", "/usr/sbin/nologin", USER])
        sudo_user = os.environ.get("SUDO_USER")
        if sudo_user and sudo_user != "root":
            run(["usermod", "-aG", USER, sudo_user])  # lets `stampede status` work without sudo

        P.step("Copying the program")
        step(f"copy program to {APP_DIR}")
        if not DRY:
            tmp = APP_DIR + ".new"
            shutil.rmtree(tmp, ignore_errors=True)
            os.makedirs(tmp)
            shutil.copytree(os.path.join(HERE, "stampede"), os.path.join(tmp, "stampede"),
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            shutil.rmtree(APP_DIR, ignore_errors=True)
            os.rename(tmp, APP_DIR)
            subprocess.run(["chmod", "-R", "go-w,a+rX", APP_DIR], check=True)
        write(BIN, WRAPPER, 0o755)

        P.step("Writing settings" if fresh else "Keeping your settings")
        if fresh:
            from stampede.config import render_example
            text = render_example()
            text = text.replace('host = "192.168.8.140"', f"host = {toml_str(host)}", 1)
            text = text.replace('mount = "/mnt/nas_photos"', f"mount = {toml_str(mount)}", 1)
            text = text.replace('container = "nextcloud"', f"container = {toml_str(name)}", 1)
            text = text.replace('url = "http://127.0.0.1:8080"', f"url = {toml_str(url)}", 1)
            text = text.replace("port = 8490", f"port = {int(port)}", 1)
            write(CONF, text, 0o644)
            if not DRY:
                os.chmod(ETC, 0o755)

        P.step("Installing the services")
        for u in UNITS:
            step(f"install {UNIT_DIR}/{u}")
            if not DRY:
                shutil.copy(os.path.join(HERE, "systemd", u), os.path.join(UNIT_DIR, u))
        run(["systemctl", "daemon-reload"])
        run(["systemctl", "enable", *UNITS])

        P.step("Starting Stampede")
        run(["systemctl", "restart", *UNITS])

        P.step("Checking that it answers")
        if not DRY and not agent_answers():
            P.note("The agent didn't answer within 25 s. Check: systemctl status stampede-agent")
    P = None

    # password
    pw_file = f"{ETC}/web.pass"
    if not os.path.exists(pw_file) and not DRY:
        say("\nSet a password for the admin page:")
        if sys.stdin.isatty():
            subprocess.run([BIN, "password"])
        else:
            say(f"  (not a terminal) run later: sudo stampede password")

    say("")
    try:
        import tomllib
        port = tomllib.load(open(CONF, "rb"))["web"]["port"] if not DRY else 8490
    except (OSError, KeyError, ValueError):
        port = 8490
    ips = subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split()
    ts = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True).stdout.split() \
        if shutil.which("tailscale") else []
    for ip in [i for i in ips if "." in i and not i.startswith("172.")][:2]:
        say(f"  Admin page:            http://{ip}:{port}")
    for ip in ts[:1]:
        say(f"  From anywhere (Tailscale): http://{ip}:{port}")
    say("  From the terminal:     stampede status")
    if sudo_user:
        say(f"  (log out and back in once so '{sudo_user}' can run it without sudo)")


def uninstall(args) -> None:
    global P
    if os.geteuid() != 0 and not DRY:
        sys.exit("Run with sudo.")
    say("")
    with Progress("Removing Stampede" + (" (dry run)" if DRY else ""), total=4 if args.purge else 3) as P:
        P.step("Stopping the services")
        run(["systemctl", "disable", "--now", *UNITS], check=False)

        P.step("Removing the service files")
        for u in UNITS:
            p = os.path.join(UNIT_DIR, u)
            if os.path.exists(p):
                step(f"remove {p}")
                if not DRY:
                    os.remove(p)
        run(["systemctl", "daemon-reload"], check=False)

        P.step("Removing the program")
        for p in (BIN, APP_DIR):
            if os.path.exists(p):
                step(f"remove {p}")
                if not DRY:
                    shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)

        if args.purge:
            P.step("Removing settings and history")
            for p in (ETC, STATE):
                if os.path.exists(p):
                    step(f"remove {p}")
                    if not DRY:
                        shutil.rmtree(p)
            run(["userdel", USER], check=False)
    P = None
    if not args.purge:
        say(f"Kept {ETC} (settings, password) and {STATE} (history). Add --purge to remove them.")


def main() -> None:
    global DRY
    p = argparse.ArgumentParser(description="Install Stampede")
    p.add_argument("--yes", "-y", action="store_true", help="accept detected answers")
    p.add_argument("--dry-run", action="store_true", help="show what would happen")
    p.add_argument("--uninstall", action="store_true")
    p.add_argument("--purge", action="store_true", help="with --uninstall: also delete settings/history")
    args = p.parse_args()
    DRY = args.dry_run
    try:
        uninstall(args) if args.uninstall else install(args)
    except subprocess.CalledProcessError as e:
        sys.exit(f"\nFailed: {' '.join(e.cmd)}\n{(e.stderr or e.stdout or '').strip()}")


if __name__ == "__main__":
    main()
