"""The Stampede agent: the one process that runs as root.

It samples the Pi every few seconds, keeps history, notices when things change, and does the
few things the admin page is allowed to ask for. The web page talks to it over a local socket
and can only ask for the fixed list of requests in `Agent.handle`.
"""

from __future__ import annotations

import grp
import json
import logging
import os
import signal
import socket
import socketserver
import subprocess
import threading
import time

from stampede import __version__, config, docker_api, health, probes
from stampede.maintenance import Busy, Maintenance
from stampede.store import Store

log = logging.getLogger("stampede.agent")

SOCKET_NAME = "agent.sock"
WEB_GROUP = "stampede"


def fstab_hint(mountpoint: str, fstab_text: str | None) -> str | None:
    """A suggestion if the fstab line for the share can stall boot when the NAS or WiFi is down."""
    if not fstab_text:
        return None
    for line in fstab_text.splitlines():
        f = line.split()
        if len(f) >= 4 and not f[0].startswith("#") and f[1] == mountpoint:
            opts = f[3].split(",")
            missing = [o for o in ("nofail", "_netdev") if o not in opts]
            if missing:
                return ("Adding " + ",".join(missing) + " to this share's fstab options stops a "
                        "missing NAS from holding up boot.")
            return None
    return None


class Agent:
    def __init__(self, cfg: dict, store: Store):
        self.cfg = cfg
        self.store = store
        self.hostname = socket.gethostname()
        self.status: dict = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self._prev_cpu = None
        self._prev_net = None
        self._prev_net_t = None
        self._last = {}            # last seen states, for change events
        self._throttle_seen = 0
        self._probe = probes.StatProbe(cfg["nas"]["mount"], timeout=4.0)
        self._slow_checks_in_a_row = 0
        self._last_usage = None
        self._slow: dict = {"tailscale": {"state": "checking"}, "nc_mem": None}
        self._slow_at = 0.0
        self._updates: dict = {}
        self._updates_at = 0.0
        self._updating = threading.Lock()
        self._boot: dict = {}
        self.maint = Maintenance(cfg, store)
        self.led = None
        if cfg["led"]["enabled"]:
            from stampede.led import StatusLed
            self.led = StatusLed(lambda: self.status, cfg["led"])

    # ------------------------------------------------------------ boot bookkeeping

    def note_boot(self) -> None:
        """Works out whether the last shutdown was clean, once per boot."""
        boot_id = probes.read_boot_id() or "unknown"
        marker = os.path.join(config.STATE_DIR, "clean-stop")
        last = self.store.get("boot_id")
        try:
            with open(marker) as f:
                marked = f.read().strip()
        except OSError:
            marked = None
        if last != boot_id:
            if last is None:
                clean = None
                self.store.add_event("first_run", "info", "Stampede started for the first time")
            elif marked == last:
                clean = True
                self.store.add_event("boot", "info", "Pi started after a clean shutdown")
            else:
                clean = False
                self.store.add_event("boot", "warn",
                                     "Pi started after a power cut or crash (no clean shutdown)")
                self.store.add_event("unclean", "warn", "unclean shutdown")
            self.store.put("boot_id", boot_id)
            self.store.put("last_boot_clean", json.dumps(clean))
        try:
            os.remove(marker)
        except OSError:
            pass
        self._boot_id = boot_id

    def mark_clean_stop(self) -> None:
        try:
            os.makedirs(config.STATE_DIR, exist_ok=True)
            with open(os.path.join(config.STATE_DIR, "clean-stop"), "w") as f:
                f.write(self._boot_id)
        except OSError:
            pass

    def boot_info(self, now: int) -> dict:
        month = now - 30 * 86400
        uptime = probes.read_uptime()
        return {
            "boot_time": int(now - uptime) if uptime else None,
            "last_boot_clean": json.loads(self.store.get("last_boot_clean") or "null"),
            "boots_30d": self.store.count_events("boot", month),
            "unclean_30d": self.store.count_events("unclean", month),
        }

    # ------------------------------------------------------------ sampling

    def _slow_checks(self) -> None:
        """Things that take a second or two; refreshed every minute or so."""
        self._slow["tailscale"] = probes.read_tailscale()
        try:
            self._slow["nc_mem"] = docker_api.memory_usage(self.cfg["nextcloud"]["container"])
        except docker_api.DockerError:
            self._slow["nc_mem"] = None

    def check_updates(self) -> None:
        if not self._updating.acquire(blocking=False):
            return
        try:
            out = probes.occ(self.cfg["nextcloud"]["container"], "update:check", timeout=120)
            if out is None:
                self._updates = {"error": "couldn't run the update check", "checked_at": int(time.time())}
            else:
                self._updates = probes.parse_update_check(out) | {"checked_at": int(time.time())}
        finally:
            self._updates_at = time.monotonic()
            self._updating.release()

    def collect(self) -> dict:
        cfg = self.cfg
        now = time.time()

        # Pi
        cpu_now = probes.parse_cpu_times(probes._read("/proc/stat") or "")
        cpu = probes.cpu_percent(self._prev_cpu, cpu_now)
        self._prev_cpu = cpu_now
        thr = probes.read_throttled()
        pi = {
            "cpu": cpu,
            "temp": probes.read_temp(),
            "freq_mhz": probes.read_cpu_freq(),
            "mem": probes.parse_meminfo(probes._read("/proc/meminfo") or ""),
            "load": probes.read_load(),
            "disk": probes.disk_usage("/"),
            "uptime": probes.read_uptime(),
            "throttled": {"value": thr, "flags": probes.describe_throttled(thr)},
            "model": probes.read_model(),
            "os": probes.read_os_name(),
        }

        # Network
        iface_cfg = cfg["network"]["interface"]
        route_iface, gw = probes.parse_default_iface(probes._read("/proc/net/route") or "")
        iface = iface_cfg or route_iface
        net: dict = {"iface": iface, "gateway": gw, "ip": None, "kind": None}
        if iface:
            net["ip"] = probes.read_iface_addr(iface)
            is_wifi = os.path.isdir(probes._p(f"/sys/class/net/{iface}/wireless"))
            net["kind"] = "wifi" if is_wifi else "wired"
            counters = probes.parse_net_dev(probes._read("/proc/net/dev") or "").get(iface)
            if counters:
                net["rx_total"], net["tx_total"] = counters
                if self._prev_net and self._prev_net_t:
                    dt = now - self._prev_net_t
                    if dt > 0:
                        net["rx_bps"] = max(0, (counters[0] - self._prev_net[0]) / dt)
                        net["tx_bps"] = max(0, (counters[1] - self._prev_net[1]) / dt)
                self._prev_net, self._prev_net_t = counters, now
            if is_wifi:
                wifi = probes.parse_iw_link(probes._run(["iw", "dev", iface, "link"]) or "")
                pw = probes.parse_wireless(probes._read("/proc/net/wireless") or "", iface)
                if pw:
                    wifi.setdefault("signal_dbm", pw["signal_dbm"])
                    wifi["quality"] = pw["quality"]
                    wifi["connected"] = True
                net["wifi"] = wifi
        elif not iface_cfg:
            # No default route at all: on this Pi that means WiFi dropped.
            for name in sorted(os.listdir(probes._p("/sys/class/net")) if os.path.isdir(
                    probes._p("/sys/class/net")) else []):
                if os.path.isdir(probes._p(f"/sys/class/net/{name}/wireless")):
                    net.update(iface=name, kind="wifi", wifi={"connected": False})
                    break
        net["tailscale"] = self._slow["tailscale"]

        # NAS
        n = cfg["nas"]
        mnt = probes.parse_mount(probes._read("/proc/mounts") or "", n["mount"])
        nas: dict = {"host": n["host"], "mount": n["mount"]}
        if mnt:
            state, usage = self._probe.check()
            nas.update(mnt)
            nas["state"], nas["usage"] = self._judge_mount(state, usage)
        else:
            nas["state"] = "not mounted"
        nas["ping_ms"] = probes.ping_ms(n["host"])
        nas["smb_open"] = probes.tcp_open(n["host"], n["smb_port"], timeout=2.0)
        nas["reachable"] = nas["ping_ms"] is not None or nas["smb_open"]
        nas["fstab_hint"] = fstab_hint(n["mount"], probes._read("/etc/fstab"))

        # Nextcloud
        nc_cfg = cfg["nextcloud"]
        nc: dict = {"name": nc_cfg["container"]}
        try:
            nc["container"] = docker_api.inspect(nc_cfg["container"])
        except docker_api.DockerError as e:
            msg = str(e)
            nc["container"] = {"state": "missing" if "No such container" in msg else "unknown"}
            if "No such container" not in msg:
                nc["error"] = msg
        nc["http"] = probes.http_status(nc_cfg["url"])
        nc["mem"] = self._slow["nc_mem"]
        nc["updates"] = self._updates

        status = {
            "ts": int(now),
            "hostname": self.hostname,
            "version": __version__,
            "pi": pi,
            "network": net,
            "nas": nas,
            "nextcloud": nc,
            "boot": self.boot_info(int(now)),
            "actions": dict(cfg["actions"]),
            "maintenance": self.maint.public(),
        }
        status["problems"] = health.evaluate(status, cfg["thresholds"], now=now)
        status["overall"] = health.overall(status["problems"])
        return status

    STALE_AFTER_CHECKS = 3   # ~15 s of no answer before calling the share stuck

    def _judge_mount(self, state: str, usage: dict | None) -> tuple[str, dict | None]:
        """One slow answer on a laggy link isn't a stuck share; several in a row is."""
        if state == "ok":
            self._slow_checks_in_a_row = 0
            self._last_usage = usage
            return "mounted", usage
        if state == "stale":
            self._slow_checks_in_a_row += 1
            if self._slow_checks_in_a_row < self.STALE_AFTER_CHECKS:
                return "mounted", self._last_usage
            return "stale", None
        self._slow_checks_in_a_row = 0
        return "error", None

    def sample_row(self, st: dict) -> dict:
        pi, net, nas, nc = st["pi"], st["network"], st["nas"], st["nextcloud"]
        wifi = net.get("wifi") or {}
        return {
            "cpu": pi["cpu"], "temp": pi["temp"],
            "mem_pct": (pi["mem"] or {}).get("percent"),
            "load1": (pi["load"] or [None])[0],
            "disk_pct": (pi["disk"] or {}).get("percent"),
            "wifi_dbm": wifi.get("signal_dbm") if wifi.get("connected") else None,
            "wifi_mbit": wifi.get("tx_mbit"),
            "rx_bps": net.get("rx_bps"), "tx_bps": net.get("tx_bps"),
            "nas_ms": nas.get("ping_ms"),
            "nas_up": 1.0 if nas.get("reachable") else 0.0,
            # in maintenance the share and Nextcloud are down on purpose: record "no data", not "down"
            "nas_mounted": None if st.get("maintenance") else 1.0 if nas.get("state") == "mounted" else 0.0,
            "nas_used": (nas.get("usage") or {}).get("used"),
            "nc_up": None if st.get("maintenance") else 1.0 if (nc.get("http") or {}).get("answering") else 0.0,
            "nc_ms": (nc.get("http") or {}).get("ms"),
            "nc_mem": nc.get("mem"),
        }

    def note_changes(self, st: dict) -> None:
        """Logs an event whenever something flips state."""
        net, nas, nc = st["network"], st["nas"], st["nextcloud"]
        wifi = net.get("wifi")
        watch = {
            "wifi": None if wifi is None else ("up:" + str(wifi.get("ssid", "")) if wifi.get("connected") else "down"),
            "nas_mount": nas.get("state"),
            "nas_host": "up" if nas.get("reachable") else "down",
            "nc_container": (nc.get("container") or {}).get("state"),
            "nc_http": "up" if (nc.get("http") or {}).get("answering") else "down",
            "tailscale": (net.get("tailscale") or {}).get("state"),
        }
        msgs = {
            ("wifi", "down"): ("bad", "WiFi disconnected"),
            ("nas_mount", "stale"): ("bad", "NAS share got stuck (not answering)"),
            ("nas_mount", "not mounted"): ("bad", "NAS share unmounted"),
            ("nas_mount", "mounted"): ("ok", "NAS share mounted and answering"),
            ("nas_host", "down"): ("bad", "LinkStation stopped answering"),
            ("nas_host", "up"): ("ok", "LinkStation is answering"),
            ("nc_http", "down"): ("bad", "Nextcloud web page stopped answering"),
            ("nc_http", "up"): ("ok", "Nextcloud web page is answering"),
        }
        for key, val in watch.items():
            old = self._last.get(key, "__first__")
            if val == old or val is None or val == "checking":
                continue
            self._last[key] = val
            if old == "__first__":
                continue  # don't log the starting state
            if key == "wifi" and val.startswith("up:"):
                level, text = "ok", f"WiFi connected to {val[3:] or 'network'}"
            elif key == "nc_container":
                level, text = ("ok" if val == "running" else "bad"), f"Nextcloud container is now {val}"
            elif key == "tailscale":
                level, text = ("ok" if val == "connected" else "warn"), f"Tailscale is now {val}"
            else:
                level, text = msgs.get((key, val), ("info", f"{key} is now {val}"))
            if st.get("maintenance") and level == "bad" and key in ("nas_mount", "nc_container", "nc_http"):
                level, text = "info", text + " (maintenance)"
            self.store.add_event(key.split("_")[0], level, text, ts=st["ts"])
        thr = (st["pi"]["throttled"] or {}).get("value") or 0
        new = (thr & 0xF0000) & ~self._throttle_seen
        if new:
            flags = probes.describe_throttled(new)
            self.store.add_event("power", "warn", "Since boot: " + ", ".join(flags), ts=st["ts"])
            self._throttle_seen |= new

    def write_attention(self, st: dict) -> None:
        """/run/stampede/attention: first line ok|warn|bad, then reasons. For a status LED."""
        try:
            os.makedirs(config.RUN_DIR, exist_ok=True)
            tmp = os.path.join(config.RUN_DIR, ".attention")
            with open(tmp, "w") as f:
                f.write(st["overall"] + "\n")
                for p in st["problems"]:
                    f.write(f"{p['level']}: {p['text']}\n")
            os.chmod(tmp, 0o644)
            os.replace(tmp, os.path.join(config.RUN_DIR, "attention"))
        except OSError as e:
            log.warning("can't write attention file: %s", e)

    def tick(self) -> dict:
        if time.monotonic() - self._slow_at > 60:
            self._slow_checks()
            self._slow_at = time.monotonic()
        hours = self.cfg["nextcloud"]["update_check_hours"]
        if hours > 0 and (not self._updates_at or time.monotonic() - self._updates_at > hours * 3600):
            self._updates_at = time.monotonic()
            threading.Thread(target=self.check_updates, daemon=True).start()
        st = self.collect()
        with self.lock:
            self.status = st
        return st

    def run(self) -> None:
        every = self.cfg["history"]["sample_seconds"]
        self.note_boot()
        self.maint.check_boot()
        if self.led:
            self.led.start()
        self.tick()          # first CPU / network numbers need two readings
        time.sleep(2)
        last_store = 0.0
        last_prune = 0.0
        while not self.stop.is_set():
            t0 = time.monotonic()
            try:
                st = self.tick()
                self.note_changes(st)
                self.write_attention(st)
                if t0 - last_store >= every - 0.5:
                    self.store.add_sample(st["ts"], self.sample_row(st))
                    last_store = t0
                if t0 - last_prune > 3600:
                    self.store.prune(self.cfg["history"]["keep_days"])
                    last_prune = t0
            except Exception:
                log.exception("sample failed")
            # live numbers refresh every 5 s; history is written every `sample_seconds`
            self.stop.wait(max(1.0, 5.0 - (time.monotonic() - t0)))

    # ------------------------------------------------------------ requests from the page

    def handle(self, req: dict) -> dict:
        what = req.get("op")
        if what == "status":
            with self.lock:
                return {"ok": True, "status": self.status}
        if what == "history":
            try:
                return {"ok": True, "history": self.store.history(str(req.get("range", "6h")))}
            except ValueError as e:
                return {"ok": False, "error": str(e)}
        if what == "events":
            limit = req.get("limit", 100)
            if not isinstance(limit, int) or not 1 <= limit <= 1000:
                limit = 100
            return {"ok": True, "events": self.store.events(limit)}
        if what == "containers":
            try:
                return {"ok": True, "containers": docker_api.list_containers()}
            except docker_api.DockerError as e:
                return {"ok": False, "error": str(e)}
        if what == "action":
            return self.do_action(req)
        if what == "led_test":
            if not self.led:
                return {"ok": False, "error": "the status LED is off: set [led] enabled = true in /etc/stampede/stampede.toml"}
            if not self.led.is_alive():
                return {"ok": False, "error": "the status LED couldn't start; check: journalctl -u stampede-agent | grep LED"}
            from stampede.led import TEST_ORDER, TEST_STEP
            self.led.request_test()
            return {"ok": True, "order": TEST_ORDER, "step": TEST_STEP}
        return {"ok": False, "error": "unknown request"}

    def do_action(self, req: dict, report=None) -> dict:
        act = req.get("action")
        report = report or (lambda *a: None)
        allowed = self.cfg["actions"]
        who = str(req.get("who", "admin page"))[:40]

        if act in ("start", "stop", "restart"):
            if not allowed["docker"]:
                return {"ok": False, "error": "container controls are turned off in settings"}
            name = req.get("target")
            try:
                names = {c["name"] for c in docker_api.list_containers()}
                if name not in names:
                    return {"ok": False, "error": "no container by that name"}
                docker_api.action(name, act)
            except docker_api.DockerError as e:
                self.store.add_event("action", "bad", f"{act} {name} failed: {e}")
                return {"ok": False, "error": str(e)}
            self.store.add_event("action", "info", f"{act.capitalize()}ed {name} ({who})"
                                 .replace("Stoped", "Stopped"))
            return {"ok": True, "message": f"{name}: {act} done"}

        if act == "remount":
            if not allowed["remount"]:
                return {"ok": False, "error": "remount is turned off in settings"}
            return self.remount(who)

        if act in ("prepare", "online", "detach"):
            if not allowed["maintenance"]:
                return {"ok": False, "error": "maintenance actions are turned off in settings"}
            try:
                return getattr(self.maint, act)(who, report)
            except Busy as e:
                return {"ok": False, "error": str(e)}

        if act == "check_updates":
            threading.Thread(target=self.check_updates, daemon=True).start()
            return {"ok": True, "message": "Checking for Nextcloud updates (takes up to a minute)"}

        if act == "reboot":
            if not allowed["reboot"]:
                return {"ok": False, "error": "reboot is turned off in settings"}
            if req.get("confirm") != self.hostname:
                return {"ok": False, "error": "type the Pi's name exactly to confirm"}
            self.store.add_event("action", "warn", f"Reboot requested ({who})")
            threading.Timer(2.0, lambda: subprocess.run(["systemctl", "reboot"])).start()
            return {"ok": True, "message": "Rebooting in 2 seconds. Give it a minute or two."}

        return {"ok": False, "error": "unknown action"}

    def remount(self, who: str) -> dict:
        mp = self.cfg["nas"]["mount"]
        mnt = probes.parse_mount(probes._read("/proc/mounts") or "", mp)
        if mnt:
            state, _ = probes.StatProbe(mp, timeout=3).check()
            if state == "ok":
                return {"ok": True, "message": "Already mounted and answering"}
            # stuck: detach it lazily so the new mount can take its place
            subprocess.run(["umount", "-l", mp], capture_output=True, timeout=20)
        try:
            r = subprocess.run(["mount", mp], capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            self.store.add_event("action", "bad", f"Remount timed out ({who})")
            return {"ok": False, "error": "mount timed out (is the LinkStation on?)"}
        if r.returncode != 0:
            err = (r.stderr or r.stdout).strip().splitlines()[-1:] or ["mount failed"]
            self.store.add_event("action", "bad", f"Remount failed: {err[0]} ({who})")
            return {"ok": False, "error": err[0]}
        self.store.add_event("action", "info", f"Remounted the NAS share ({who})")
        return {"ok": True, "message": "Mounted"}


# ---------------------------------------------------------------- socket server

class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(130)
        line = self.rfile.readline(65536)
        try:
            req = json.loads(line)
            if not isinstance(req, dict):
                raise ValueError
            if req.get("stream") and req.get("op") == "action":
                def report(label, step, total):
                    line = {"progress": label, "step": step, "of": total}
                    self.wfile.write(json.dumps(line).encode() + b"\n")
                    self.wfile.flush()
                resp = self.server.agent.do_action(req, report)
            else:
                resp = self.server.agent.handle(req)
        except ValueError:
            resp = {"ok": False, "error": "bad request"}
        except Exception as e:  # never let one bad request kill the agent
            log.exception("request failed")
            resp = {"ok": False, "error": f"agent error: {type(e).__name__}"}
        self.wfile.write(json.dumps(resp, default=str).encode() + b"\n")


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def serve(cfg: dict) -> None:
    os.makedirs(config.STATE_DIR, exist_ok=True)
    os.makedirs(config.RUN_DIR, exist_ok=True)
    store = Store(os.path.join(config.STATE_DIR, "history.db"))
    agent = Agent(cfg, store)

    path = os.path.join(config.RUN_DIR, SOCKET_NAME)
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    old = os.umask(0o117)
    server = _Server(path, _Handler)
    os.umask(old)
    server.agent = agent
    try:  # only root and the web page's user may talk to the agent
        os.chown(path, 0, grp.getgrnam(WEB_GROUP).gr_gid)
        os.chmod(path, 0o660)
    except (KeyError, PermissionError):
        log.warning("group '%s' missing or not root; socket left as is", WEB_GROUP)

    def on_term(*_):
        agent.mark_clean_stop()
        agent.stop.set()
        if agent.led:
            agent.led.request_stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("agent listening on %s", path)
    agent.run()
    if agent.led:
        agent.led.join(timeout=3)   # it switches the LED off on the way out
    server.server_close()


def ask(req: dict, timeout: float = 130, on_progress=None) -> dict:
    """Send one request to the agent (used by the web page and the CLI).

    With on_progress, the agent streams {"progress": ...} lines while it works; each one is
    handed to on_progress(label, step, total) and the last line is the answer."""
    path = os.path.join(config.RUN_DIR, SOCKET_NAME)
    if on_progress:
        req = dict(req, stream=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(path)
        s.sendall(json.dumps(req).encode() + b"\n")
        f = s.makefile("rb")
        while True:
            line = f.readline()
            if not line:
                raise ValueError("agent closed the connection")
            msg = json.loads(line)
            if "progress" in msg and "ok" not in msg:
                if on_progress:
                    on_progress(msg["progress"], msg.get("step", 0), msg.get("of", 0))
                continue
            return msg
