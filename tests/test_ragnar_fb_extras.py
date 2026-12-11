"""Unit tests for ragnar_fb_extras (no Pi, no Ragnar; Pillow only).

    python3 -m unittest discover -s sbc/rpi-ragnar/tests -v
"""

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
for cand in (os.path.join(HERE, "..", "configs", "ragnar"), os.path.join(HERE, "..")):
    if os.path.exists(os.path.join(cand, "ragnar_fb_extras.py")):
        sys.path.insert(0, os.path.abspath(cand))
        break

from PIL import Image, ImageDraw  # noqa: E402

import ragnar_fb_extras as fx  # noqa: E402


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Orientation(unittest.TestCase):
    def test_default_is_landscape(self):
        self.assertEqual(fx.orientation_from_config({}), 0)
        self.assertEqual(fx.canvas_size(0), (480, 320))

    def test_values(self):
        self.assertEqual(fx.normalize_rotation(True), 180)
        self.assertEqual(fx.normalize_rotation("270"), 270)
        self.assertEqual(fx.normalize_rotation(45), 0)
        self.assertEqual(fx.normalize_rotation(None), 0)
        self.assertEqual(fx.canvas_size(90), (320, 480))
        self.assertEqual(fx.canvas_size(270), (320, 480))
        self.assertEqual(fx.canvas_size(180), (480, 320))

    def _marked(self, size):
        img = Image.new("RGB", size, (0, 0, 0))
        img.putpixel((0, 0), (255, 0, 0))  # top-left of the canvas
        return img

    def _red_corner(self, img):
        w, h = img.size
        for x, y in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
            if img.getpixel((x, y)) == (255, 0, 0):
                return (x, y)

    def test_fb_transposes(self):
        fb = (480, 320)
        for rot, corner in ((0, (0, 0)), (180, (479, 319)), (90, (0, 319)), (270, (479, 0))):
            img = self._marked(fx.canvas_size(rot))
            out = fx.apply_transposes(img, fx.fb_transposes(img.size, fb, rot))
            self.assertEqual(out.size, fb, rot)
            self.assertEqual(self._red_corner(out), corner, rot)

    def test_odd_size_scales(self):
        self.assertIsNone(fx.fb_transposes((122, 250), (480, 320), 0))


class Pages(unittest.TestCase):
    def test_cycle_and_timeout(self):
        clk = FakeClock()
        pc = fx.PageCycler(timeout_s=60, clock=clk)
        self.assertEqual(pc.current(), "dashboard")
        self.assertEqual(pc.next(), "network")
        clk.t += 0.1
        self.assertEqual(pc.next(), "network")  # debounced
        clk.t += 1
        self.assertEqual(pc.next(), "system")
        clk.t += 1
        self.assertEqual(pc.next(), "dashboard")
        clk.t += 1
        pc.next()
        clk.t += 59
        self.assertEqual(pc.current(), "network")
        clk.t += 2
        self.assertEqual(pc.current(), "dashboard")

    def test_no_timeout(self):
        clk = FakeClock()
        pc = fx.PageCycler(timeout_s=0, clock=clk)
        pc.next()
        clk.t += 10_000
        self.assertEqual(pc.current(), "network")

    def test_seq_bumps(self):
        clk = FakeClock()
        pc = fx.PageCycler(clock=clk)
        s0 = pc.seq
        pc.next()
        self.assertEqual(pc.seq, s0 + 1)


class Rendering(unittest.TestCase):
    def setUp(self):
        self.disp = fx.StubDisplay(fx.StubShared())

    def test_every_page_both_orientations(self):
        facts = {"network": fx.SAMPLE_NETWORK, "system": fx.SAMPLE_SYSTEM, "header": fx.SAMPLE_HEADER}

        class F:
            def get(self, n):
                return facts[n]

        for rot in (0, 90):
            W, H = fx.canvas_size(rot)
            for page in fx.PAGES:
                img = Image.new("RGB", (W, H))
                fx.render_page(self.disp, page, img, ImageDraw.Draw(img), W, H, facts_cache=F())
                self.assertEqual(img.size, (W, H))
                self.assertGreater(len(set(img.getdata())), 3, (page, rot))

    def test_empty_facts_do_not_crash(self):
        for page in (fx.PAGE_NETWORK, fx.PAGE_SYSTEM):
            img = Image.new("RGB", (480, 320))
            fx.render_page(self.disp, page, img, ImageDraw.Draw(img), 480, 320, facts_cache=None)

    def test_stopped_frame(self):
        img = fx.render_stopped_frame((480, 320))
        self.assertEqual(img.size, (480, 320))

    def test_status_chip(self):
        self.assertEqual(fx.describe_status_chip("IDLE"), ("Idle", "good"))
        self.assertEqual(fx.describe_status_chip("SSHBruteforce")[1], "bad")
        self.assertEqual(fx.short_stat(12345), "12k")


class HeaderFooter(unittest.TestCase):
    def test_wifi_level(self):
        self.assertEqual(fx.wifi_level(-49), 4)
        self.assertEqual(fx.wifi_level(-70), 2)
        self.assertEqual(fx.wifi_level(-90), 0)
        self.assertIsNone(fx.wifi_level(None))

    def test_sysfs_battery_real_or_none(self):
        root = tempfile.mkdtemp()
        self.assertIsNone(fx.sysfs_battery(root))
        bat = os.path.join(root, "BAT0")
        os.makedirs(bat)
        for name, val in (("type", "Battery"), ("capacity", "64"), ("status", "Charging")):
            with open(os.path.join(bat, name), "w") as fh:
                fh.write(val + "\n")
        self.assertEqual(fx.sysfs_battery(root), (64.0, True))
        mains = os.path.join(root, "AC")
        os.makedirs(mains)
        with open(os.path.join(mains, "type"), "w") as fh:
            fh.write("Mains\n")
        self.assertEqual(fx.sysfs_battery(root), (64.0, True))

    def test_pisugar_absent_is_none(self):
        self.assertIsNone(fx.pisugar_battery(port=1, timeout=0.2))  # nothing listens on port 1

    def test_pisugar_protocol(self):
        import socket
        import threading
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def serve():
            c, _ = srv.accept()
            while True:
                cmd = c.recv(64).decode().strip()
                if not cmd:
                    break
                c.sendall(b"battery: 82.5\n" if cmd == "get battery" else b"battery_power_plugged: true\n")
            c.close()

        threading.Thread(target=serve, daemon=True).start()
        self.assertEqual(fx.pisugar_battery(port=port), (82.5, True))
        srv.close()

    def test_header_hides_battery_when_unavailable(self):
        disp = fx.StubDisplay(fx.StubShared())
        calls = []
        real = fx.draw_battery
        fx.draw_battery = lambda *a, **k: calls.append(a[3]) or real(*a, **k)
        try:
            for hdr in (dict(fx.SAMPLE_HEADER, battery_pct=None), {}, fx.SAMPLE_HEADER):
                img = Image.new("RGB", (480, 320))
                fx.draw_header(disp, img, ImageDraw.Draw(img), 480, hdr=hdr)
        finally:
            fx.draw_battery = real
        self.assertEqual(calls, [82.0])  # only the real reading draws a battery

    def test_ten_real_stat_fields(self):
        self.assertEqual(len(fx.TILES), 10)
        self.assertEqual([t[0] for t in fx.TILES][5:],
                         ["networkkbnbr", "datanbr", "attacksnbr", "coinnbr", "levelnbr"])

    def test_bubble_two_lines_max(self):
        disp = fx.StubDisplay(fx.StubShared())
        f, lines = fx.fit_wrapped(disp, "word " * 80, 250, 56, 2)
        self.assertLessEqual(len(lines), 2)
        self.assertTrue(lines[-1].endswith("…"))
        f, lines = fx.fit_wrapped(disp, "Bored... Let's hack something!", 250, 56, 2)
        self.assertLessEqual(len(lines), 2)
        self.assertNotIn("…", " ".join(lines))

    def test_footer_text(self):
        disp = fx.StubDisplay(fx.StubShared())
        img = Image.new("RGB", (480, 320))
        top = fx.draw_footer(disp, ImageDraw.Draw(img), 480, 320, fx.PAGE_NETWORK, fx.SAMPLE_NETWORK, fx.SAMPLE_HEADER)
        self.assertEqual(top, 320 - fx.FOOTER_H)


class AvatarAnchor(unittest.TestCase):
    """The art's flat bottom cut must sit on a rule, not float mid-panel."""

    def _shared(self):
        sd = fx.StubShared()
        art = Image.new("RGBA", (100, 120), (0, 0, 0, 0))
        ImageDraw.Draw(art).rectangle((10, 5, 89, 99), fill=(255, 0, 0, 255))  # transparent margin below
        sd.imagegen = art
        sd._sprite = art
        return sd

    def _red_rows(self, img, x0, x1):
        return [y for y in range(img.height)
                if any(img.getpixel((x, y)) == (255, 0, 0) for x in range(x0, x1))]

    def test_landscape_stands_on_footer_rule(self):
        disp = fx.StubDisplay(self._shared())
        img = Image.new("RGB", (480, 320))
        fx.render_dashboard(disp, img, ImageDraw.Draw(img), 480, 320, None)
        rows = self._red_rows(img, 0, 180)
        self.assertEqual(max(rows), 320 - fx.FOOTER_H - 1)

    def test_landscape_column_has_no_dead_band(self):
        disp = fx.StubDisplay(self._shared())
        img = Image.new("RGB", (480, 320))
        fx.render_dashboard(disp, img, ImageDraw.Draw(img), 480, 320, None)
        run = best = 0
        for y in range(fx.HEADER_H + 1, 320 - fx.FOOTER_H):
            empty = all(img.getpixel((x, y)) == (0, 0, 0) for x in range(8, 186))
            run = run + 1 if empty else 0
            best = max(best, run)
        self.assertLess(best, 16)

    def test_portrait_stands_on_band_rule(self):
        disp = fx.StubDisplay(self._shared())
        img = Image.new("RGB", (320, 480))
        fx.render_dashboard(disp, img, ImageDraw.Draw(img), 320, 480, None)
        rows = self._red_rows(img, 0, 140)
        rule = max(rows) + 1
        self.assertNotEqual(img.getpixel((160, rule)), (0, 0, 0))  # the rule itself


class Inputs(unittest.TestCase):
    def test_find_touch_device(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as fh:
            fh.write('I: Bus=0000\nN: Name="vc4-hdmi"\nH: Handlers=kbd event1\n\n'
                     'I: Bus=001c\nN: Name="ADS7846 Touchscreen"\nH: Handlers=mouse0 event0 \n\n')
        try:
            self.assertEqual(fx.find_touch_device(fh.name), "/dev/input/event0")
        finally:
            os.remove(fh.name)

    def test_reserved_pins_refused(self):
        for pin in (5, 6, 22):
            self.assertFalse(fx.GpioKeyListener(pin, lambda: None).start())
        self.assertFalse(fx.GpioKeyListener(-1, lambda: None).start())
        self.assertNotIn(fx.DEFAULT_PAGE_GPIO, fx.GpioKeyListener.RESERVED)

    def test_trigger_file(self):
        path = os.path.join(tempfile.mkdtemp(), "next")
        self.assertFalse(fx.consume_trigger_file(path))
        open(path, "w").close()
        self.assertTrue(fx.consume_trigger_file(path))
        self.assertFalse(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
