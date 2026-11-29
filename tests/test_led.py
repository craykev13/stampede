import struct
import time
import unittest

from stampede import config, led


def cfg(**over):
    c = dict(config.DEFAULTS["led"])
    c.update(over)
    return c


def st(*problems, age=0):
    return {"ts": time.time() - age, "problems": [{"level": l, "area": a, "text": ""} for l, a in problems]}


class Pattern(unittest.TestCase):
    def test_all_good_is_solid_red(self):
        self.assertEqual(led.pattern(st(), cfg()), [("red", 2.0)])

    def test_stale_or_missing_blinks(self):
        self.assertEqual(led.pattern(None, cfg()), [("red", 1.0), ("off", 1.0)])
        self.assertEqual(led.pattern(st(age=120), cfg()), [("red", 1.0), ("off", 1.0)])

    def test_bad_flashes_area_color(self):
        p = led.pattern(st(("bad", "nas")), cfg())
        self.assertEqual([c for c, _ in p[:6]], ["green", "red"] * 3)
        self.assertEqual(p[0][1], 0.25)

    def test_warn_hidden_by_default_shown_when_asked(self):
        self.assertEqual(led.pattern(st(("warn", "network")), cfg()), [("red", 2.0)])
        p = led.pattern(st(("warn", "network")), cfg(show="warn"))
        self.assertEqual(p[:2], [("blue", 0.8), ("red", 0.8)])

    def test_several_problems_play_in_order_once_each(self):
        p = led.pattern(st(("bad", "power"), ("bad", "nextcloud"), ("bad", "power")), cfg())
        colors = [c for c, _ in p if c != "red"]
        self.assertEqual(colors, ["magenta"] * 3 + ["white"] * 3)
        self.assertEqual(p[-1], ("red", 1.4))


class FakePins:
    def __init__(self):
        self.state = {}

    def write(self, pin, high):
        self.state[pin] = high


class Driver(unittest.TestCase):
    def test_colors_to_pins(self):
        pins = FakePins()
        d = led.StatusLed(lambda: None, cfg(), pins=pins)
        d.set("yellow")
        self.assertEqual(pins.state, {17: True, 27: True, 22: False})

    def test_common_anode_inverts(self):
        pins = FakePins()
        d = led.StatusLed(lambda: None, cfg(common_anode=True), pins=pins)
        d.set("blue")
        self.assertEqual(pins.state, {17: True, 27: True, 22: False})
        d.set("off")
        self.assertEqual(set(pins.state.values()), {True})

    def test_runs_and_switches_off_when_stopped(self):
        pins = FakePins()
        status = st(("bad", "nas"))
        d = led.StatusLed(lambda: status, cfg(), pins=pins)
        d.start()
        time.sleep(0.4)
        self.assertIn(d.current, ("green", "red"))
        d.stop()
        self.assertEqual(d.current, "off")

    def test_test_mode(self):
        pins = FakePins()
        seen = []
        d = led.StatusLed(lambda: st(), cfg(), pins=pins)
        orig = d.set
        d.set = lambda c: (seen.append(c), orig(c))
        old = led.TEST_STEP
        led.TEST_STEP = 0.02
        try:
            d.start()
            time.sleep(0.05)
            d.request_test()
            time.sleep(0.5)
        finally:
            led.TEST_STEP = old
            d.stop()
        i = seen.index("green")
        self.assertEqual(seen[i - 1:i + 7], led.TEST_ORDER)


class Registers(unittest.TestCase):
    def test_gpiomem_register_math(self):
        g = led.GpioMem.__new__(led.GpioMem)
        g.m = bytearray(4096)
        struct.pack_into("<I", g.m, 4, 0b111 << 21)   # GPIO 17 was something else
        for pin in (17, 27, 22):
            reg, shift = (pin // 10) * 4, (pin % 10) * 3
            v = struct.unpack_from("<I", g.m, reg)[0]
            struct.pack_into("<I", g.m, reg, (v & ~(0b111 << shift)) | (1 << shift))
        self.assertEqual((struct.unpack_from("<I", g.m, 4)[0] >> 21) & 0b111, 1)
        self.assertEqual((struct.unpack_from("<I", g.m, 8)[0] >> 21) & 0b111, 1)
        g.write(17, True)
        self.assertEqual(struct.unpack_from("<I", g.m, 0x1C)[0], 1 << 17)
        g.write(22, False)
        self.assertEqual(struct.unpack_from("<I", g.m, 0x28)[0], 1 << 22)


class LedConfig(unittest.TestCase):
    def test_validation(self):
        import os, tempfile
        for bad in ('[led]\nnas = "purple"\n', '[led]\nshow = "all"\n', '[led]\nred_pin = 27\n', '[led]\nblue_pin = 40\n'):
            with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
                f.write(bad)
            try:
                with self.assertRaises(config.ConfigError, msg=bad):
                    config.load(f.name)
            finally:
                os.unlink(f.name)


if __name__ == "__main__":
    unittest.main()
