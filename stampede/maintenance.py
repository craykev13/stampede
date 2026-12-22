"""Maintenance mode: taking Nextcloud and the NAS share down on purpose, and back up again.

    prepare   stop Nextcloud, then unmount the share normally   (before risky upgrades)
    online    mount the share, check it answers, start Nextcloud, wait for its page
    detach    lazy-unmount (umount -l) a stuck or unreachable share; Nextcloud is left alone

While maintenance is on, the share being gone and Nextcloud being stopped are expected,
so they don't raise alarms. It survives agent restarts, but a reboot ends it: fstab and
Docker bring everything back on their own at boot, so whatever is really there wins.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time

from stampede import docker_api, probes

STATE_KEY = "maintenance"


class Busy(Exception):
    pass


def _noop(*_a, **_k):
    pass


def _last_line(r: subprocess.CompletedProcess, fallback: str) -> str:
    lines = ((r.stderr or "") + "\n" + (r.stdout or "")).strip().splitlines()
    return lines[-1].strip() if lines else fallback


def holders(path: str) -> list[str]:
    """Which programs are keeping a mount busy, as 'name (pid)'."""
    try:
        r = subprocess.run(["fuser", "-m", path], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return []
    out = []
    for tok in r.stdout.split():
        pid = "".join(ch for ch in tok if ch.isdigit())
        if not pid or pid == str(os.getpid()):
            continue
        try:
            with open(f"/proc/{pid}/comm") as f:
                out.append(f"{f.read().strip()} ({pid})")
        except OSError:
            out.append(pid)
    return out[:6]


class Maintenance:
    def __init__(self, cfg: dict, store, boot_id_fn=probes.read_boot_id, run=subprocess.run,
                 docker=docker_api, http_status=probes.http_status, sleep=time.sleep):
        self.cfg = cfg
        self.store = store
        self.boot_id_fn = boot_id_fn
        self.run = run
        self.docker = docker
        self.http_status = http_status
        self.sleep = sleep
        self.busy = threading.Lock()
        raw = store.get(STATE_KEY)
        self.state: dict | None = json.loads(raw) if raw else None

    # ---------------------------------------------------------------- state
    def _set(self, mode: str, who: str, **extra) -> None:
        self.state = {"mode": mode, "since": int(time.time()), "who": who,
                      "boot_id": self.boot_id_fn() or "unknown", **extra}
        self.store.put(STATE_KEY, json.dumps(self.state))

    def _clear(self) -> None:
        self.state = None
        self.store.put(STATE_KEY, "")

    def check_boot(self) -> None:
        """Called at agent start: a reboot since maintenance began ends it."""
        if self.state and self.state.get("boot_id") != (self.boot_id_fn() or "unknown"):
            self._clear()
            self.store.add_event("maintenance", "info",
                                 "Maintenance ended by reboot (the share and Nextcloud start on their own at boot)")

    def public(self) -> dict | None:
        if not self.state:
            return None
        return {k: self.state[k] for k in ("mode", "since", "who") if k in self.state}

    # ---------------------------------------------------------------- helpers
    @property
    def mount(self) -> str:
        return self.cfg["nas"]["mount"]

    @property
    def container(self) -> str:
        return self.cfg["nextcloud"]["container"]

    def _mounted(self) -> bool:
        return probes.parse_mount(probes._read("/proc/mounts") or "", self.mount) is not None

    def _nc_state(self) -> str:
        try:
            return self.docker.inspect(self.container).get("state", "unknown")
        except docker_api.DockerError as e:
            return "missing" if "No such container" in str(e) else "unknown"

    def _guard(self):
        if not self.busy.acquire(blocking=False):
            raise Busy("Another maintenance step is still running. Give it a minute.")

    # ---------------------------------------------------------------- prepare
    def prepare(self, who: str, report=_noop) -> dict:
        self._guard()
        try:
            if self.state:
                return {"ok": False, "error": "Already in maintenance mode. Use 'Bring back online' first."}
            report("Stopping Nextcloud", 1, 3)
            was = self._nc_state()
            if was == "missing":
                return {"ok": False, "error": f"No container named '{self.container}'. Nothing was changed."}
            if was == "unknown":
                return {"ok": False, "error": "Can't reach Docker to check Nextcloud. Nothing was changed."}
            stopped_it = False
            if was == "running":
                try:
                    self.docker.action(self.container, "stop")
                    stopped_it = True
                except docker_api.DockerError as e:
                    self.store.add_event("maintenance", "bad", f"Prepare stopped: couldn't stop Nextcloud: {e} ({who})")
                    return {"ok": False, "error": f"Couldn't stop Nextcloud ({e}). Nothing was unmounted."}

            def undo(why: str) -> dict:
                note = ""
                if stopped_it:
                    try:
                        self.docker.action(self.container, "start")
                        note = " Nextcloud was started again."
                    except docker_api.DockerError as e:
                        note = f" Starting Nextcloud again also failed ({e})."
                self.store.add_event("maintenance", "bad", f"Prepare stopped: {why}{note} ({who})")
                return {"ok": False, "error": why + note}

            report("Unmounting the NAS share", 2, 3)
            if self._mounted():
                try:
                    r = self.run(["umount", self.mount], capture_output=True, text=True, timeout=20)
                except subprocess.TimeoutExpired:
                    return undo("Unmounting timed out, so the share is probably stuck. "
                                "Use Emergency detach instead.")
                if r.returncode != 0:
                    msg = _last_line(r, "umount failed")
                    if "busy" in msg.lower():
                        users = holders(self.mount)
                        who_uses = f" In use by: {', '.join(users)}." if users else ""
                        return undo(f"The share is busy.{who_uses} Close whatever is using it and try again.")
                    return undo(f"Unmounting failed: {msg}.")

            report("Saving maintenance state", 3, 3)
            self._set("upgrade", who, nextcloud_was=was)
            self.store.add_event("maintenance", "info",
                                 f"Maintenance started: Nextcloud stopped, NAS share unmounted ({who})")
            return {"ok": True, "message": "Ready for the upgrade. Nextcloud is stopped and the share is unmounted."}
        finally:
            self.busy.release()

    # ---------------------------------------------------------------- online
    def online(self, who: str, report=_noop, wait_secs: int = 90) -> dict:
        self._guard()
        try:
            report("Mounting the NAS share", 1, 4)
            if self._mounted():
                state, _ = probes.StatProbe(self.mount, timeout=4).check()
                if state != "ok":   # still stuck from before: detach it so a fresh mount can go in
                    self.run(["umount", "-l", self.mount], capture_output=True, timeout=20)
            if not self._mounted():
                try:
                    r = self.run(["mount", self.mount], capture_output=True, text=True, timeout=60)
                except subprocess.TimeoutExpired:
                    return self._online_failed("Mounting timed out. Is the LinkStation on and reachable?", who)
                if r.returncode != 0:
                    return self._online_failed(f"Mounting failed: {_last_line(r, 'mount failed')}.", who)

            report("Checking the share answers", 2, 4)
            state, _ = probes.StatProbe(self.mount, timeout=5).check()
            if state != "ok":
                return self._online_failed("The share mounted but isn't answering.", who)

            report("Starting Nextcloud", 3, 4)
            if self._nc_state() != "running":
                try:
                    self.docker.action(self.container, "start")
                except docker_api.DockerError as e:
                    return self._online_failed(f"The share is back, but Nextcloud wouldn't start ({e}).", who)

            report("Waiting for Nextcloud to answer", 4, 4)
            deadline = time.monotonic() + wait_secs
            answering = False
            while time.monotonic() < deadline:
                if self.http_status(self.cfg["nextcloud"]["url"]).get("answering"):
                    answering = True
                    break
                self.sleep(2)
            self._clear()
            if not answering:
                self.store.add_event("maintenance", "warn",
                                     f"Maintenance ended, but Nextcloud isn't answering yet ({who})")
                return {"ok": False, "error": f"The share is mounted and Nextcloud started, but its page "
                                              f"didn't answer within {wait_secs} s. Maintenance mode is off, "
                                              f"so Stampede will show what's wrong."}
            self.store.add_event("maintenance", "ok",
                                 f"Back online: NAS share mounted, Nextcloud answering ({who})")
            return {"ok": True, "message": "Back online. The share is mounted and Nextcloud is answering."}
        finally:
            self.busy.release()

    def _online_failed(self, why: str, who: str) -> dict:
        self.store.add_event("maintenance", "bad", f"Bring back online failed: {why} ({who})")
        return {"ok": False, "error": why + " Nextcloud was left stopped and maintenance mode stays on."}

    # ---------------------------------------------------------------- detach
    def detach(self, who: str, report=_noop) -> dict:
        self._guard()
        try:
            report("Detaching the NAS share", 1, 2)
            if self._mounted():
                try:
                    r = self.run(["umount", "-l", self.mount], capture_output=True, text=True, timeout=20)
                except subprocess.TimeoutExpired:
                    return {"ok": False, "error": "Even the lazy unmount timed out. A reboot will clear it."}
                if r.returncode != 0:
                    return {"ok": False, "error": f"Detach failed: {_last_line(r, 'umount -l failed')}."}
            report("Saving maintenance state", 2, 2)
            if not self.state:
                self._set("emergency", who)
            self.store.add_event("maintenance", "warn",
                                 f"Emergency detach: NAS share detached, Nextcloud left as it was ({who})")
            return {"ok": True, "message": "Share detached. Use 'Bring back online' when the NAS is reachable."}
        finally:
            self.busy.release()
