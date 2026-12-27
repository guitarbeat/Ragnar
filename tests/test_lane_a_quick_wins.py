"""Lane A quick wins (Aaron approved 2026-12-26, items 1-5 and 7).

screen.png mirror, single blit, page-scoped paint key, log profile,
FactsCache cadence, csv housekeeping, ambient redaction + owner timeout,
TFT accessibility buckets. No hardware, no network, no lamp/BLE calls:
lamp_status is stubbed wherever a render would reach it.
"""
import ast
import io
import logging
import os
import sys
import time
import uuid

import pytest
from PIL import Image, ImageDraw

import ragnar_fb_extras as fx
import logger as logger_mod

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _display_namespace():
    """Exec display.py's pure helpers without importing display itself.

    Importing display pulls in init_shared/shared_data (config, fonts,
    hardware probes); the mirror and housekeeping parsers are pure, so
    lift exactly those definitions out by AST.
    """
    src = open(os.path.join(ROOT, "display.py"), encoding="utf-8").read()
    tree = ast.parse(src)
    wanted = {
        "ScreenPngMirror", "_safe_int", "_file_signature", "_read_csv_dicts",
        "_count_csv_data_rows", "_count_files", "_read_text",
        "_proc_wireless_dbm", "_default_route_iface", "_arp_neighbours",
    }
    nodes = [n for n in tree.body
             if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name in wanted]
    assert {n.name for n in nodes} == wanted
    ns = {"os": os, "time": time, "io": io, "hashlib": __import__("hashlib"),
          "threading": __import__("threading"), "csv": __import__("csv")}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "display.py", "exec"), ns)
    return ns


NS = _display_namespace()


# ---------------------------------------------------------------- screen.png
def test_mirror_unchanged_skip_throttle_and_pending(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(AssertionError("fsync")))
    web = tmp_path / "web" / "screen.png"
    ram = tmp_path / "shm" / "ragnar-screen.png"
    mirror = NS["ScreenPngMirror"](web_path=str(web), ram_path=str(ram),
                                   min_interval_s=5.0, clock=lambda: 0.0)
    a = Image.new("RGB", (32, 24), (10, 20, 30))
    b = Image.new("RGB", (32, 24), (200, 20, 30))
    assert mirror.offer(a, now=100.0) is True
    assert web.exists() and ram.exists()
    assert web.read_bytes() == ram.read_bytes()
    # Unchanged: skipped entirely, no encode.
    assert mirror.offer(a.copy(), now=101.0) is False
    assert mirror.stats["unchanged_skipped"] == 1
    assert mirror.stats["encodes"] == 1
    # Changed inside the interval: throttled, kept pending, not dropped.
    assert mirror.offer(b, now=102.0) is False
    assert mirror.stats["throttled"] == 1
    assert mirror.flush_pending(now=104.0) is False
    assert mirror.offer(b, now=105.0) is True  # interval elapsed
    assert mirror.stats["writes"] == 2
    # Force (stopped frame) writes immediately.
    c = Image.new("RGB", (32, 24), (0, 0, 0))
    assert mirror.offer(c, force=True, now=106.0) is True
    assert mirror.stats["writes"] == 3


def test_single_blit_and_no_pandas_or_fsync_in_display():
    src = open(os.path.join(ROOT, "display.py"), encoding="utf-8").read()
    lines = [l.strip() for l in src.splitlines()]
    for first, second in zip(lines, lines[1:]):
        assert not (first == second and "display_partial" in first), first
    assert not any(l.strip().startswith(("import pandas", "from pandas"))
                   for l in src.splitlines())
    assert "os.fsync(" not in src
    scan = open(os.path.join(ROOT, "actions", "scanning.py"), encoding="utf-8").read()
    assert not any(l.strip().startswith(("import pandas", "from pandas"))
                   for l in scan.splitlines())


# ---------------------------------------------------------------- page/ambient
class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_page_timeouts_network_system_30_lamp_120():
    clk = _Clock()
    pc = fx.PageCycler(clock=clk)
    assert pc.next() == "network"
    clk.t += 29
    assert pc.current() == "network"
    clk.t += 2
    assert pc.current() == "dashboard"
    clk.t += 1
    assert pc.next() == "network"
    clk.t += 1
    assert pc.next() == "system"
    clk.t += 31
    assert pc.current() == "dashboard"
    # Lamp keeps the long dwell.
    for _ in range(3):
        clk.t += 1
        page = pc.next()
    assert page == "lamp"
    clk.t += 119
    assert pc.current() == "lamp"
    clk.t += 2
    assert pc.current() == "dashboard"


def test_page_timeout_config_override_and_stay():
    clk = _Clock()
    pc = fx.PageCycler(clock=clk)
    pc.set_timeout_s(45)
    assert pc.timeout_for("network") == 45
    assert pc.timeout_for("lamp") == 120
    pc.set_timeout_s(0)
    assert pc.next() == "network"
    clk.t += 10000
    assert pc.current() == "network"


def test_ambient_after_30s_and_owner_tap_consumed():
    clk = _Clock()
    amb = fx.AmbientController(clock=clk)
    assert not amb.is_ambient()
    assert amb.note_activity() is False  # owner tap: page may change
    clk.t += 29
    assert not amb.is_ambient()
    clk.t += 2
    assert amb.is_ambient()
    assert amb.note_activity() is True  # wake tap consumed, no page change
    assert not amb.is_ambient()
    assert amb.note_activity() is False


# ---------------------------------------------------------------- paint key
def _facts(**over):
    facts = {"network": dict(fx.SAMPLE_NETWORK), "system": dict(fx.SAMPLE_SYSTEM),
             "header": dict(fx.SAMPLE_HEADER)}
    facts.update(over)

    class F:
        def get(self, name):
            return facts[name]
    return F()


@pytest.fixture(autouse=True)
def _stub_lamp(monkeypatch):
    monkeypatch.setattr(fx, "lamp_status", lambda: {
        "ok": True, "known": True, "bridge": True, "matter": True,
        "bt_held": False, "bt_rssi": -62,
        "rssi": {"dbm": -62, "quality": "Good", "bars": 3},
        "state": {"power": True, "color": "Warm white", "rgb": (255, 165, 70)},
        "health": "Alexa can reach the lamp", "history": [], "last": "on ok"})


def test_paint_key_dashboard_ignores_system_network_lamp():
    disp = fx.StubDisplay(fx.StubShared())
    k1 = fx.paint_key(disp, fx.PAGE_DASHBOARD, *fx.PORTRAIT, _facts())
    changed = _facts(
        system=dict(fx.SAMPLE_SYSTEM, cpu_temp_c=99.0, load=(9.0, 9.0, 9.0)),
        network=dict(fx.SAMPLE_NETWORK, lan_ip="10.0.0.9", interfaces=[]),
        header=dict(fx.SAMPLE_HEADER, dbm=-90, battery_pct=5.0))
    assert fx.paint_key(disp, fx.PAGE_DASHBOARD, *fx.PORTRAIT, changed) == k1


def test_paint_key_network_ignores_tiles_and_buckets_dbm():
    shared = fx.StubShared()
    disp = fx.StubDisplay(shared)
    k1 = fx.paint_key(disp, fx.PAGE_NETWORK, *fx.PORTRAIT, _facts())
    shared.crednbr = 9999
    shared.vulnnbr = 9999
    assert fx.paint_key(disp, fx.PAGE_NETWORK, *fx.PORTRAIT, _facts()) == k1
    # dBm -52 and -51 share the -50 bucket; -53 crosses to -55.
    near = _facts(header=dict(fx.SAMPLE_HEADER, dbm=-51))
    far = _facts(header=dict(fx.SAMPLE_HEADER, dbm=-53))
    assert fx.paint_key(disp, fx.PAGE_NETWORK, *fx.PORTRAIT, near) == k1
    assert fx.paint_key(disp, fx.PAGE_NETWORK, *fx.PORTRAIT, far) != k1


def test_paint_key_ambient_ignores_redacted_counters():
    shared = fx.StubShared(crednbr=10, vulnnbr=20, attacksnbr=3,
                           ragnarorch_status="SSHBruteforce")
    disp = fx.StubDisplay(shared)
    owner1 = fx.paint_key(disp, fx.PAGE_DASHBOARD, *fx.PORTRAIT, _facts())
    amb1 = fx.paint_key(disp, fx.PAGE_DASHBOARD, *fx.PORTRAIT, _facts(), ambient=True)
    assert owner1 != amb1
    shared.crednbr, shared.vulnnbr, shared.attacksnbr = 11, 21, 4
    assert fx.paint_key(disp, fx.PAGE_DASHBOARD, *fx.PORTRAIT, _facts()) != owner1
    assert fx.paint_key(disp, fx.PAGE_DASHBOARD, *fx.PORTRAIT, _facts(),
                        ambient=True) == amb1


def test_buckets():
    assert fx.bucket_temp_c(52.1) == 52
    assert fx.bucket_temp_c(53.2) == 54
    assert fx.bucket_dbm(-52) == -50
    assert fx.bucket_dbm(-53) == -55
    assert fx.bucket_load((0.42, 0.61, 0.55)) == (0.4, 0.6, 0.6)
    assert fx.bucket_temp_c(None) is None and fx.bucket_dbm(None) is None


# ---------------------------------------------------------------- facts/battery
def test_facts_cache_cadence_and_page_entry_refresh():
    assert fx.FactsCache().ttl == {"system": 15.0, "network": 60.0, "header": 30.0}
    calls = []
    cache = fx.FactsCache(fetchers={
        "network": lambda: calls.append("network") or {"n": 1},
        "system": lambda: calls.append("system") or {"s": 1},
        "header": lambda: calls.append("header") or {"h": 1},
    })
    cache.refresh_for_page(fx.PAGE_DASHBOARD)
    for _ in range(50):
        if calls:
            break
        time.sleep(0.02)
    time.sleep(0.1)
    assert calls == ["header"]  # Dashboard entry fetches header only
    calls.clear()
    cache.refresh_for_page(fx.PAGE_NETWORK)
    time.sleep(0.2)
    assert sorted(calls) == ["header", "network"]


def test_pisugar_absent_probe_hourly(monkeypatch):
    probes = []
    monkeypatch.setattr(fx, "pisugar_battery", lambda: probes.append(1) or None)
    monkeypatch.setattr(fx, "sysfs_battery", lambda: None)
    fx.reset_battery_cache()
    try:
        assert fx.battery_status(now=1000.0) is None
        assert fx.battery_status(now=2000.0) is None
        assert len(probes) == 1  # absent: no re-probe inside the hour
        assert fx.battery_status(now=1000.0 + 3601) is None
        assert len(probes) == 2
    finally:
        fx.reset_battery_cache()


# ---------------------------------------------------------------- logger
class _Out(io.StringIO):
    def isatty(self):
        return False


def test_logger_appliance_profile(monkeypatch):
    monkeypatch.delenv("RAGNAR_LOG_LEVEL", raising=False)
    monkeypatch.delenv("RAGNAR_LOG_FILE", raising=False)
    monkeypatch.setattr(sys, "stdout", _Out())
    name = "lane-a-" + uuid.uuid4().hex
    lg = logger_mod.Logger(name=name, level=logging.DEBUG, enable_file_logging=True)
    assert lg.logger.level == logging.INFO  # INFO floor on the appliance
    assert len(lg.logger.handlers) == 1  # one sink: journal, not journal+file
    assert isinstance(lg.logger.handlers[0].formatter, logging.Formatter)
    # Handler guard: constructing again must not stack handlers.
    lg2 = logger_mod.Logger(name=name, level=logging.DEBUG, enable_file_logging=True)
    assert len(lg2.logger.handlers) == 1


def test_logger_env_debug_override(monkeypatch):
    monkeypatch.setenv("RAGNAR_LOG_LEVEL", "DEBUG")
    monkeypatch.setattr(sys, "stdout", _Out())
    lg = logger_mod.Logger(name="lane-a-" + uuid.uuid4().hex,
                           level=logging.DEBUG, enable_file_logging=False)
    assert lg.logger.level == logging.DEBUG


# ---------------------------------------------------------------- housekeeping
def test_csv_housekeeping_helpers(tmp_path):
    p = tmp_path / "cracked.csv"
    p.write_text("user,pass\na,b\nc,d\n\n")
    assert NS["_count_csv_data_rows"](str(p)) == 2
    assert NS["_count_csv_data_rows"](str(tmp_path / "missing.csv")) == 0
    rows = NS["_read_csv_dicts"](str(p))
    assert rows[0] == {"user": "a", "pass": "b"}
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "x.txt").write_text("x")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "y.pyc").write_text("y")
    assert NS["_count_files"](str(tmp_path), skip_pycache=True) == 2
    assert NS["_safe_int"]("42.0") == 42 and NS["_safe_int"]("junk") == 0


def test_proc_parsers():
    wireless = ("Inter-| sta-|   Quality        |   Discarded packets\n"
                " face | tus | link level noise |  nwid  crypt   frag\n"
                " wlan0: 0000   60.  -50.  -256        0      0      0\n")
    assert NS["_proc_wireless_dbm"]("wlan0", wireless) == -50
    assert NS["_proc_wireless_dbm"]("eth0", wireless) is None
    route = ("Iface\tDestination\tGateway\n"
             "wlan0\t00000000\t0101A8C0\neth0\t0001A8C0\t00000000\n")
    assert NS["_default_route_iface"](route) == "wlan0"
    arp = ("IP address HW type Flags HW address Mask Device\n"
           "192.168.1.1 0x1 0x2 aa:bb * wlan0\n"
           "192.168.1.2 0x1 0x0 00:00 * wlan0\n"
           "10.0.0.1 0x1 0x2 cc:dd * usb0\n")
    assert NS["_arp_neighbours"]("wlan0", arp) == 1
    assert NS["_arp_neighbours"]("usb0", arp) == 1


# ---------------------------------------------------------------- rendering
def test_render_all_pages_owner_and_ambient():
    disp = fx.StubDisplay(fx.StubShared(
        crednbr=288, vulnnbr=201, attacksnbr=22,
        ragnarorch_status="SSHBruteforce",
        ragnarsays="Brute-forcing SSH on a host"))
    for size in (fx.PORTRAIT, fx.LANDSCAPE):
        for page in fx.PAGES:
            for ambient in (False, True):
                img = Image.new("RGB", size)
                fx.render_page(disp, page, img, ImageDraw.Draw(img), *size,
                               facts_cache=_facts(), ambient=ambient)
                assert img.convert("L").getbbox() is not None
    # Ambient Dashboard is a different frame from the owner Dashboard.
    owner = Image.new("RGB", fx.PORTRAIT)
    fx.render_page(disp, fx.PAGE_DASHBOARD, owner, ImageDraw.Draw(owner),
                   *fx.PORTRAIT, facts_cache=_facts())
    amb = Image.new("RGB", fx.PORTRAIT)
    fx.render_page(disp, fx.PAGE_DASHBOARD, amb, ImageDraw.Draw(amb),
                   *fx.PORTRAIT, facts_cache=_facts(), ambient=True)
    assert owner.tobytes() != amb.tobytes()
    assert fx.ambient_status_label("SSHBruteforce") == "Working"
    assert fx.ambient_status_label("IDLE") == "Idle"
