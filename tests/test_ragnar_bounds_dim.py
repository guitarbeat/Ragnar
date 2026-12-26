"""Unit tests: log/DB bounds (item 8) and TFT dim/error/last-good (item 12).

No Pi hardware, no network. Run: python3 -m pytest tests/test_ragnar_bounds_dim.py
(or unittest discover). DB test uses a temp SQLite file only.
"""

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PIL import Image  # noqa: E402

import ragnar_fb_extras as fx  # noqa: E402
import watchtower  # noqa: E402


class TestFactsCacheLastGood(unittest.TestCase):
    def test_failed_refresh_keeps_last_good(self):
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] == 1:
                return {"ssid": "home"}
            raise RuntimeError("boom")

        cache = fx.FactsCache(fetchers={"header": flaky}, ttl={"header": 0.01})
        self.assertEqual(cache.get("header"), {"ssid": "home"})
        time.sleep(0.05)
        cache.get("header")          # triggers failing refresh
        time.sleep(0.3)
        self.assertEqual(cache.get("header"), {"ssid": "home"})
        self.assertGreaterEqual(cache._errors.get("header", 0), 1)

    def test_empty_refresh_keeps_last_good(self):
        values = iter([{"a": 1}, {}])
        cache = fx.FactsCache(fetchers={"x": lambda: next(values)},
                              ttl={"x": 0.01})
        self.assertEqual(cache.get("x"), {"a": 1})
        time.sleep(0.05)
        cache.get("x")
        time.sleep(0.3)
        self.assertEqual(cache.get("x"), {"a": 1})


class TestDimController(unittest.TestCase):
    def _ctl(self, hour=12):
        self.now = [1000.0]
        self.wall = [datetime(2026, 12, 26, hour, 0)]
        return fx.DimController(idle_s=300, factor=0.22,
                                clock=lambda: self.now[0],
                                wall_clock=lambda: self.wall[0])

    def test_idle_dim_and_wake_consumes_first_tap(self):
        d = self._ctl()
        self.assertFalse(d.is_dimmed())
        self.assertFalse(d.note_activity())       # bright tap: page may change
        self.now[0] += 301
        self.assertTrue(d.is_dimmed())
        self.assertEqual(d.brightness_factor(), 0.22)
        self.assertTrue(d.note_activity())        # wake tap consumed
        self.assertFalse(d.is_dimmed())
        self.assertFalse(d.note_activity())       # next tap cycles again

    def test_night_window_and_grace(self):
        d = self._ctl(hour=23)
        self.now[0] += 61                          # past startup grace
        self.assertTrue(d.is_dimmed())
        self.assertTrue(d.note_activity())         # wake
        self.assertFalse(d.is_dimmed())
        self.now[0] += 61                          # grace expires at night
        self.assertTrue(d.is_dimmed())
        self.wall[0] = datetime(2026, 12, 27, 7, 0)
        self.assertFalse(d.is_dimmed())            # 07:00, idle < 300

    def test_night_hour_wrap(self):
        self.assertTrue(fx.is_night_hour(23))
        self.assertTrue(fx.is_night_hour(0))
        self.assertTrue(fx.is_night_hour(6))
        self.assertFalse(fx.is_night_hour(7))
        self.assertFalse(fx.is_night_hour(22))

    def test_apply_dim_scales_pixels(self):
        img = Image.new("RGB", (2, 2), (200, 100, 50))
        self.assertEqual(fx.apply_dim(img, 0.25).getpixel((0, 0)), (50, 25, 12))
        self.assertIs(fx.apply_dim(img, 1.0), img)

    def test_error_frame_not_black(self):
        img = fx.render_error_frame(fx.PORTRAIT, message="ValueError: crash")
        self.assertEqual(img.size, fx.PORTRAIT)
        self.assertIsNotNone(img.convert("L").getbbox())  # has visible ink


class TestWatchtowerRotation(unittest.TestCase):
    def test_rotate_jsonl_caps_and_keeps_backups(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "x.jsonl")
            with open(p, "w") as f:
                f.write("x" * 5000 + "\n")
            self.assertTrue(watchtower.rotate_jsonl(p, max_bytes=1024, backups=2))
            self.assertEqual(os.path.getsize(p), 0)
            self.assertGreater(os.path.getsize(p + ".1"), 1024)
            self.assertFalse(watchtower.rotate_jsonl(p, max_bytes=1024, backups=2))
            self.assertFalse(watchtower.rotate_jsonl(p, max_bytes=0, backups=2))

    def test_poll_rotates_after_reading(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "ndpwatch.jsonl")
            with open(p, "w") as f:
                for i in range(50):
                    f.write(json.dumps({"ts": i, "severity": "low",
                                        "codes": ["P"], "summary": "y" * 40}) + "\n")
            wt = watchtower.Watchtower(sources={}, dirs=[d], tail_only=False,
                                       max_log_bytes=1024, log_backups=1)
            self.assertEqual(len(wt.poll()), 50)   # read before truncating
            self.assertLessEqual(os.path.getsize(p), 1024)


class TestDbRetention(unittest.TestCase):
    def test_retention_bounds_insert_only_tables(self):
        from db_manager import DatabaseManager
        with tempfile.TemporaryDirectory() as d:
            db = DatabaseManager(db_path=os.path.join(d, "t.db"),
                                 currentdir=d, data_root=d)
            old = datetime.now() - timedelta(days=200)
            with db.get_connection() as conn:
                cur = conn.cursor()
                cur.execute("INSERT INTO hosts (mac) VALUES ('aa:bb')")
                for _ in range(5):
                    cur.execute(
                        "INSERT INTO scan_history (mac, timestamp) VALUES ('aa:bb', ?)",
                        (old,))
                cur.execute(
                    "INSERT INTO scan_history (mac, timestamp) VALUES ('aa:bb', ?)",
                    (datetime.now(),))
                cur.execute(
                    "INSERT INTO scan_jobs (scan_id, scan_type, target, status, created_at) "
                    "VALUES ('old1', 'x', 't', 'completed', ?)", (old,))
                cur.execute(
                    "INSERT INTO scan_jobs (scan_id, scan_type, target, status, created_at) "
                    "VALUES ('live1', 'x', 't', 'running', ?)", (old,))
                cur.execute(
                    "INSERT INTO scan_findings (finding_id, scan_id, scanner, host, "
                    "severity, title) VALUES ('f1', 'old1', 's', 'h', 'low', 't')")
                conn.commit()
                cur.execute("PRAGMA foreign_keys=OFF")  # simulate a legacy orphan
                cur.execute(
                    "INSERT INTO scan_findings (finding_id, scan_id, scanner, host, "
                    "severity, title) VALUES ('f2', 'ghost', 's', 'h', 'low', 't')")
                conn.commit()
            deleted = db.run_retention_cleanup()
            self.assertGreaterEqual(deleted["scan_history"], 5)
            with db.get_connection() as conn:
                cur = conn.cursor()
                self.assertEqual(
                    cur.execute("SELECT COUNT(*) FROM scan_history").fetchone()[0], 1)
                jobs = [r[0] for r in cur.execute("SELECT scan_id FROM scan_jobs")]
                self.assertEqual(jobs, ["live1"])          # running job kept
                self.assertEqual(
                    cur.execute("SELECT COUNT(*) FROM scan_findings").fetchone()[0], 0)
            # Throttle: second immediate call is a no-op.
            self.assertTrue(db.maybe_run_retention_cleanup())
            self.assertFalse(db.maybe_run_retention_cleanup())


if __name__ == "__main__":
    unittest.main()
