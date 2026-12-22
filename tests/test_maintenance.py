import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from stampede import agent, config, docker_api, health, led, maintenance, progress, store

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakeDocker:
    DockerError = docker_api.DockerError

    def __init__(self, state="running", fail=None):
        self.state = state
        self.fail = fail or set()
        self.calls = []

    def inspect(self, name):
        if self.state == "missing":
            raise docker_api.DockerError("No such container: nextcloud")
        if self.state == "unknown":
            raise docker_api.DockerError("can't reach Docker")
        return {"state": self.state}

    def action(self, name, what):
        self.calls.append(what)
        if what in self.fail:
            raise docker_api.DockerError(f"{what} failed")
        self.state = "running" if what == "start" else "exited"


class FakeRun:
    """Stands in for subprocess.run: umount/mount results by command."""

    def __init__(self, results=None):
        self.results = results or {}
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        res = self.results.get(" ".join(cmd[:2]) if cmd[1] == "-l" else cmd[0], (0, ""))
        if res == "timeout":
            raise subprocess.TimeoutExpired(cmd, 1)
        code, err = res
        return subprocess.CompletedProcess(cmd, code, "", err)


def make(tmp, docker=None, run=None, mounted=True, answering=True, boot="A"):
    cfg = config.load(os.path.join(tmp, "none.toml"))
    st = store.Store(os.path.join(tmp, "h.db"))
    m = maintenance.Maintenance(cfg, st, boot_id_fn=lambda: boot, run=run or FakeRun(),
                                docker=docker or FakeDocker(),
                                http_status=lambda url: {"answering": answering}, sleep=lambda s: None)
    m._mounted_flag = mounted
    m._mounted = lambda: m._mounted_flag
    return m, st


class Prepare(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_happy_path(self):
        d, r = FakeDocker(), FakeRun()
        m, st = make(self.tmp.name, d, r)
        steps = []
        res = m.prepare("terminal", lambda *a: steps.append(a))
        self.assertTrue(res["ok"], res)
        self.assertEqual(d.calls, ["stop"])
        self.assertEqual(r.calls, [["umount", "/mnt/nas_photos"]])      # a normal unmount, not -l
        self.assertEqual(m.public()["mode"], "upgrade")
        self.assertEqual([s[0] for s in steps], ["Stopping Nextcloud", "Unmounting the NAS share", "Saving maintenance state"])
        self.assertIn("Maintenance started", st.events()[0]["message"])

    def test_busy_share_rolls_back(self):
        d = FakeDocker()
        r = FakeRun({"umount": (32, "umount: /mnt/nas_photos: target is busy.")})
        m, st = make(self.tmp.name, d, r)
        with mock.patch.object(maintenance, "holders", return_value=["bash (4242)"]):
            res = m.prepare("terminal")
        self.assertFalse(res["ok"])
        self.assertIn("busy", res["error"])
        self.assertIn("bash (4242)", res["error"])
        self.assertIn("started again", res["error"])
        self.assertEqual(d.calls, ["stop", "start"])
        self.assertIsNone(m.public())

    def test_umount_timeout_suggests_emergency_detach(self):
        d = FakeDocker()
        m, _ = make(self.tmp.name, d, FakeRun({"umount": "timeout"}))
        res = m.prepare("t")
        self.assertIn("Emergency detach", res["error"])
        self.assertEqual(d.calls, ["stop", "start"])

    def test_stop_failure_aborts_before_unmount(self):
        r = FakeRun()
        m, _ = make(self.tmp.name, FakeDocker(fail={"stop"}), r)
        res = m.prepare("t")
        self.assertFalse(res["ok"])
        self.assertEqual(r.calls, [])
        self.assertIsNone(m.public())

    def test_no_docker_or_no_container_changes_nothing(self):
        for state in ("missing", "unknown"):
            r = FakeRun()
            m, _ = make(self.tmp.name, FakeDocker(state), r)
            self.assertFalse(m.prepare("t")["ok"])
            self.assertEqual(r.calls, [])

    def test_nextcloud_already_stopped_is_fine_and_not_restarted_on_failure(self):
        d = FakeDocker("exited")
        m, _ = make(self.tmp.name, d, FakeRun({"umount": (1, "some error")}))
        res = m.prepare("t")
        self.assertFalse(res["ok"])
        self.assertEqual(d.calls, [])     # we didn't stop it, so we don't start it

    def test_twice(self):
        m, _ = make(self.tmp.name)
        self.assertTrue(m.prepare("t")["ok"])
        self.assertIn("Already", m.prepare("t")["error"])

    def test_one_at_a_time(self):
        m, _ = make(self.tmp.name)
        m.busy.acquire()
        with self.assertRaises(maintenance.Busy):
            m.prepare("t")


class Online(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = mock.patch.object(maintenance.probes, "StatProbe")
        self.probe = self.p.start()
        self.probe.return_value.check.return_value = ("ok", {})

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def test_happy_path(self):
        d = FakeDocker("exited")
        r = FakeRun()
        m, st = make(self.tmp.name, d, r, mounted=False)
        m._set("upgrade", "t")
        r_calls = r.calls

        def mount_side_effect(cmd, **kw):
            res = FakeRun.__call__(r, cmd, **kw)
            m._mounted_flag = True
            return res
        m.run = mount_side_effect
        res = m.online("terminal")
        self.assertTrue(res["ok"], res)
        self.assertEqual(r_calls, [["mount", "/mnt/nas_photos"]])
        self.assertEqual(d.calls, ["start"])
        self.assertIsNone(m.public())
        self.assertIn("Back online", st.events()[0]["message"])

    def test_mount_failure_keeps_nextcloud_stopped(self):
        d = FakeDocker("exited")
        m, st = make(self.tmp.name, d, FakeRun({"mount": (32, "mount error(113): No route to host")}), mounted=False)
        m._set("upgrade", "t")
        res = m.online("t")
        self.assertFalse(res["ok"])
        self.assertIn("No route to host", res["error"])
        self.assertIn("left stopped", res["error"])
        self.assertEqual(d.calls, [])
        self.assertIsNotNone(m.public())

    def test_share_not_answering_after_mount(self):
        self.probe.return_value.check.return_value = ("stale", None)
        d = FakeDocker("exited")
        m, _ = make(self.tmp.name, d, mounted=True)
        m._set("upgrade", "t")
        self.assertFalse(m.online("t")["ok"])
        self.assertEqual(d.calls, [])

    def test_nextcloud_never_answers_ends_maintenance_and_says_so(self):
        m, st = make(self.tmp.name, FakeDocker("exited"), mounted=True, answering=False)
        m._set("upgrade", "t")
        with mock.patch.object(maintenance.time, "monotonic", side_effect=[0, 0, 1000]):
            res = m.online("t", wait_secs=5)
        self.assertFalse(res["ok"])
        self.assertIn("didn't answer", res["error"])
        self.assertIsNone(m.public())     # normal alarms take over


class DetachAndBoot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_detach_is_lazy_and_leaves_nextcloud(self):
        d, r = FakeDocker(), FakeRun()
        m, st = make(self.tmp.name, d, r)
        self.assertTrue(m.detach("t")["ok"])
        self.assertEqual(r.calls, [["umount", "-l", "/mnt/nas_photos"]])
        self.assertEqual(d.calls, [])
        self.assertEqual(m.public()["mode"], "emergency")

    def test_state_survives_restart_but_not_reboot(self):
        m, st = make(self.tmp.name, boot="A")
        m.prepare("t")
        again = maintenance.Maintenance(m.cfg, st, boot_id_fn=lambda: "A")
        again.check_boot()
        self.assertEqual(again.public()["mode"], "upgrade")        # agent restart: still on
        rebooted = maintenance.Maintenance(m.cfg, st, boot_id_fn=lambda: "B")
        rebooted.check_boot()
        self.assertIsNone(rebooted.public())                       # new boot: over
        self.assertIn("ended by reboot", st.events()[0]["message"])


def status(maint=None, **over):
    st = {
        "ts": 10_000, "maintenance": maint,
        "pi": {"temp": 45.0, "mem": {"percent": 40}, "disk": {"percent": 10}, "throttled": {"value": 0}, "uptime": 999},
        "network": {"kind": "wifi", "wifi": {"connected": True, "signal_dbm": -60}, "tailscale": {"state": "connected"}},
        "nas": {"state": "not mounted", "reachable": True, "smb_open": True, "ping_ms": 3.0, "host": "h"},
        "nextcloud": {"container": {"state": "exited"}, "http": {"answering": False}},
        "boot": {"last_boot_clean": True},
    }
    st.update(over)
    return st


class HealthAndLed(unittest.TestCase):
    th = config.DEFAULTS["thresholds"]

    def test_without_maintenance_it_alarms(self):
        levels = {p["area"]: p["level"] for p in health.evaluate(status(), self.th)}
        self.assertEqual(levels, {"nas": "bad", "nextcloud": "bad"})

    def test_maintenance_hides_the_expected_alarms_only(self):
        m = {"mode": "upgrade", "since": 10_000 - 600}
        probs = health.evaluate(status(m), self.th)
        self.assertEqual([p["area"] for p in probs], ["maintenance"])
        self.assertIn("before an upgrade", probs[0]["text"])
        st = status(m, nas={"state": "not mounted", "reachable": False, "host": "h"})
        self.assertIn("LinkStation at h isn't answering", [p["text"] for p in health.evaluate(st, self.th)])

    def test_nag(self):
        probs = health.evaluate(status({"mode": "emergency", "since": 10_000 - 4 * 3600}), self.th)
        self.assertIn("on for 4 h", probs[0]["text"])

    def test_led_shows_cyan_even_when_only_showing_bad(self):
        st = status({"mode": "upgrade", "since": time.time()})
        st["ts"] = time.time()
        st["problems"] = health.evaluate(st, self.th, now=st["ts"])
        cfg = dict(config.DEFAULTS["led"])
        p = led.pattern(st, cfg)
        self.assertEqual(p[:2], [("cyan", 0.8), ("red", 0.8)])


class AgentSide(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = config.load(os.path.join(self.tmp.name, "none.toml"))
        self.a = agent.Agent(cfg, store.Store(os.path.join(self.tmp.name, "h.db")))

    def tearDown(self):
        self.tmp.cleanup()

    def test_samples_record_no_data_during_maintenance(self):
        st = status({"mode": "upgrade", "since": 1})
        st["pi"].update(cpu=1, load=[0.1], disk={"percent": 1}, mem={"percent": 1})
        st["network"].update(rx_bps=0, tx_bps=0)
        row = self.a.sample_row(st)
        self.assertIsNone(row["nas_mounted"])
        self.assertIsNone(row["nc_up"])
        st["maintenance"] = None
        row = self.a.sample_row(st)
        self.assertEqual((row["nas_mounted"], row["nc_up"]), (0.0, 0.0))

    def test_events_during_maintenance_are_not_alarms(self):
        st = {"ts": 1, "maintenance": None,
              "network": {"wifi": {"connected": True, "ssid": "x"}, "tailscale": {"state": "connected"}},
              "nas": {"state": "mounted", "reachable": True},
              "nextcloud": {"container": {"state": "running"}, "http": {"answering": True}},
              "pi": {"throttled": {"value": 0}}}
        self.a.note_changes(st)
        st["maintenance"] = {"mode": "upgrade", "since": 1}
        st["nas"]["state"] = "not mounted"
        st["nextcloud"] = {"container": {"state": "exited"}, "http": {"answering": False}}
        self.a.note_changes(st)
        evs = self.a.store.events()
        self.assertTrue(evs)
        self.assertTrue(all(e["level"] == "info" and e["message"].endswith("(maintenance)") for e in evs), evs)

    def test_turned_off_in_settings(self):
        self.a.cfg["actions"]["maintenance"] = False
        self.assertIn("turned off", self.a.handle({"op": "action", "action": "prepare"})["error"])


class Streaming(unittest.TestCase):
    def test_progress_lines_then_answer(self):
        class FakeAgent:
            def do_action(self, req, report):
                report("Stopping Nextcloud", 1, 2)
                report("Unmounting the NAS share", 2, 2)
                return {"ok": True, "message": "done"}

            def handle(self, req):
                return {"ok": True, "plain": True}

        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "RUN_DIR", d):
            srv = agent._Server(os.path.join(d, agent.SOCKET_NAME), agent._Handler)
            srv.agent = FakeAgent()
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                seen = []
                r = agent.ask({"op": "action", "action": "prepare"}, timeout=5,
                              on_progress=lambda *a: seen.append(a))
                self.assertEqual(r, {"ok": True, "message": "done"})
                self.assertEqual(seen, [("Stopping Nextcloud", 1, 2), ("Unmounting the NAS share", 2, 2)])
                self.assertEqual(agent.ask({"op": "status"}, timeout=5), {"ok": True, "plain": True})
            finally:
                srv.shutdown()
                srv.server_close()


class TTY(io.StringIO):
    encoding = "utf-8"

    def isatty(self):
        return True


class ProgressDisplay(unittest.TestCase):
    def test_plain_output_when_not_a_terminal(self):
        out = io.StringIO()
        with progress.Progress("Doing things", total=2, stream=out) as p:
            p.step("first")
            p.step("second")
        text = out.getvalue()
        self.assertIn("[1/2] first ...", text)
        self.assertIn("[2/2] second ...", text)
        self.assertIn("Done in", text)
        self.assertNotIn("\r", text)

    def test_terminal_output_redraws_and_ticks_steps(self):
        out = TTY()
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}, clear=False):
            with progress.Progress("Doing things", total=2, stream=out) as p:
                p.step("first")
                time.sleep(0.25)
                p.step("second")
        text = out.getvalue()
        self.assertIn("\r\033[K", text)
        self.assertIn("🦬", text)
        self.assertIn("✔ first", text)
        self.assertIn("✔ second", text)
        self.assertTrue(text.endswith("\033[?25hDone in 0.3s\n") or "Done in" in text)

    def test_failure_is_marked_and_no_done(self):
        out = io.StringIO()
        with progress.Progress("x", total=2, stream=out) as p:
            p.step("first")
            p.fail("nope")
        self.assertIn("first  - nope", out.getvalue().replace("✘ ", ""))
        self.assertNotIn("Done in", out.getvalue())

    def test_bison_never_runs_past_the_end(self):
        p = progress.Progress("", total=3, stream=io.StringIO())
        p.i, p.label, p.t_step = 3, "x", time.monotonic() - 10_000
        self.assertLessEqual(p._fraction(), 1.0)


class InstallerDryRun(unittest.TestCase):
    def test_dry_run_shows_steps_and_changes_nothing(self):
        r = subprocess.run([sys.executable, "-I", os.path.join(HERE, "install.py"), "--dry-run", "--yes"],
                           capture_output=True, text=True, timeout=60, env={**os.environ, "PATH": os.environ["PATH"]})
        out = r.stdout + r.stderr
        if "Stampede only runs on Linux" in out or "needs systemd" in out:
            self.skipTest("no systemctl here")
        self.assertEqual(r.returncode, 0, out)
        for s in ("Creating the stampede user", "Copying the program", "Installing the services",
                  "Starting Stampede", "would: systemctl daemon-reload"):
            self.assertIn(s, out)


if __name__ == "__main__":
    unittest.main()
