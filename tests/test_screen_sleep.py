"""Unit tests: TFT screen sleep (idle/manual blank, tap wake, power steps).

No Pi hardware. Run: python3 -m pytest tests/test_screen_sleep.py
"""

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import ragnar_fb_extras as fx  # noqa: E402


class TestSleepController(unittest.TestCase):
    def _ctl(self, idle_s=120):
        self.now = [1000.0]
        return fx.SleepController(idle_s=idle_s, clock=lambda: self.now[0])

    def test_idle_sleep_once_and_tap_wake_consumed(self):
        s = self._ctl()
        self.assertIsNone(s.poll())
        self.now[0] += 119
        self.assertIsNone(s.poll())
        self.now[0] += 1
        self.assertEqual(s.poll(), "sleep")
        self.assertTrue(s.is_sleeping())
        self.assertIsNone(s.poll())            # transition reported once
        self.assertTrue(s.note_activity())     # wake tap consumed
        self.assertFalse(s.is_sleeping())
        self.assertFalse(s.note_activity())    # next tap may change page

    def test_manual_sleep_now_and_wake_file_semantics(self):
        s = self._ctl()
        self.assertTrue(s.sleep_now("manual"))
        self.assertFalse(s.sleep_now("manual"))  # already asleep
        self.assertEqual(s.status()["reason"], "manual")
        self.assertTrue(s.wake("wake file"))
        self.assertFalse(s.wake("wake file"))

    def test_zero_never_sleeps_on_idle_but_manual_works(self):
        s = self._ctl(idle_s=0)
        self.now[0] += 100000
        self.assertIsNone(s.poll())
        self.assertTrue(s.sleep_now())

    def test_wake_resets_idle_timer(self):
        s = self._ctl()
        self.now[0] += 120
        self.assertEqual(s.poll(), "sleep")
        s.note_activity()
        self.now[0] += 119
        self.assertIsNone(s.poll())

    def test_from_config_keys_and_bad_value(self):
        self.assertEqual(fx.SleepController.from_config({}).idle_s, 120)
        self.assertEqual(
            fx.SleepController.from_config({"screen_sleep_seconds": 45}).idle_s, 45)
        self.assertEqual(
            fx.SleepController.from_config({"fb_screen_sleep_s": 30}).idle_s, 30)
        self.assertEqual(
            fx.SleepController.from_config({"screen_sleep_seconds": "junk"}).idle_s, 120)
        self.assertEqual(
            fx.SleepController.from_config({"screen_sleep_seconds": 0}).idle_s, 0)

    def test_status_shape(self):
        s = self._ctl()
        self.now[0] += 10
        st = s.status()
        self.assertFalse(st["sleeping"])
        self.assertEqual(st["sleep_seconds"], 120)
        self.assertEqual(st["idle_s"], 10)


class TestSetScreenPower(unittest.TestCase):
    def _recorders(self):
        calls = []
        return calls, {
            "_ioctl": lambda path, req, val: calls.append(("ioctl", req, val)),
            "_write": lambda path, val: calls.append(("sysfs", val)),
            "_run": lambda argv: calls.append(("run", tuple(argv))),
        }

    def test_power_off_steps_in_order(self):
        calls, kw = self._recorders()
        report = fx.set_screen_power(False, **kw)
        self.assertEqual(report, {"fbioblank": "ok", "sysfs_blank": "ok",
                                  "backlight_gpio": "ok"})
        self.assertEqual(calls, [
            ("ioctl", fx.FBIOBLANK, fx.FB_BLANK_POWERDOWN),
            ("sysfs", "4"),
            ("run", ("pinctrl", "set", "22", "op", "dl")),
        ])

    def test_power_on_backlight_first(self):
        calls, kw = self._recorders()
        report = fx.set_screen_power(True, **kw)
        self.assertTrue(all(v == "ok" for v in report.values()))
        self.assertEqual(calls, [
            ("run", ("pinctrl", "set", "22", "op", "dh")),
            ("sysfs", "0"),
            ("ioctl", fx.FBIOBLANK, fx.FB_BLANK_UNBLANK),
        ])

    def test_gpio_disabled_and_failures_reported_not_raised(self):
        def boom(*a):
            raise OSError("nope")
        report = fx.set_screen_power(
            False, backlight_gpio=-1, _ioctl=boom, _write=boom, _run=boom)
        self.assertNotIn("backlight_gpio", report)
        self.assertTrue(report["fbioblank"].startswith("error:"))
        self.assertTrue(report["sysfs_blank"].startswith("error:"))

    def test_black_frame_is_pure_black_portrait(self):
        img = fx.black_frame((320, 480))
        self.assertEqual(img.size, (320, 480))
        self.assertEqual(img.getextrema(), ((0, 0), (0, 0), (0, 0)))


if __name__ == "__main__":
    unittest.main()
