"""Tests against a simulated board (no hardware needed): python3 -m unittest -v"""
import unittest

import octofand as o


class FakeTransport:
    """Behaves like the watchdog/fan parts of the firmware as reverse engineered."""
    node = "fake"

    def __init__(self):
        self.log = []
        self.eeprom_wd = bytearray([1, 2, 0x5A, 0x28, 0x00, 0xF4, 0x01, 0x5C, 0x00])
        self.pwm = [255] * 12
        self.defpwm = [255] * 12
        self.oled = {}

    def request(self, req, value=0, index=0, timeout_ms=5000):
        self.log.append((req, value, index))
        if req == o.REQ_GET_VERSION:
            return bytes([30, 12, 20, 12])
        if req == o.REQ_WD_STATUS:
            return bytes(self.eeprom_wd)
        if req == o.REQ_WD_SET:
            minutes, short = index & 0xFF, value
            self.eeprom_wd[0] = 0
            self.eeprom_wd[2] = index >> 8
            if minutes:
                self.eeprom_wd[5:7] = (minutes * 20).to_bytes(2, "little")
                self.eeprom_wd[0] = 1
                if short:
                    self.eeprom_wd[3:5] = (short // 3).to_bytes(2, "little")
                    self.eeprom_wd[0] = 2
            return b""
        if req == o.REQ_SET_PWM:
            self.pwm[index] = value
            return b""
        if req == o.REQ_GET_PWM:
            return bytes([self.pwm[index]])
        if req == o.REQ_SET_DEFAULT_PWM:
            self.defpwm[index] = value
            return b""
        if req == o.REQ_GET_DEFAULT_PWM:
            return bytes([self.defpwm[index]])
        if req == o.REQ_GET_RPM:
            return (self.pwm[index] * 20).to_bytes(2, "little")
        if req == o.REQ_GET_TEMP:
            return (25 + index).to_bytes(2, "little", signed=True)
        if req == o.REQ_OLED:
            self.oled[(index & 0xFF, index >> 8)] = chr(value & 0xFF)
            return b""
        return b""

    def close(self):
        pass


class Protocol(unittest.TestCase):
    def setUp(self):
        self.t = FakeTransport()
        self.b = o.Board(self.t)

    def test_status_matches_field_sample(self):
        # bytes read from a real rig (octofan-watchdog's test vector)
        st = self.b.wd_status()
        self.assertEqual((st["mode"], st["short_s"], st["long_s"], st["resets"]), (1, 120, 1500, 92))

    def test_set_timeouts_same_bytes_as_vendor_cli(self):
        self.b.wd_set(120, 1500)  # fan_controller_cli -w 120 -v 1500
        self.assertEqual(self.t.log[-1], (0x07, 120, 0x6400 + 25))
        self.assertEqual(self.b.wd_status()["mode"], 2)

    def test_disable_same_bytes_as_vendor_cli(self):
        self.b.wd_disable()  # fan_controller_cli -w 0 -v 0
        self.assertEqual(self.t.log[-1], (0x07, 0, 0x6400))
        self.assertEqual(self.b.wd_status()["mode"], 0)

    def test_fan_and_version(self):
        self.b.set_pwm(4, 300)
        self.assertEqual(self.t.log[-1], (0x04, 255, 4))
        self.assertEqual(self.b.fan_channels(), 12)
        self.assertEqual(self.b.version()["fw"], 3.0)

    def test_never_sends_reset_power_bootloader(self):
        with open(o.__file__) as f:
            src = f.read()
        for req in ("0x91", "0x92", "0x93"):
            self.assertNotIn("= " + req, src)

    def test_oled_only_sends_changes(self):
        oled = o.Oled(self.b)
        oled.show(["hello"])
        n = len(self.t.log)
        self.assertEqual(n, 160)
        oled.show(["hellp"])
        self.assertEqual(len(self.t.log), n + 1)
        self.assertEqual(self.t.oled[(4, 0)], "p")


class Curves(unittest.TestCase):
    def test_interpolation(self):
        c = o.parse_curve("40:40, 60:140, 80:255")
        self.assertEqual(o.curve_pwm(c, 20), 40)
        self.assertEqual(o.curve_pwm(c, 50), 90)
        self.assertEqual(o.curve_pwm(c, 99), 255)

    def logic(self, **kw):
        s = [o.Sensor("cpu", "hwmon", o.parse_curve("40:40, 80:240")),
             o.Sensor("gpu", "nvidia", o.parse_curve("40:40, 80:240"), optional=True)]
        return o.FanLogic(s, 40, 255, 255, 3, **kw)

    def test_hottest_sensor_wins_and_hysteresis(self):
        l = self.logic()
        self.assertEqual(l.step({"cpu": 50, "gpu": 60}), 140)
        self.assertEqual(l.step({"cpu": 50, "gpu": 58}), 140)   # within hysteresis: hold
        self.assertEqual(l.step({"cpu": 50, "gpu": 50}), 105)   # falls, lagging by 3 C
        self.assertEqual(l.step({"cpu": 70, "gpu": 50}), 190)   # rises at once

    def test_optional_sensor_missing_is_fine(self):
        l = self.logic()
        for _ in range(10):
            self.assertEqual(l.step({"cpu": 40, "gpu": None}), 40)
        self.assertFalse(l.failsafe)

    def test_required_sensor_missing_goes_full_speed(self):
        l = self.logic()
        l.step({"cpu": 40, "gpu": 40})
        self.assertEqual(l.step({"cpu": None, "gpu": 40}), 40)
        l.step({"cpu": None, "gpu": 40})
        self.assertEqual(l.step({"cpu": None, "gpu": 40}), 255)
        self.assertTrue(l.failsafe)
        self.assertEqual(l.step({"cpu": 45, "gpu": 40}), 65)    # recovers
        self.assertFalse(l.failsafe)

    def test_nothing_readable_at_start_is_full_speed(self):
        self.assertEqual(self.logic().step({"cpu": None, "gpu": None}), 255)


class DaemonOnFakeBoard(unittest.TestCase):
    def test_setup_poll_shutdown(self):
        t = FakeTransport()
        o.open_board = lambda: o.Board(t)
        d = o.Daemon(o.load_config(None))
        for s in d.logic.sensors:
            s.read = lambda board, s=s: 50.0 if s.name == "cpu" else None
        d.setup_board()
        self.assertEqual(t.eeprom_wd[0], 0)            # watchdog off
        self.assertEqual(t.defpwm, [110] * 12)         # quiet boot default stored
        d.poll()
        self.assertEqual(t.pwm, [57] * 12)             # 45:40..60:90 at 50 C
        self.assertEqual("".join(t.oled[(x, 6)] for x in range(9)), "Fans  22%")
        d.shutdown()
        self.assertEqual(t.pwm, [255] * 12)


if __name__ == "__main__":
    unittest.main()
