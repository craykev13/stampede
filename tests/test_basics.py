import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

from stampede import agent, config, health, probes, store, web

STAT = "cpu  100 0 100 700 100 0 0 0 0 0\ncpu0 1 2 3 4\n"
STAT2 = "cpu  150 0 150 750 100 0 0 0 0 0\n"
MEMINFO = "MemTotal: 1887436 kB\nMemFree: 100000 kB\nMemAvailable: 1215000 kB\nSwapTotal: 524284 kB\nSwapFree: 524284 kB\n"
ROUTE = ("Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\n"
         "wlan0\t00000000\t0108A8C0\t0003\t0\t0\t600\t00000000\n"
         "wlan0\t0008A8C0\t00000000\t0001\t0\t0\t600\t00FFFFFF\n")
NETDEV = ("Inter-|   Receive |  Transmit\n face |bytes    packets errs drop fifo frame compressed multicast|bytes\n"
          "    lo: 100 1 0 0 0 0 0 0 100 1 0 0 0 0 0 0\n"
          " wlan0: 734003 900 0 0 0 0 0 0 2831155 800 0 0 0 0 0 0\n")
WIRELESS = ("Inter-| sta-|   Quality        |   Discarded packets\n face | tus | link level noise |  nwid\n"
            " wlan0: 0000   38.  -72.  -256        0      0      0      0     12        0\n")
IW = """Connected to 94:83:c4:11:22:33 (on wlan0)
\tSSID: GL-SFT1200
\tfreq: 5180
\tsignal: -71 dBm
\trx bitrate: 117.0 MBit/s VHT-MCS 6 80MHz
\ttx bitrate: 86.7 MBit/s VHT-MCS 4 80MHz
"""
MOUNTS = ("/dev/sda2 / ext4 rw,noatime 0 0\n"
          "//192.168.8.140/share /mnt/nas_photos cifs rw,relatime,vers=3.0,cache=strict,uid=33 0 0\n")
FSTAB = ("PARTUUID=abc / ext4 defaults 0 1\n"
         "//192.168.8.140/share  /mnt/nas_photos  cifs  credentials=/etc/nas-credentials,uid=33,vers=3.0  0  0\n")


class Parsers(unittest.TestCase):
    def test_cpu(self):
        a, b = probes.parse_cpu_times(STAT), probes.parse_cpu_times(STAT2)
        self.assertEqual(a, (200, 1000))
        self.assertEqual(probes.cpu_percent(a, b), 66.7)  # 100 busy of 150
        self.assertIsNone(probes.cpu_percent(None, b))
        self.assertIsNone(probes.cpu_percent(a, a))

    def test_meminfo(self):
        m = probes.parse_meminfo(MEMINFO)
        self.assertEqual(m["total"], 1887436 * 1024)
        self.assertAlmostEqual(m["percent"], 35.6, places=1)
        self.assertEqual(m["swap_used"], 0)

    def test_route(self):
        self.assertEqual(probes.parse_default_iface(ROUTE), ("wlan0", "192.168.8.1"))
        self.assertEqual(probes.parse_default_iface(ROUTE.splitlines()[0]), (None, None))

    def test_netdev(self):
        self.assertEqual(probes.parse_net_dev(NETDEV)["wlan0"], (734003, 2831155))

    def test_wireless(self):
        self.assertEqual(probes.parse_wireless(WIRELESS, "wlan0"), {"quality": 38.0, "signal_dbm": -72.0})
        self.assertIsNone(probes.parse_wireless(WIRELESS, "eth0"))

    def test_iw(self):
        d = probes.parse_iw_link(IW)
        self.assertTrue(d["connected"])
        self.assertEqual(d["ssid"], "GL-SFT1200")
        self.assertEqual(d["signal_dbm"], -71)
        self.assertEqual(d["tx_mbit"], 86.7)
        self.assertEqual(d["bssid"], "94:83:c4:11:22:33")
        self.assertFalse(probes.parse_iw_link("Not connected.")["connected"])

    def test_throttled(self):
        v = probes.parse_throttled("throttled=0x50005")
        self.assertEqual(v, 0x50005)
        flags = probes.describe_throttled(v)
        self.assertIn("under-voltage now", flags)
        self.assertIn("under-voltage since boot", flags)
        self.assertIn("throttled now", flags)
        self.assertIsNone(probes.parse_throttled("garbage"))

    def test_mount(self):
        m = probes.parse_mount(MOUNTS, "/mnt/nas_photos")
        self.assertEqual(m["fstype"], "cifs")
        self.assertEqual(m["smb_version"], "3.0")
        self.assertEqual(probes.parse_mount(MOUNTS, "/mnt/nas_photos/")["source"], "//192.168.8.140/share")
        self.assertIsNone(probes.parse_mount(MOUNTS, "/mnt/other"))
        self.assertEqual(probes.parse_mount(MOUNTS, "/")["fstype"], "ext4")

    def test_update_check(self):
        out = ("Nextcloud 31.0.2 is available. Get more information on how to update at https://x.\n"
               "Update for photos to version 4.0.1 is available.\n")
        d = probes.parse_update_check(out)
        self.assertEqual(d["server"], "31.0.2")
        self.assertEqual(d["apps"], [{"app": "photos", "version": "4.0.1"}])
        self.assertEqual(probes.parse_update_check("Everything up to date"), {"server": None, "apps": []})

    def test_fstab_hint(self):
        self.assertIn("nofail,_netdev", agent.fstab_hint("/mnt/nas_photos", FSTAB))
        self.assertIsNone(agent.fstab_hint("/mnt/nas_photos", FSTAB.replace("vers=3.0", "vers=3.0,nofail,_netdev")))
        self.assertIsNone(agent.fstab_hint("/mnt/x", FSTAB))


class StaleMount(unittest.TestCase):
    def test_hanging_statvfs_is_stale_and_doesnt_pile_up(self):
        release = threading.Event()
        calls = []

        def slow(path):
            calls.append(path)
            release.wait(5)
            return {"total": 1}

        p = probes.StatProbe("/x", timeout=0.2)
        with mock.patch.object(probes, "disk_usage", slow):
            self.assertEqual(p.check()[0], "stale")
            self.assertEqual(p.check()[0], "stale")   # still stuck: no second thread
            self.assertEqual(len(calls), 1)
            release.set()
            time.sleep(0.1)
            self.assertEqual(p.check(), ("ok", {"total": 1}))

    def test_real_path(self):
        state, usage = probes.StatProbe("/", timeout=2).check()
        self.assertEqual(state, "ok")
        self.assertGreater(usage["total"], 0)


def good_status(**over):
    st = {
        "pi": {"temp": 45.0, "mem": {"percent": 40}, "disk": {"percent": 10}, "throttled": {"value": 0}, "uptime": 999},
        "network": {"kind": "wifi", "wifi": {"connected": True, "signal_dbm": -60}, "tailscale": {"state": "connected"}},
        "nas": {"state": "mounted", "reachable": True, "smb_open": True, "ping_ms": 3.0, "host": "h"},
        "nextcloud": {"container": {"state": "running"}, "http": {"answering": True}},
        "boot": {"last_boot_clean": True},
    }
    for path, val in over.items():
        d = st
        keys = path.split(".")
        for k in keys[:-1]:
            d = d[k]
        d[keys[-1]] = val
    return st


class Health(unittest.TestCase):
    th = config.DEFAULTS["thresholds"]

    def test_all_good(self):
        self.assertEqual(health.evaluate(good_status(), self.th), [])
        self.assertEqual(health.overall([]), "ok")

    def test_problems(self):
        cases = {
            "nas.state=stale": ("bad", "stuck"),
            "nas.state=not mounted": ("bad", "not mounted"),
            "nas.reachable=False": ("bad", "isn't answering"),
            "nextcloud.http={}": ("bad", "web page"),
            "pi.temp=82.0": ("bad", "hot"),
            "pi.temp=72.0": ("warn", "warm"),
            "network.wifi={'connected': False}": ("bad", "disconnected"),
            "network.wifi.signal_dbm=-74": ("warn", "weak"),
            "network.wifi.signal_dbm=-85": ("bad", "very weak"),
            "pi.throttled={'value': 0x50000}": ("warn", "Power dipped"),
            "pi.throttled={'value': 0x50001}": ("bad", "too low right now"),
            "boot.last_boot_clean=False": ("warn", "power cut"),
            "network.tailscale={'state': 'stopped'}": ("warn", "Tailscale"),
        }
        for spec, (lvl, text) in cases.items():
            path, raw = spec.split("=", 1)
            val = eval(raw) if raw[0] in "{-0123456789FT" else raw  # test data only
            probs = health.evaluate(good_status(**{path: val}), self.th)
            self.assertTrue(probs, spec)
            self.assertEqual(probs[0]["level"], lvl, spec)
            self.assertIn(text, probs[0]["text"], spec)

    def test_power_cut_warning_expires_after_a_day(self):
        st = good_status(**{"boot.last_boot_clean": False, "pi.uptime": 90000})
        self.assertEqual(health.evaluate(st, self.th), [])

    def test_worst_first(self):
        st = good_status(**{"pi.temp": 72.0, "nas.state": "stale"})
        self.assertEqual([p["level"] for p in health.evaluate(st, self.th)], ["bad", "warn"])


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = store.Store(os.path.join(self.tmp.name, "h.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_history_buckets_and_outages(self):
        now = 1_000_000
        for i in range(120):  # one hour at 30 s
            ts = now - 3600 + i * 30
            self.s.add_sample(ts, {"cpu": float(i % 10), "nas_up": 0.0 if i == 50 else 1.0, "nc_up": 1.0})
        h = self.s.history("1h", points=60, now=now)
        self.assertEqual(h["bucket"], 60)
        self.assertLessEqual(len(h["series"]["t"]), 61)
        self.assertIn(0.0, h["series"]["nas_up"])     # the short outage survives averaging
        self.assertEqual(set(h["series"]["nc_up"]), {1.0})
        self.assertIsNone(h["series"]["temp"][0])
        with self.assertRaises(ValueError):
            self.s.history("2y")

    def test_events_and_prune(self):
        self.s.add_event("wifi", "bad", "dropped", ts=100)
        self.s.add_event("wifi", "ok", "back", ts=200)
        self.assertEqual([e["message"] for e in self.s.events()], ["back", "dropped"])
        self.assertEqual(self.s.count_events("wifi", 150), 1)
        self.s.add_sample(100, {"cpu": 1})
        self.s.prune(1, now=200 + 86400)
        self.assertEqual(self.s.history("30d", now=200 + 86400)["series"]["t"], [])

    def test_kv(self):
        self.assertIsNone(self.s.get("x"))
        self.s.put("x", "1")
        self.assertEqual(self.s.get("x"), "1")


class Config(unittest.TestCase):
    def _load(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
            f.write(text)
        try:
            return config.load(f.name)
        finally:
            os.unlink(f.name)

    def test_defaults_and_override(self):
        cfg = self._load('[nas]\nhost = "10.0.0.5"\n[thresholds]\ntemp_warn = 65\n')
        self.assertEqual(cfg["nas"]["host"], "10.0.0.5")
        self.assertEqual(cfg["nas"]["mount"], "/mnt/nas_photos")
        self.assertEqual(cfg["thresholds"]["temp_warn"], 65.0)

    def test_rejects_typos_and_wrong_types(self):
        for bad in ('[nas]\nhots = "x"\n', '[web]\nport = "80"\n', '[web]\nport = 0\n', '[actions]\nreboot = 1\n', "[["):
            with self.assertRaises(config.ConfigError, msg=bad):
                self._load(bad)

    def test_example_round_trips(self):
        self.assertEqual(self._load(config.render_example()), config.DEFAULTS)


class Passwords(unittest.TestCase):
    def test_hash(self):
        hsh = web.hash_password("hunter22", iterations=1000)
        self.assertTrue(web.check_password("hunter22", hsh))
        self.assertFalse(web.check_password("hunter23", hsh))
        self.assertFalse(web.check_password("x", "garbage"))
        self.assertNotEqual(hsh, web.hash_password("hunter22", iterations=1000))  # salted


class FakeAgentAndWeb(unittest.TestCase):
    """Runs the real web server against a fake agent socket."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.patches = [mock.patch.object(config, "RUN_DIR", cls.tmp.name),
                       mock.patch.object(config, "PASSWORD_FILE", os.path.join(cls.tmp.name, "pw"))]
        for p in cls.patches:
            p.start()
        with open(config.PASSWORD_FILE, "w") as f:
            f.write(web.hash_password("correct horse", iterations=1000))
        cls.seen = []
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(os.path.join(cls.tmp.name, agent.SOCKET_NAME))
        srv.listen()

        def fake_agent():
            while True:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                with conn:
                    req = json.loads(conn.makefile().readline())
                    cls.seen.append(req)
                    resp = {"ok": True, "status": {"ts": 1}} if req["op"] == "status" else {"ok": True, "echo": req}
                    conn.sendall(json.dumps(resp).encode() + b"\n")

        threading.Thread(target=fake_agent, daemon=True).start()
        cls.agent_sock = srv
        cls.web = web.Server(("127.0.0.1", 0), web.Handler)
        cls.web.sessions = web.Sessions(1)
        threading.Thread(target=cls.web.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.web.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.web.shutdown()
        cls.agent_sock.close()
        for p in cls.patches:
            p.stop()
        cls.tmp.cleanup()

    def req(self, path, body=None, cookie=None, headers=None):
        h = dict(headers or {})
        if cookie:
            h["Cookie"] = cookie
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h.setdefault("X-Stampede", "1")
            h["Content-Type"] = "application/json"
        r = urllib.request.Request(self.base + path, data=data, headers=h)
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status, json.loads(resp.read() or b"{}") if "json" in resp.headers["Content-Type"] else resp.read(), resp.headers
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}"), e.headers

    def login(self):
        code, body, hdrs = self.req("/api/login", {"password": "correct horse"})
        self.assertEqual(code, 200)
        return hdrs["Set-Cookie"].split(";")[0]

    def test_static_and_headers(self):
        code, body, hdrs = self.req("/")
        self.assertEqual(code, 200)
        self.assertIn(b"Stampede", body)
        self.assertIn("default-src 'none'", hdrs["Content-Security-Policy"])
        self.assertEqual(self.req("/../etc/passwd")[0], 404)
        self.assertEqual(self.req("/app.js")[0], 200)

    def test_needs_login(self):
        self.assertEqual(self.req("/api/status")[0], 401)
        self.assertEqual(self.req("/api/action", {"action": "reboot"})[0], 401)
        self.assertEqual(self.req("/api/session")[1]["authed"], False)

    def test_login_flow_and_passthrough(self):
        ck = self.login()
        self.assertTrue(self.req("/api/session", cookie=ck)[1]["authed"])
        code, body, _ = self.req("/api/status", cookie=ck)
        self.assertEqual((code, body["status"]["ts"]), (200, 1))
        code, body, _ = self.req("/api/action", {"action": "restart", "target": "nextcloud", "extra": "x"}, cookie=ck)
        self.assertEqual(code, 200)
        sent = body["echo"]
        self.assertEqual(sent["op"], "action")
        self.assertNotIn("extra", sent)  # only known fields are passed on
        self.req("/api/logout", {}, cookie=ck)
        self.assertEqual(self.req("/api/status", cookie=ck)[0], 401)

    def test_post_needs_header_and_same_origin(self):
        ck = self.login()
        self.assertEqual(self.req("/api/action", {"action": "x"}, cookie=ck, headers={"X-Stampede": "0"})[0], 403)
        self.assertEqual(self.req("/api/action", {"action": "x"}, cookie=ck, headers={"Origin": "http://evil.example"})[0], 403)

    def test_wrong_password_rate_limit(self):
        with mock.patch.object(web.Sessions, "too_many", return_value=True):
            self.assertEqual(self.req("/api/login", {"password": "x"})[0], 429)
        self.assertEqual(self.req("/api/login", {"password": "nope"})[0], 401)


class AgentRequests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = config.load(os.path.join(self.tmp.name, "none.toml"))
        self.a = agent.Agent(cfg, store.Store(os.path.join(self.tmp.name, "h.db")))

    def tearDown(self):
        self.tmp.cleanup()

    def test_reboot_needs_hostname(self):
        r = self.a.handle({"op": "action", "action": "reboot", "confirm": "nope"})
        self.assertFalse(r["ok"])
        self.a.cfg["actions"]["reboot"] = False
        r = self.a.handle({"op": "action", "action": "reboot", "confirm": self.a.hostname})
        self.assertIn("turned off", r["error"])

    def test_docker_action_only_for_existing_containers(self):
        with mock.patch.object(agent.docker_api, "list_containers", return_value=[{"name": "nextcloud"}]), \
             mock.patch.object(agent.docker_api, "action") as act:
            self.assertFalse(self.a.handle({"op": "action", "action": "stop", "target": "evil; rm -rf /"})["ok"])
            act.assert_not_called()
            self.assertTrue(self.a.handle({"op": "action", "action": "restart", "target": "nextcloud"})["ok"])
            act.assert_called_once_with("nextcloud", "restart")
        self.assertEqual(self.a.store.events()[0]["message"], "Restarted nextcloud (admin page)")

    def test_unknown(self):
        self.assertFalse(self.a.handle({"op": "rm"})["ok"])
        self.assertFalse(self.a.handle({"op": "action", "action": "shell"})["ok"])

    def test_change_events(self):
        st = {"ts": 10, "network": {"wifi": {"connected": True, "ssid": "Slate"}, "tailscale": {"state": "connected"}},
              "nas": {"state": "mounted", "reachable": True}, "nextcloud": {"container": {"state": "running"}, "http": {"answering": True}},
              "pi": {"throttled": {"value": 0}}}
        self.a.note_changes(st)
        self.assertEqual(self.a.store.events(), [])  # starting state isn't logged
        st["network"]["wifi"] = {"connected": False}
        st["nas"]["state"] = "stale"
        st["pi"]["throttled"]["value"] = 0x10000
        self.a.note_changes(st)
        msgs = {e["message"] for e in self.a.store.events()}
        self.assertIn("WiFi disconnected", msgs)
        self.assertIn("NAS share got stuck (not answering)", msgs)
        self.assertIn("Since boot: under-voltage since boot", msgs)
        self.a.note_changes(st)  # nothing new
        self.assertEqual(len(self.a.store.events()), 3)

    def test_boot_detection(self):
        with mock.patch.object(config, "STATE_DIR", self.tmp.name), \
             mock.patch.object(probes, "read_boot_id", return_value="A"):
            self.a.note_boot()
            self.assertIsNone(json.loads(self.a.store.get("last_boot_clean")))
            self.a.mark_clean_stop()
        with mock.patch.object(config, "STATE_DIR", self.tmp.name), \
             mock.patch.object(probes, "read_boot_id", return_value="B"):
            self.a.note_boot()
            self.assertTrue(json.loads(self.a.store.get("last_boot_clean")))
        with mock.patch.object(config, "STATE_DIR", self.tmp.name), \
             mock.patch.object(probes, "read_boot_id", return_value="C"):
            self.a.note_boot()  # no marker: power cut
            self.assertFalse(json.loads(self.a.store.get("last_boot_clean")))
        self.assertEqual(self.a.store.count_events("unclean", 0), 1)


if __name__ == "__main__":
    unittest.main()


class DockerMemory(unittest.TestCase):
    def test_falls_back_to_processes_when_cgroup_memory_is_off(self):
        from stampede import docker_api
        replies = {
            "stats": {"memory_stats": {}},
            "top": {"Titles": ["UID", "PID", "CMD"], "Processes": [["33", "101", "apache2"], ["33", "102", "apache2"]]},
        }
        with mock.patch.object(docker_api, "_call", side_effect=lambda m, p, timeout=0: replies["top" if "/top" in p else "stats"]), \
             mock.patch.object(docker_api, "_pss_kb", side_effect=lambda pid: {"101": 1000, "102": 500}[pid]):
            self.assertEqual(docker_api.memory_usage("nextcloud"), 1500 * 1024)

    def test_uses_docker_numbers_when_present(self):
        from stampede import docker_api
        stats = {"memory_stats": {"usage": 5000, "stats": {"inactive_file": 1000}}}
        with mock.patch.object(docker_api, "_call", return_value=stats):
            self.assertEqual(docker_api.memory_usage("nextcloud"), 4000)

    def test_pss_reads_own_process(self):
        from stampede import docker_api
        self.assertGreater(docker_api._pss_kb(str(os.getpid())), 0)


class StuckNeedsSeveralMisses(unittest.TestCase):
    def test_one_slow_answer_is_not_stuck(self):
        with tempfile.TemporaryDirectory() as d:
            a = agent.Agent(config.load(os.path.join(d, "x.toml")), store.Store(os.path.join(d, "h.db")))
            u = {"used": 1}
            self.assertEqual(a._judge_mount("ok", u), ("mounted", u))
            self.assertEqual(a._judge_mount("stale", None), ("mounted", u))   # blip
            self.assertEqual(a._judge_mount("stale", None), ("mounted", u))
            self.assertEqual(a._judge_mount("stale", None), ("stale", None))  # 3 in a row
            self.assertEqual(a._judge_mount("ok", u), ("mounted", u))
            self.assertEqual(a._judge_mount("stale", None), ("mounted", u))   # counter reset
