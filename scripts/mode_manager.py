#!/usr/bin/env python3
"""Home/Field mode manager for Ragnar (read-only status + dry-run planning).

Home appliance first: in Home mode wlan0 stays a managed client of the
home AP so the matter-lamp bridge keeps LAN + BLE reachability and Alexa
keeps working. Field (monitor) mode would take that radio off the home
network, so switching is deliberately NOT implemented here.

Safety contract
---------------
* Every probe is read-only (``systemctl show``, ``iw dev``, ``ip``,
  ``bluetoothctl show``, ``ss``). No sudo, no shell, argv lists only.
* Dry-run is the default. ``--confirm`` is required for the one action
  that exists today: writing a snapshot JSON file.
* Pause/resume (the future monitor switch) are explicit TODO gates.
  They return ``blocked`` unless BOTH ``--confirm`` and
  ``--allow-field-switch`` are given, and even then they return
  ``blocked_todo_not_implemented``. Nothing here can switch modes.
* This module touches no display code (TFT pretty / night-dim /
  ambient behaviour and the single Lamp pill are preserved as-is).

CLI
---
    mode_manager.py status    [--json]
    mode_manager.py preflight [--to field|home] [--json]
                              [--first-start] [--pairing-session]
                              [--expect-ssid SSID]
                              [--expect-bssid MAC ...]
                              [--config PATH] [--manual-flag PATH]
                              [--handshakes-dir PATH]
    mode_manager.py handoff   --dry-run [--json]
    mode_manager.py snapshot  [--confirm] [--out-dir DIR] [--json]
    mode_manager.py restore   --dry-run [--snapshot PATH]
                              [--confirm] [--allow-field-switch] [--json]

``preflight --first-start`` adds the Field first-start checklist
(second wifi adapter, Pwnagotchi display/whitelist/pairing/password
config, manual-mode flag, plugin dependencies, handshakes dir, lamp
baseline) plus the framebuffer handoff dry-run plan. It only reads:
the Pwnagotchi config is summarised without ever printing secret
values, and an unreadable config is reported as unknown/blocked
with the reason, never guessed at. ``handoff --dry-run`` prints the
ordered framebuffer handoff plan; every step is data only, nothing
is executed, and the confirm gates above still apply to any future
real switch.

Exit codes: 0 = report produced (status/preflight/snapshot dry-run,
restore simulation, handoff dry-run; first-start prerequisites met),
1 = restore verification or first-start preflight has failing
checks, 2 = refused (missing gate flags / unreadable snapshot).
"""

from __future__ import annotations

import argparse
import errno
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    tomllib = None

SCHEMA_VERSION = 1
MATTER_UDP_PORT = 5541
HEARTBEAT_FRESH_S = 120
DEFAULT_STATUS_JSON = Path.home() / "matter-lamp-data" / "status.json"
DEFAULT_SNAPSHOT_DIR = Path.home() / "mode-snapshots"
DEFAULT_RESOLV_CONF = Path("/etc/resolv.conf")

# Field first-start expectations (Aaron, 2026-12-26). The TFT is an
# ili9486 480x320 panel; Pwnagotchi must drive it landscape as
# waveshare35lcd rotation 0. The home AP BSSID is the verified
# 5 GHz BSSID from docs/pwnagotchi-prep/whitelist-draft.toml; the
# gateway MAC (...:51) is a draft extra, warned about, not required.
EXPECTED_DISPLAY_TYPE = "waveshare35lcd"
EXPECTED_DISPLAY_ROTATION = 0
EXPECTED_HOME_BSSIDS = ("de:36:0c:fd:53:50",)
DRAFT_GATEWAY_MAC = "de:36:0c:fd:53:51"
DEFAULT_PWN_CONFIG = Path("/etc/pwnagotchi/config.toml")
DEFAULT_MANUAL_FLAG = Path("/etc/pwnagotchi/.ragnar-manual-mode")
DEFAULT_HANDSHAKES_DIR = Path("/etc/pwnagotchi/handshakes")
DEFAULT_FB_DEVICE = Path("/dev/fb0")
DEFAULT_FB_NAME = Path("/sys/class/graphics/fb0/name")
DEFAULT_FB_SIZE = Path("/sys/class/graphics/fb0/virtual_size")
# PwnagotchLink plugin dependencies; scapy only adds capture metadata.
REQUIRED_DEPENDENCIES = ("flask", "flask_wtf", "tomlkit", "cryptography")
OPTIONAL_DEPENDENCIES = ("scapy",)
# Web password values that count as unset/default. Compared in
# memory only; the actual value is never reported, only presence,
# length, and whether it is one of these.
DEFAULT_WEB_PASSWORDS = ("", "changeme", "pwnagotchi", "password")
MIN_WEB_PASSWORD_LEN = 8

# Units whose actual state defines Home mode. matter-lamp.service is a
# oneshot-style wrapper (active/exited is healthy); the container does
# the listening, which the UDP probe verifies independently.
HOME_UNITS = (
    "ragnar.service",
    "matter-lamp.service",
    "bluetooth.service",
    "NetworkManager.service",
    "tailscaled.service",
)

# Read-only argv prefixes this module is allowed to run. Tests assert
# every probe stays inside this list.
READ_ONLY_PREFIXES = (
    ("systemctl", "show"),
    ("iw", "dev"),
    ("ip", "-br", "addr"),
    ("ip", "route"),
    ("bluetoothctl", "show"),
    ("ss", "-lun"),
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value):
    """Parse an ISO-8601 timestamp (Z or offset) -> aware datetime|None."""
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def is_read_only(argv):
    """Exact argv shapes only; a prefix like `iw dev` is not enough,
    since `iw dev wlan0 set ...` would share it."""
    argv = tuple(str(a) for a in argv)
    if argv in (("iw", "dev"), ("ip", "-br", "addr"), ("ip", "route"),
                ("bluetoothctl", "show"), ("ss", "-lun")):
        return True
    if argv[:2] == ("systemctl", "show") and "-p" in argv:
        units = argv[2:argv.index("-p")]
        return bool(units) and all(u in HOME_UNITS for u in units)
    return False


def default_runner(argv, timeout=5):
    """Run one read-only probe. Returns (returncode, stdout, stderr)."""
    argv = tuple(str(a) for a in argv)
    if not is_read_only(argv):
        raise ValueError(f"refusing non-read-only probe: {argv!r}")
    try:
        proc = subprocess.run(
            list(argv), capture_output=True, text=True, timeout=timeout
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)


# ---------------------------------------------------------------- parsers
# Pure text -> dict parsers so unit tests need no hardware.

def parse_systemctl_show(text):
    """Parse `systemctl show -p Id,ActiveState,SubState,UnitFileState`."""
    units, current = {}, {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            if current.get("Id"):
                units[current["Id"]] = current
            current = {}
            continue
        key, _, value = line.partition("=")
        current[key] = value
    if current.get("Id"):
        units[current["Id"]] = current
    return {
        uid: {
            "active_state": u.get("ActiveState", "unknown"),
            "sub_state": u.get("SubState", "unknown"),
            "unit_file_state": u.get("UnitFileState", "unknown"),
            # active/exited is the healthy end state for matter-lamp.
            "active": u.get("ActiveState") == "active",
        }
        for uid, u in units.items()
    }


def parse_iw_dev(text):
    """Parse `iw dev` into a list of interfaces (no MACs retained)."""
    interfaces, current = [], None
    for raw in text.splitlines():
        line = raw.strip()
        m = re.match(r"Interface\s+(\S+)", line)
        if m:
            current = {"name": m.group(1), "type": None, "ssid": None,
                       "channel": None}
            interfaces.append(current)
            continue
        if current is None:
            continue
        if line.startswith("type "):
            current["type"] = line.split(None, 1)[1].strip()
        elif line.startswith("ssid "):
            current["ssid"] = line.split(None, 1)[1].strip()
        elif line.startswith("channel "):
            m = re.match(r"channel\s+(\d+)", line)
            current["channel"] = int(m.group(1)) if m else None
    return interfaces


def parse_ip_br_addr(text):
    """Parse `ip -br addr` -> {iface: {state, ipv4:[...], ipv6:[...]}}."""
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        name, state, addrs = parts[0], parts[1], parts[2:]
        out[name] = {
            "state": state,
            "ipv4": [a.split("/")[0] for a in addrs
                     if re.match(r"\d+\.\d+\.\d+\.\d+/", a)],
            "ipv6": [a.split("/")[0] for a in addrs if ":" in a],
        }
    return out


def parse_ip_route(text):
    """Parse `ip route`; return the default route dict or None."""
    for line in text.splitlines():
        parts = line.split()
        if parts[:1] != ["default"]:
            continue
        route = {"gateway": None, "device": None, "src": None}
        for key, field in (("via", "gateway"), ("dev", "device"),
                           ("src", "src")):
            if key in parts:
                route[field] = parts[parts.index(key) + 1]
        return route
    return None


def parse_resolv_conf(text):
    nameservers, search = [], []
    for line in text.splitlines():
        parts = line.split("#", 1)[0].split()
        if len(parts) >= 2 and parts[0] == "nameserver":
            nameservers.append(parts[1])
        elif len(parts) >= 2 and parts[0] == "search":
            search.extend(parts[1:])
    return {"nameservers": nameservers, "search": search}


def parse_bluetooth_show(text):
    powered = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("Powered:"):
            powered = line.split(":", 1)[1].strip().lower() == "yes"
    return {"powered": powered, "present": bool(text.strip())}


def parse_ss_udp(text, port=MATTER_UDP_PORT):
    """True if something listens on UDP `port` in `ss -lun` output."""
    pattern = re.compile(r":%d\s" % port)
    return any(pattern.search(line) for line in text.splitlines())


def parse_status_json(data, now=None):
    """Summarise matter-lamp status.json: heartbeat age + misses."""
    now = now or _utcnow()
    if not isinstance(data, dict):
        return {"present": False}
    heartbeat = _parse_iso(data.get("heartbeat_at"))
    age = None
    if heartbeat is not None:
        age = max(0.0, (now - heartbeat).total_seconds())
    return {
        "present": True,
        "heartbeat_at": data.get("heartbeat_at"),
        "heartbeat_age_s": round(age, 1) if age is not None else None,
        "heartbeat_fresh": age is not None and age <= HEARTBEAT_FRESH_S,
        "consecutive_misses": data.get("consecutive_misses"),
        "scan_hits": data.get("scan_hits"),
        "scan_misses": data.get("scan_misses"),
        "ble_connected": data.get("ble_connected"),
        "reachable": data.get("reachable"),
        "error_class": data.get("error_class"),
        "last_seen_at": data.get("last_seen_at"),
        "queue_depth": data.get("queue_depth"),
    }


# ------------------------------------------------------------------ probes

def _classify_oserror(exc):
    """Map an OSError to a plain state word + human reason."""
    if isinstance(exc, PermissionError) or exc.errno in (
            errno.EACCES, errno.EPERM):
        return "unreadable", ("permission denied (needs a root/parent "
                              "check; not guessing at the contents)")
    if isinstance(exc, FileNotFoundError) or exc.errno == errno.ENOENT:
        return "missing", "does not exist"
    return "unreadable", f"cannot be read ({exc.strerror or exc})"


def _path_state(path):
    """present/absent/unknown for a path, distinguishing a parent
    directory we cannot traverse (unknown) from a truly absent file.
    Path.exists() alone would flatten both to False."""
    path = Path(path)
    try:
        os.stat(path)
    except FileNotFoundError:
        return {"state": "absent", "path": str(path),
                "reason": "does not exist"}
    except OSError as exc:
        state, reason = _classify_oserror(exc)
        return {"state": "unknown", "path": str(path),
                "reason": reason if state == "unreadable" else reason}
    return {"state": "present", "path": str(path), "reason": None}


def summarize_pwn_config(data):
    """Safe summary of a parsed Pwnagotchi config.toml dict.

    Only the fields first-start preflight needs. The web password is
    reduced to presence/length/is-default and the username to an
    is-default flag, so no secret value can leak into a report.
    """
    if not isinstance(data, dict):
        data = {}
    main = data.get("main") or {}
    ui = data.get("ui") or {}
    display = ui.get("display") or {}
    web = ui.get("web") or {}
    bettercap = data.get("bettercap") or {}
    plugins = main.get("plugins") or {}
    link = plugins.get("pwnagotchlink") or {}
    # Pairing gate: long name wins, legacy allow_pairing is the
    # fallback the plugin code uses; missing means disarmed.
    if "allow_pwnagotchlink_pairing" in link:
        pairing = link.get("allow_pwnagotchlink_pairing")
    else:
        pairing = link.get("allow_pairing", False)
    password = web.get("password")
    password = password if isinstance(password, str) else ""
    whitelist = main.get("whitelist") or []
    handshakes = link.get("handshakes_dir") or bettercap.get("handshakes")
    return {
        "display_type": display.get("type"),
        "display_rotation": display.get("rotation"),
        "display_enabled": display.get("enabled"),
        "whitelist": [str(e) for e in whitelist],
        "plugin_enabled": link.get("enabled"),
        "pairing_armed": pairing is True,
        "local_mode": link.get("local_mode") is True,
        "web_auth_enabled": web.get("auth"),
        "web_username_is_default": web.get("username") in (
            None, "", "changeme"),
        "web_password_present": bool(password),
        "web_password_length": len(password),
        "web_password_is_default": password in DEFAULT_WEB_PASSWORDS,
        "handshakes_dir": handshakes if isinstance(handshakes, str)
        and handshakes else None,
    }


def read_pwn_config(path):
    """Read + summarise config.toml. Unknown stays unknown."""
    path = Path(path)
    if tomllib is None:
        return {"state": "unreadable", "path": str(path),
                "reason": "no TOML parser available (tomllib missing)",
                "summary": None}
    try:
        raw = path.read_bytes()
    except OSError as exc:
        state, reason = _classify_oserror(exc)
        return {"state": state, "path": str(path), "reason": reason,
                "summary": None}
    try:
        data = tomllib.loads(raw.decode("utf-8", errors="strict"))
    except (ValueError, UnicodeDecodeError) as exc:
        return {"state": "parse_error", "path": str(path),
                "reason": f"is not valid TOML ({type(exc).__name__})",
                "summary": None}
    return {"state": "ok", "path": str(path), "reason": None,
            "summary": summarize_pwn_config(data)}


def check_dependencies(names=REQUIRED_DEPENDENCIES
                       + OPTIONAL_DEPENDENCIES, finder=None):
    """Importability by find_spec only; nothing is imported/run."""
    finder = finder or importlib.util.find_spec
    out = {}
    for name in names:
        try:
            out[name] = finder(name) is not None
        except (ImportError, ValueError):
            out[name] = False
    return out


class Probes:
    """Injectable probe bundle; tests pass a fake runner + temp files."""

    def __init__(self, runner=default_runner,
                 status_json=DEFAULT_STATUS_JSON,
                 resolv_conf=DEFAULT_RESOLV_CONF, clock=_utcnow,
                 pwn_config=DEFAULT_PWN_CONFIG,
                 manual_flag=DEFAULT_MANUAL_FLAG,
                 handshakes_dir=None,
                 fb_device=DEFAULT_FB_DEVICE, fb_name=DEFAULT_FB_NAME,
                 fb_size=DEFAULT_FB_SIZE, dependency_finder=None):
        self.runner = runner
        self.status_json = Path(status_json)
        self.resolv_conf = Path(resolv_conf)
        self.clock = clock
        self.pwn_config = Path(pwn_config)
        self.manual_flag = Path(manual_flag)
        # None = resolve from config, else DEFAULT_HANDSHAKES_DIR.
        self.handshakes_dir = (Path(handshakes_dir)
                               if handshakes_dir else None)
        self.fb_device = Path(fb_device)
        self.fb_name = Path(fb_name)
        self.fb_size = Path(fb_size)
        self.dependency_finder = dependency_finder

    def _run(self, argv):
        rc, out, _err = self.runner(tuple(argv))
        return out if rc == 0 else ""

    def units(self):
        argv = ["systemctl", "show", *HOME_UNITS,
                "-p", "Id,ActiveState,SubState,UnitFileState"]
        found = parse_systemctl_show(self._run(argv))
        return {u: found.get(u, {"active_state": "unknown",
                                 "sub_state": "unknown",
                                 "unit_file_state": "unknown",
                                 "active": False})
                for u in HOME_UNITS}

    def wifi(self):
        return parse_iw_dev(self._run(["iw", "dev"]))

    def addresses(self):
        return parse_ip_br_addr(self._run(["ip", "-br", "addr"]))

    def default_route(self):
        return parse_ip_route(self._run(["ip", "route"]))

    def dns(self):
        try:
            return parse_resolv_conf(
                self.resolv_conf.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            return {"nameservers": [], "search": []}

    def bluetooth(self):
        return parse_bluetooth_show(self._run(["bluetoothctl", "show"]))

    def matter_udp(self):
        return parse_ss_udp(self._run(["ss", "-lun"]))

    def lamp_status(self):
        try:
            data = json.loads(self.status_json.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"present": False}
        return parse_status_json(data, now=self.clock())

    # -- first-start facts (all read-only, no subprocess) -----------

    def pwn_config_state(self):
        return read_pwn_config(self.pwn_config)

    def manual_flag_state(self):
        return _path_state(self.manual_flag)

    def handshakes_state(self, config_summary=None):
        path = self.handshakes_dir
        if path is None and config_summary:
            configured = config_summary.get("handshakes_dir")
            if configured:
                path = Path(configured)
        path = path or DEFAULT_HANDSHAKES_DIR
        state = _path_state(path)
        writable = None
        is_dir = None
        if state["state"] == "present":
            is_dir = path.is_dir()
            # Writable by the invoking user. The services run as
            # root, so a False here is a warning, not proof the
            # service cannot write; preflight words it that way.
            writable = bool(is_dir and os.access(path, os.W_OK))
        return {**state, "is_dir": is_dir, "writable": writable}

    def dependencies(self):
        return check_dependencies(finder=self.dependency_finder)

    def fb_info(self):
        def _read(path):
            try:
                return path.read_text(
                    encoding="utf-8", errors="replace").strip()
            except OSError:
                return None
        return {
            "device": str(self.fb_device),
            "device_state": _path_state(self.fb_device)["state"],
            "name": _read(self.fb_name),
            "virtual_size": _read(self.fb_size),
        }

    def first_start_facts(self):
        config = self.pwn_config_state()
        return {
            "config": config,
            "manual_flag": self.manual_flag_state(),
            "handshakes": self.handshakes_state(config.get("summary")),
            "dependencies": self.dependencies(),
            "fb": self.fb_info(),
        }


# ------------------------------------------------------------------ status

def derive_mode(wifi, addresses, route):
    """Mode from actual radio/network state, never from a saved flag.

    field   -- any wlan interface in monitor type
    home    -- managed wlan with SSID, IPv4 and a default route via it
    degraded-- managed wlan present but home networking incomplete
    unknown -- no wlan interface found at all
    """
    wlan = [i for i in wifi if i["name"].startswith("wlan")]
    if any(i["type"] == "monitor" for i in wlan):
        return "field"
    managed = [i for i in wlan if i["type"] == "managed"]
    if not wlan:
        return "unknown"
    if not managed:
        return "degraded"
    primary = managed[0]
    ipv4 = addresses.get(primary["name"], {}).get("ipv4", [])
    if (primary["ssid"] and ipv4 and route
            and route.get("device") == primary["name"]
            and route.get("gateway")):
        return "home"
    return "degraded"


def collect_status(probes=None):
    probes = probes or Probes()
    wifi = probes.wifi()
    addresses = probes.addresses()
    route = probes.default_route()
    managed = next((i for i in wifi if i["type"] == "managed"), None)
    primary_name = managed["name"] if managed else None
    status = {
        "schema_version": SCHEMA_VERSION,
        "collected_at": _iso(probes.clock()),
        "hostname": socket.gethostname(),
        "mode": derive_mode(wifi, addresses, route),
        "units": probes.units(),
        "wifi": wifi,
        "primary_wlan": primary_name,
        "ssid": managed["ssid"] if managed else None,
        "ipv4": (addresses.get(primary_name, {}).get("ipv4", [])
                 if primary_name else []),
        "addresses": addresses,
        "default_route": route,
        "dns": probes.dns(),
        "bluetooth": probes.bluetooth(),
        "matter_udp_5541_listening": probes.matter_udp(),
        "lamp": probes.lamp_status(),
    }
    status["health"] = _health(status)
    return status


def _health(status):
    """Lamp/home health, kept separate from the transport mode."""
    problems = []
    if status["mode"] != "home":
        problems.append(f"mode is {status['mode']}, not home")
    lamp = status["lamp"]
    if not lamp.get("present"):
        problems.append("matter-lamp status.json missing/unreadable")
    else:
        if not lamp.get("heartbeat_fresh"):
            problems.append("matter-lamp heartbeat stale or missing")
        misses = lamp.get("consecutive_misses") or 0
        if misses:
            problems.append(
                f"lamp not seen: {misses} consecutive BLE scan misses"
                + (f" ({lamp['error_class']})" if lamp.get("error_class")
                   else ""))
    if not status["matter_udp_5541_listening"]:
        problems.append("nothing listening on Matter UDP 5541")
    if status["bluetooth"].get("powered") is not True:
        problems.append("bluetooth not powered")
    return {"ok": not problems, "problems": problems}


# ------------------------------------------------------------- verification

def _check(name, passed, detail, expected=None, actual=None):
    return {"name": name, "pass": bool(passed), "detail": detail,
            "expected": expected, "actual": actual}


def verify_home(status, snapshot=None):
    """Restore/Home verification: one pass/fail entry per check."""
    expect = (snapshot or {}).get("restore_expectations", {})
    managed = next((i for i in status["wifi"] if i["type"] == "managed"),
                   None)
    route = status["default_route"] or {}
    dns = status["dns"]["nameservers"]
    lamp = status["lamp"]
    checks = [
        _check("wifi_managed", managed is not None,
               "a wlan interface is in managed (client) type",
               "managed", managed["type"] if managed else None),
        _check("wifi_not_monitor",
               not any(i["type"] == "monitor" for i in status["wifi"]),
               "no wlan interface is in monitor type"),
        _check("ipv4_present", bool(status["ipv4"]),
               "primary wlan has an IPv4 address",
               ">=1 address", status["ipv4"]),
        _check("default_gateway", bool(route.get("gateway")),
               "default route with a gateway exists",
               expect.get("gateway") or "any gateway", route.get("gateway")),
        _check("dns_present", bool(dns),
               "at least one DNS nameserver configured",
               expect.get("dns") or ">=1 nameserver", dns),
        _check("bluetooth_powered",
               status["bluetooth"].get("powered") is True,
               "bluetooth controller is powered (lamp BLE link)",
               True, status["bluetooth"].get("powered")),
        _check("matter_udp_5541", status["matter_udp_5541_listening"],
               "Matter bridge listening on UDP 5541",
               True, status["matter_udp_5541_listening"]),
        _check("lamp_heartbeat_fresh",
               bool(lamp.get("heartbeat_fresh")),
               f"status.json heartbeat within {HEARTBEAT_FRESH_S}s",
               f"<= {HEARTBEAT_FRESH_S}s", lamp.get("heartbeat_age_s")),
        _check("lamp_seen_no_misses",
               lamp.get("present") and not lamp.get("consecutive_misses"),
               "lamp seen by BLE scan (zero consecutive misses)",
               0, lamp.get("consecutive_misses")),
    ]
    if expect.get("ssid"):
        checks.insert(1, _check(
            "wifi_ssid_matches_snapshot", status["ssid"] == expect["ssid"],
            "joined SSID matches the snapshot", expect["ssid"],
            status["ssid"]))
    for unit in ("ragnar.service", "matter-lamp.service",
                 "bluetooth.service"):
        state = status["units"].get(unit, {})
        checks.append(_check(
            f"unit_{unit}_active", state.get("active"),
            f"{unit} is active", "active",
            f"{state.get('active_state')}/{state.get('sub_state')}"))
    return checks


# ---------------------------------------------------------------- preflight

def preflight(status, to="field"):
    """Home->Field (or Field->Home) preflight. Pure report, no action."""
    warnings, blockers = [], []
    if to == "field":
        warnings += [
            "Alexa breaks: the matter-lamp bridge needs wlan0 on the "
            "home LAN (Matter UDP 5541) plus Bluetooth to reach the "
            "lamp. Monitor mode takes wlan0 off the home AP, so Alexa "
            "loses the lamp until Home mode is restored and verified.",
            "Home networking drops: IPv4, default gateway, DNS and "
            "Tailscale-over-wifi go away with the managed association.",
            "Take a snapshot first (snapshot --confirm) so restore "
            "has SSID/gateway/DNS expectations to verify against.",
        ]
        if status["mode"] != "home":
            blockers.append(
                f"current mode is {status['mode']}, not home; "
                "refusing to plan a switch from an unknown state")
        if status["matter_udp_5541_listening"]:
            warnings.append(
                "Matter UDP 5541 is live now; field mode will silence it.")
        misses = status["lamp"].get("consecutive_misses") or 0
        if misses:
            warnings.append(
                f"lamp already degraded ({misses} consecutive misses); "
                "fix or record that before blaming the mode switch.")
        blockers.append(
            "monitor switch is not implemented (TODO gate); "
            "preflight only, nothing will be switched")
    else:  # to home
        warnings.append(
            "Restore is simulated only (restore --dry-run); verify "
            "every check passes before trusting Alexa again.")
        if status["mode"] == "home":
            warnings.append("already in home mode by actual state.")
    return {
        "from_mode": status["mode"], "to_mode": to,
        "warnings": warnings, "blockers": blockers,
        "ready": not blockers,
        "switch_implemented": False,
    }


# ------------------------------------------------- first-start preflight

_MAC_RE = re.compile(r"^([0-9a-f]{2}:){1,5}[0-9a-f]{2}$")


def _is_mac_like(entry):
    return bool(_MAC_RE.match(str(entry).strip().lower()))


def _whitelist_has_mac(whitelist, mac):
    """Exact MAC, or a MAC-prefix entry covering it (Pwnagotchi
    whitelist accepts prefixes like the defaults' fo:od:ba)."""
    mac = mac.strip().lower()
    for entry in whitelist:
        entry = str(entry).strip().lower()
        if entry == mac or (_is_mac_like(entry)
                            and mac.startswith(entry)):
            return True
    return False


def _fs_check(name, status, detail, blocker, expected=None, actual=None):
    """One first-start check. status: pass|fail|warn|unknown.
    blocker=True means Field first-start must not proceed."""
    return {"name": name, "status": status, "pass": status == "pass",
            "blocker": bool(blocker), "detail": detail,
            "expected": expected, "actual": actual}


def evaluate_first_start(status, facts, pairing_session=False,
                         expected_ssid=None,
                         expected_bssids=EXPECTED_HOME_BSSIDS):
    """Field first-start checklist. Pure: status + facts in, report
    out, no I/O, no action. Every missing/unknown prerequisite is a
    blocker with a plain human reason; warnings never block."""
    checks = []
    config = facts.get("config") or {}
    summary = config.get("summary")
    config_ok = config.get("state") == "ok" and summary is not None
    config_reason = (
        f"cannot verify from {config.get('path')}: config "
        f"{config.get('state')} ({config.get('reason')})")

    # Second adapter: wlan0 must stay the home client, so Field
    # monitor work needs its own radio.
    wifi_names = [i["name"] for i in status.get("wifi", [])]
    wlan1 = next((i for i in status.get("wifi", [])
                  if i["name"] == "wlan1"), None)
    if wlan1 is None:
        checks.append(_fs_check(
            "wlan1_present", "fail",
            "no wlan1 adapter found (wifi interfaces: "
            f"{', '.join(wifi_names) or 'none'}); Field first-start "
            "needs a second adapter so wlan0 stays on the home AP",
            True, "wlan1 present", wifi_names))
    elif wlan1.get("type") == "monitor":
        checks.append(_fs_check(
            "wlan1_present", "warn",
            "wlan1 is present but already in monitor type before "
            "first-start; confirm nothing else is using it",
            False, "wlan1 present, managed/idle", wlan1.get("type")))
    else:
        checks.append(_fs_check(
            "wlan1_present", "pass",
            f"wlan1 present (type {wlan1.get('type')})",
            False, "wlan1 present", wlan1.get("type")))

    # Config readability gates every config-derived check below.
    checks.append(_fs_check(
        "pwn_config_readable", "pass" if config_ok else "unknown",
        "Pwnagotchi config read and summarised (secrets redacted)"
        if config_ok else
        f"Pwnagotchi config {config.get('state')}: "
        f"{config.get('path')} {config.get('reason')}; display, "
        "whitelist, pairing and web password cannot be verified "
        "until a root/parent check reads it",
        not config_ok, "readable config.toml", config.get("state")))

    def config_check(name, ok, pass_detail, fail_detail,
                     expected, actual, warn_only=False):
        if not config_ok:
            checks.append(_fs_check(
                name, "unknown",
                f"{fail_detail} - {config_reason}",
                not warn_only, expected, None))
        elif ok:
            checks.append(_fs_check(name, "pass", pass_detail, False,
                                    expected, actual))
        else:
            checks.append(_fs_check(
                name, "warn" if warn_only else "fail", fail_detail,
                not warn_only, expected, actual))

    # Display: waveshare35lcd rotation 0 landscape on the TFT.
    if config_ok:
        dtype = summary.get("display_type")
        rotation = summary.get("display_rotation")
        enabled = summary.get("display_enabled")
        display_ok = (dtype == EXPECTED_DISPLAY_TYPE
                      and rotation == EXPECTED_DISPLAY_ROTATION
                      and enabled is not False)
        config_check(
            "display_waveshare35lcd_rotation0", display_ok,
            f"display is {EXPECTED_DISPLAY_TYPE} rotation "
            f"{EXPECTED_DISPLAY_ROTATION} (landscape)",
            f"display is type={dtype!r} rotation={rotation!r} "
            f"enabled={enabled!r}, expected "
            f"{EXPECTED_DISPLAY_TYPE!r} rotation "
            f"{EXPECTED_DISPLAY_ROTATION} enabled; the TFT would "
            "render wrong or not at all in Field mode",
            f"{EXPECTED_DISPLAY_TYPE} rotation "
            f"{EXPECTED_DISPLAY_ROTATION}",
            {"type": dtype, "rotation": rotation, "enabled": enabled})
    else:
        config_check("display_waveshare35lcd_rotation0", False, "",
                     "display type/rotation unverified",
                     f"{EXPECTED_DISPLAY_TYPE} rotation "
                     f"{EXPECTED_DISPLAY_ROTATION}", None)

    # Manual-mode flag: Pwnagotchi must not auto-start on boot.
    manual = facts.get("manual_flag") or {}
    if manual.get("state") == "present":
        checks.append(_fs_check(
            "manual_mode_flag", "pass",
            f"manual-mode flag present ({manual.get('path')}); "
            "Pwnagotchi stays off until started deliberately",
            False, "present", "present"))
    elif manual.get("state") == "absent":
        checks.append(_fs_check(
            "manual_mode_flag", "fail",
            f"manual-mode flag missing ({manual.get('path')}); "
            "touch it (root) so Pwnagotchi cannot auto-start and "
            "fight Ragnar for wlan0/fb0 on boot",
            True, "present", "absent"))
    else:
        checks.append(_fs_check(
            "manual_mode_flag", "unknown",
            f"manual-mode flag unverified ({manual.get('path')}): "
            f"{manual.get('reason')}; confirm it exists with a "
            "root/parent check before first-start",
            True, "present", "unknown"))

    # Pairing: armed pairing is a warning in the report, and
    # field-ready additionally requires an explicit pairing
    # session, so pairing is never left armed by accident.
    if not config_ok:
        config_check("pairing_state", False, "",
                     "pairing state unverified (armed pairing must "
                     "not be left on outside a pairing session)",
                     "disarmed, or armed with --pairing-session",
                     None)
    elif summary.get("pairing_armed") and not pairing_session:
        checks.append(_fs_check(
            "pairing_state", "warn",
            "pairing is ARMED (allow_pwnagotchlink_pairing=true) "
            "but this is not a declared pairing session; field-"
            "ready requires --pairing-session, and pairing must be "
            "set back to false right after pairing",
            True, "disarmed or --pairing-session", "armed"))
    elif summary.get("pairing_armed"):
        checks.append(_fs_check(
            "pairing_state", "warn",
            "pairing is ARMED and this run declares a pairing "
            "session (--pairing-session); set pairing back to "
            "false as soon as pairing completes",
            False, "armed only during pairing session", "armed"))
    else:
        checks.append(_fs_check(
            "pairing_state", "pass",
            "pairing is disarmed (allow_pwnagotchlink_pairing "
            "false/absent)", False, "disarmed", "disarmed"))

    if config_ok:
        config_check(
            "local_mode", summary.get("local_mode") is True,
            "local_mode=true (no outbound PwnagotchLink requests)",
            "local_mode is not true; PwnagotchLink may make "
            "outbound requests (notifications/Live Activity). "
            "Confirm that is intended for first-start",
            True, summary.get("local_mode"), warn_only=True)
        config_check(
            "plugin_enabled", summary.get("plugin_enabled") is True,
            "pwnagotchlink plugin enabled in config",
            "pwnagotchlink plugin is not enabled in config "
            "(main.plugins.pwnagotchlink.enabled)",
            True, summary.get("plugin_enabled"), warn_only=True)
    else:
        config_check("local_mode", False, "",
                     "local_mode unverified", True, None,
                     warn_only=True)
        config_check("plugin_enabled", False, "",
                     "plugin enabled state unverified", True, None,
                     warn_only=True)

    # Whitelist: home SSID and home BSSID both, so Field mode can
    # never target the home AP even if it is in range.
    ssid = expected_ssid or status.get("ssid")
    whitelist = summary.get("whitelist", []) if config_ok else []
    if not config_ok:
        config_check("whitelist_home_ssid", False, "",
                     "home SSID whitelist entry unverified",
                     ssid, None)
        config_check("whitelist_home_bssid", False, "",
                     "home BSSID whitelist entry unverified "
                     f"(expected {', '.join(expected_bssids)}); "
                     "apply the reviewed whitelist draft before "
                     "first-start",
                     list(expected_bssids), None)
        config_check("whitelist_gateway_mac", False, "",
                     "gateway MAC whitelist entry unverified "
                     "(draft extra; recommended, not required)",
                     DRAFT_GATEWAY_MAC, None, warn_only=True)
    else:
        config_check(
            "whitelist_home_ssid",
            bool(ssid) and ssid in whitelist,
            f"home SSID {ssid!r} is whitelisted",
            f"home SSID {ssid!r} is not in main.whitelist "
            f"({whitelist}); Field mode could target the home AP",
            ssid, whitelist)
        missing_bssids = [b for b in expected_bssids
                          if not _whitelist_has_mac(whitelist, b)]
        config_check(
            "whitelist_home_bssid", not missing_bssids,
            "home BSSID(s) whitelisted: "
            + ", ".join(expected_bssids),
            "home BSSID(s) missing from main.whitelist: "
            + ", ".join(missing_bssids)
            + "; apply the reviewed whitelist draft (root) before "
              "first-start",
            list(expected_bssids), whitelist)
        config_check(
            "whitelist_gateway_mac",
            _whitelist_has_mac(whitelist, DRAFT_GATEWAY_MAC),
            f"gateway MAC {DRAFT_GATEWAY_MAC} also whitelisted",
            f"gateway MAC {DRAFT_GATEWAY_MAC} not whitelisted "
            "(draft extra; recommended, not required)",
            DRAFT_GATEWAY_MAC, whitelist, warn_only=True)

    # Web password: presence/length/default only, never the value.
    if not config_ok:
        config_check("web_password_set", False, "",
                     "web password unverified (presence/length "
                     "only; value is never printed)",
                     "set, non-default, "
                     f">= {MIN_WEB_PASSWORD_LEN} chars", None)
    else:
        pw_ok = (summary.get("web_password_present")
                 and not summary.get("web_password_is_default")
                 and summary.get("web_password_length", 0)
                 >= MIN_WEB_PASSWORD_LEN)
        auth_note = ("" if summary.get("web_auth_enabled") is not False
                     else "; ui.web.auth is false, so the web UI "
                          "may not ask for it at all")
        config_check(
            "web_password_set", pw_ok,
            "web password is set and non-default "
            f"(length {summary.get('web_password_length')})"
            + auth_note,
            "web password is "
            + ("missing" if not summary.get("web_password_present")
               else "a known default" if summary.get(
                   "web_password_is_default")
               else f"only {summary.get('web_password_length')} "
                    "chars")
            + f"; set a non-default password of at least "
              f"{MIN_WEB_PASSWORD_LEN} chars before first-start"
            + auth_note,
            "set, non-default, "
            f">= {MIN_WEB_PASSWORD_LEN} chars",
            {"present": summary.get("web_password_present"),
             "length": summary.get("web_password_length"),
             "is_default": summary.get("web_password_is_default"),
             "username_is_default": summary.get(
                 "web_username_is_default")})

    # Dependencies (importable, find_spec only).
    deps = facts.get("dependencies") or {}
    missing_required = [d for d in REQUIRED_DEPENDENCIES
                        if not deps.get(d)]
    checks.append(_fs_check(
        "dependencies_required", "fail" if missing_required else "pass",
        "missing required plugin dependencies: "
        + ", ".join(missing_required)
        + "; install them in the Pwnagotchi Python environment"
        if missing_required else
        "required dependencies importable: "
        + ", ".join(REQUIRED_DEPENDENCIES),
        bool(missing_required),
        list(REQUIRED_DEPENDENCIES),
        {d: bool(deps.get(d)) for d in REQUIRED_DEPENDENCIES}))
    missing_optional = [d for d in OPTIONAL_DEPENDENCIES
                        if not deps.get(d)]
    checks.append(_fs_check(
        "dependencies_optional",
        "warn" if missing_optional else "pass",
        "optional dependency missing: "
        + ", ".join(missing_optional)
        + " (capture metadata only; first-start can proceed)"
        if missing_optional else
        "optional dependencies importable: "
        + ", ".join(OPTIONAL_DEPENDENCIES),
        False, list(OPTIONAL_DEPENDENCIES),
        {d: bool(deps.get(d)) for d in OPTIONAL_DEPENDENCIES}))

    # Handshakes dir: must exist; writability by the invoking user
    # is a warning only because the services run as root.
    shakes = facts.get("handshakes") or {}
    if shakes.get("state") == "present" and shakes.get("is_dir"):
        if shakes.get("writable"):
            checks.append(_fs_check(
                "handshakes_dir", "pass",
                f"handshakes dir exists and is writable "
                f"({shakes.get('path')})",
                False, "exists + writable", shakes.get("path")))
        else:
            checks.append(_fs_check(
                "handshakes_dir", "warn",
                f"handshakes dir exists ({shakes.get('path')}) but "
                "is not writable by the invoking user; the "
                "services run as root, so confirm root ownership/"
                "permissions with a parent check",
                False, "exists + writable", shakes.get("path")))
    elif shakes.get("state") == "present":
        checks.append(_fs_check(
            "handshakes_dir", "fail",
            f"handshakes path exists but is not a directory "
            f"({shakes.get('path')})",
            True, "directory", shakes.get("path")))
    elif shakes.get("state") == "absent":
        checks.append(_fs_check(
            "handshakes_dir", "fail",
            f"handshakes dir missing ({shakes.get('path')}); "
            "create it (root) before first-start so captures have "
            "somewhere to land",
            True, "exists", shakes.get("path")))
    else:
        checks.append(_fs_check(
            "handshakes_dir", "unknown",
            f"handshakes dir unverified ({shakes.get('path')}): "
            f"{shakes.get('reason')}; confirm it exists and is "
            "root-writable with a parent check",
            True, "exists + writable", "unknown"))

    # Lamp baseline: recorded before Field so a pre-existing miss
    # count is never blamed on the switch, and restore has a
    # baseline to return to. Misses alone warn; no baseline blocks.
    lamp = status.get("lamp") or {}
    if not lamp.get("present"):
        checks.append(_fs_check(
            "lamp_baseline_recorded", "fail",
            "lamp baseline not recorded: matter-lamp status.json "
            "missing/unreadable; fix or record the lamp state "
            "before Field so restore can be verified",
            True, "status.json present + fresh heartbeat", None))
    elif not lamp.get("heartbeat_fresh"):
        checks.append(_fs_check(
            "lamp_baseline_recorded", "fail",
            "lamp baseline stale: status.json heartbeat age "
            f"{lamp.get('heartbeat_age_s')}s (fresh is "
            f"<= {HEARTBEAT_FRESH_S}s); wait for a fresh heartbeat "
            "so misses/reachable are a real baseline",
            True, "fresh heartbeat", lamp.get("heartbeat_age_s")))
    else:
        misses = lamp.get("consecutive_misses") or 0
        baseline = {
            "consecutive_misses": lamp.get("consecutive_misses"),
            "reachable": lamp.get("reachable"),
            "ble_connected": lamp.get("ble_connected"),
            "error_class": lamp.get("error_class"),
            "heartbeat_age_s": lamp.get("heartbeat_age_s"),
            "last_seen_at": lamp.get("last_seen_at"),
        }
        if misses or lamp.get("reachable") is False:
            checks.append(_fs_check(
                "lamp_baseline_recorded", "warn",
                f"lamp baseline recorded: reachable="
                f"{lamp.get('reachable')}, {misses} consecutive "
                f"misses, error={lamp.get('error_class')}; this is "
                "pre-existing (lamp moved/unreachable), do not "
                "blame the Field switch, and restore must return "
                "to at least this baseline",
                False, "baseline recorded", baseline))
        else:
            checks.append(_fs_check(
                "lamp_baseline_recorded", "pass",
                "lamp baseline recorded and healthy: reachable="
                f"{lamp.get('reachable')}, {misses} consecutive "
                "misses",
                False, "baseline recorded", baseline))

    blockers = [c["detail"] for c in checks if c["blocker"]]
    warnings = [c["detail"] for c in checks
                if c["status"] == "warn" and not c["blocker"]]
    return {
        "kind": "field-first-start-preflight",
        "pairing_session_declared": bool(pairing_session),
        "expected_ssid": ssid,
        "expected_bssids": list(expected_bssids),
        "checks": checks,
        "blockers": blockers,
        "warnings": warnings,
        "field_ready": not blockers,
        "verdict": ("ready for Field first-start prerequisites "
                    "(switch itself is still not implemented)"
                    if not blockers else
                    f"blocked: {len(blockers)} blocker(s) must be "
                    "fixed before Field first-start"),
    }


# ------------------------------------------- framebuffer handoff dry-run

def framebuffer_handoff_plan(status=None, fb=None):
    """Ordered framebuffer handoff plan, dry-run data only.

    The Ragnar portrait renderer (ragnar.service) owns /dev/fb0 in
    Home mode; Pwnagotchi (waveshare35lcd, rotation 0, landscape)
    needs the same panel in Field mode. This returns the ordered
    steps a future, separately reviewed switch would take, with the
    argv it would use recorded as data. Nothing here executes:
    every step is executed=False, and the pause/resume TODO gates
    still refuse any real switch. Observed live 2026-12-26:
    ragnar.service ExecStartPre already stops pwnagotchi/bettercap,
    which is the restore backstop noted in the plan.
    """
    fb = fb or {}
    gate = ("requires --confirm and --allow-field-switch; switch "
            "not implemented, dry-run only")
    raw_steps = [
        ("verify_fb_device", None,
         f"confirm {fb.get('device', '/dev/fb0')} is the ili9486 "
         f"panel (name={fb.get('name')!r}, "
         f"virtual_size={fb.get('virtual_size')!r}, expected "
         "ili9486drmfb 480,320) before touching anything",
         "sysfs name/size match the TFT; abort if a different "
         "display is attached"),
        ("snapshot_home_state", None,
         "take a Home snapshot first (snapshot --confirm) so "
         "restore has SSID/gateway/DNS/lamp-baseline expectations",
         "snapshot file written and loadable"),
        ("verify_fb_owner_before", None,
         "confirm ragnar.service is active and is the fb0 owner "
         "(portrait renderer); confirm pwnagotchi/bettercap are "
         "inactive/disabled before handoff",
         "exactly one fb owner: ragnar"),
        ("stop_ragnar_renderer",
         ["systemctl", "stop", "ragnar.service"],
         "stop the Ragnar renderer/service so it releases fb0 "
         "before Pwnagotchi starts; never run both renderers at "
         "once",
         "ragnar.service inactive"),
        ("verify_fb_released", None,
         "verify fb0 has no owner and the panel is quiescent "
         "before Pwnagotchi opens it",
         "no process holds fb0"),
        ("start_bettercap", ["systemctl", "start", "bettercap.service"],
         "start bettercap (Ragnar-managed unit) for the Field "
         "session; confirm the pwnagotchi launcher does not also "
         "start its own bettercap before executing this for real",
         "bettercap.service active"),
        ("start_pwnagotchi",
         ["systemctl", "start", "pwnagotchi.service"],
         "start Pwnagotchi; it opens fb0 as waveshare35lcd "
         "rotation 0 (landscape) per first-start preflight",
         "pwnagotchi.service active"),
        ("verify_pwnagotchi_owns_fb", None,
         "verify Pwnagotchi owns fb0 and the landscape face/UI "
         "is on the glass; verify wlan1 (not wlan0) is the "
         "monitor radio and wlan0 stayed home",
         "one fb owner: pwnagotchi; home wifi intact"),
        ("field_session", None,
         "manual Field session; pairing only inside a declared "
         "pairing session, disarm pairing immediately after",
         "operator present for the whole session"),
        ("stop_pwnagotchi",
         ["systemctl", "stop", "pwnagotchi.service"],
         "stop Pwnagotchi at the end of the Field session so it "
         "releases fb0 and the monitor radio",
         "pwnagotchi.service inactive"),
        ("stop_bettercap", ["systemctl", "stop", "bettercap.service"],
         "stop bettercap after Pwnagotchi",
         "bettercap.service inactive"),
        ("verify_fb_released_again", None,
         "verify fb0 has no owner before Ragnar reopens it",
         "no process holds fb0"),
        ("start_ragnar_renderer",
         ["systemctl", "start", "ragnar.service"],
         "restore the Ragnar portrait renderer on fb0 (its "
         "ExecStartPre also stops pwnagotchi/bettercap, a "
         "backstop if a stop above was missed)",
         "ragnar.service active"),
        ("verify_ragnar_owns_fb_and_home", None,
         "verify Ragnar owns fb0 again, then run restore "
         "--dry-run checks (managed wifi, gateway, DNS, "
         "bluetooth, Matter UDP 5541, lamp heartbeat/misses vs "
         "the pre-Field baseline) plus the manual Alexa check",
         "all restore checks pass; Alexa toggles the lamp"),
    ]
    steps = [
        {"order": i + 1, "step": name, "argv": argv,
         "detail": detail, "verify": verify, "gate": gate,
         "result": "dry_run", "executed": False}
        for i, (name, argv, detail, verify) in enumerate(raw_steps)
    ]
    return {
        "kind": "framebuffer-handoff-plan",
        "dry_run": True,
        "executed": False,
        "fb": fb,
        "from_mode": (status or {}).get("mode"),
        "steps": steps,
        "note": "plan only: no step was executed, and the "
                "pause/resume TODO gates still block any real "
                "switch without a separate reviewed change",
    }


# ----------------------------------------------------------------- snapshot

def build_snapshot(status):
    route = status["default_route"] or {}
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "home-field-mode-snapshot",
        "created_at": status["collected_at"],
        "hostname": status["hostname"],
        "mode_at_snapshot": status["mode"],
        "restore_expectations": {
            "ssid": status["ssid"],
            "primary_wlan": status["primary_wlan"],
            "ipv4": status["ipv4"],
            "gateway": route.get("gateway"),
            "dns": status["dns"]["nameservers"],
            "bluetooth_powered": status["bluetooth"].get("powered"),
            "matter_udp_port": MATTER_UDP_PORT,
            "units_active": [u for u, s in status["units"].items()
                             if s.get("active")],
        },
        "status": status,
    }


def snapshot_path(out_dir, when):
    stamp = when.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return Path(out_dir) / f"mode-snapshot-{stamp}.json"


def write_snapshot(snapshot, out_dir, when):
    """The only write in this module. Dir 0700, file 0600, atomic."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(out_dir, 0o700)
    except OSError:
        pass
    path = snapshot_path(out_dir, when)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def latest_snapshot(out_dir):
    try:
        files = sorted(Path(out_dir).glob("mode-snapshot-*.json"))
    except OSError:
        return None
    return files[-1] if files else None


def load_snapshot(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("kind") != (
            "home-field-mode-snapshot"):
        raise ValueError(f"{path} is not a mode snapshot")
    return data


# ------------------------------------------------------- TODO pause / resume

def _todo_gate(action, confirm, allow_field_switch):
    """Explicit TODO gate for the future monitor switch.

    Blocked unless BOTH gates are given, and still blocked (not
    implemented) when they are. This function must never grow a real
    switch without a separate, reviewed change plus restore tests.
    """
    if not (confirm and allow_field_switch):
        return {
            "action": action, "result": "blocked",
            "reason": "requires BOTH --confirm and --allow-field-switch; "
                      "dry-run is the default and nothing was changed",
        }
    return {
        "action": action, "result": "blocked_todo_not_implemented",
        "reason": "TODO: monitor switch intentionally not implemented "
                  "yet; home appliance first. Nothing was changed.",
    }


def pause_home(confirm=False, allow_field_switch=False):
    """TODO: would pause matter-lamp + move wlan0 to monitor. Blocked."""
    return _todo_gate("pause_home", confirm, allow_field_switch)


def resume_home(confirm=False, allow_field_switch=False):
    """TODO: would restore managed wifi + matter-lamp. Blocked."""
    return _todo_gate("resume_home", confirm, allow_field_switch)


# ------------------------------------------------------------------ restore

def restore_plan(status, snapshot=None, confirm=False,
                 allow_field_switch=False):
    """Dry-run restore simulation + verification checks. No action."""
    expect = (snapshot or {}).get("restore_expectations", {})
    checks = verify_home(status, snapshot)
    steps = [
        {"step": "load_snapshot",
         "result": "simulated" if snapshot else "skipped",
         "detail": ("snapshot expectations loaded"
                    if snapshot else
                    "no snapshot found; verifying against generic "
                    "home expectations only")},
        {"step": "pause_field_monitor", **{
            k: v for k, v in pause_home(confirm, allow_field_switch).items()
            if k != "action"}},
        {"step": "rejoin_home_wifi", "result": "simulated",
         "detail": f"would rejoin SSID {expect.get('ssid') or '(snapshot)'}"
                   " as managed client; not executed in dry-run"},
        {"step": "verify_network", "result": "simulated",
         "detail": "IPv4 / gateway / DNS checks below"},
        {"step": "verify_bluetooth_and_matter", "result": "simulated",
         "detail": "bluetooth powered + Matter UDP 5541 checks below"},
        {"step": "verify_lamp_heartbeat", "result": "simulated",
         "detail": "status.json heartbeat + misses checks below"},
        {"step": "manual_alexa_check", "result": "manual",
         "detail": "ask Alexa to toggle the lamp; only a human/Echo "
                   "round-trip proves the bridge end to end"},
    ]
    return {
        "dry_run": True,
        "executed": False,
        "snapshot_ssid": expect.get("ssid"),
        "steps": steps,
        "checks": checks,
        "all_checks_pass": all(c["pass"] for c in checks),
        "failing": [c["name"] for c in checks if not c["pass"]],
    }


# ---------------------------------------------------------------------- CLI

def _print_status(s):
    lamp = s["lamp"]
    print(f"mode: {s['mode']}  health: "
          f"{'ok' if s['health']['ok'] else 'DEGRADED'}")
    for problem in s["health"]["problems"]:
        print(f"  ! {problem}")
    print(f"wifi: {s['primary_wlan']} ssid={s['ssid']!r} "
          f"ipv4={s['ipv4']} gateway="
          f"{(s['default_route'] or {}).get('gateway')} "
          f"dns={s['dns']['nameservers']}")
    print(f"bluetooth powered: {s['bluetooth'].get('powered')}  "
          f"matter udp {MATTER_UDP_PORT}: "
          f"{s['matter_udp_5541_listening']}")
    print(f"lamp: heartbeat_age_s={lamp.get('heartbeat_age_s')} "
          f"misses={lamp.get('consecutive_misses')} "
          f"reachable={lamp.get('reachable')} "
          f"error={lamp.get('error_class')}")
    for unit, state in s["units"].items():
        print(f"  {unit}: {state['active_state']}/{state['sub_state']}")


def _print_checks(checks):
    for c in checks:
        print(f"  [{'PASS' if c['pass'] else 'FAIL'}] {c['name']}: "
              f"{c['detail']} (actual={c['actual']!r})")


def _print_first_start(report):
    print(f"first-start preflight: "
          f"{'FIELD-READY' if report['field_ready'] else 'BLOCKED'}"
          f" - {report['verdict']}")
    for c in report["checks"]:
        tag = c["status"].upper()
        if c["blocker"]:
            tag += "/BLOCKER"
        print(f"  [{tag}] {c['name']}: {c['detail']}")


def _print_handoff(plan):
    print("framebuffer handoff dry-run (nothing executed):")
    for step in plan["steps"]:
        argv = " ".join(step["argv"]) if step["argv"] else "(verify)"
        print(f"  {step['order']:2d}. {step['step']}: {argv}")
        print(f"      {step['detail']}")
        print(f"      verify: {step['verify']}")
    print(f"  note: {plan['note']}")


def main(argv=None, probes=None):
    parser = argparse.ArgumentParser(
        description="Ragnar Home/Field mode manager (dry-run first).")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("status", help="derived mode + actual state")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("preflight", help="warn before a mode switch")
    p.add_argument("--to", choices=("field", "home"), default="field")
    p.add_argument("--first-start", action="store_true",
                   help="add the Field first-start checklist + "
                        "framebuffer handoff dry-run (read-only)")
    p.add_argument("--pairing-session", action="store_true",
                   help="declare this run is a pairing session "
                        "(required for field-ready while pairing "
                        "is armed)")
    p.add_argument("--expect-ssid", default=None,
                   help="home SSID that must be whitelisted "
                        "(default: current managed SSID)")
    p.add_argument("--expect-bssid", action="append", default=None,
                   metavar="MAC",
                   help="home BSSID that must be whitelisted; "
                        "repeatable (default: verified home BSSID)")
    p.add_argument("--config", default=None,
                   help="Pwnagotchi config.toml path override")
    p.add_argument("--manual-flag", default=None,
                   help="manual-mode flag path override")
    p.add_argument("--handshakes-dir", default=None,
                   help="handshakes directory override")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("handoff",
                       help="framebuffer handoff plan (dry-run only)")
    p.add_argument("--dry-run", action="store_true",
                   help="required; handoff execution is not "
                        "implemented")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("snapshot", help="snapshot home state to JSON")
    p.add_argument("--confirm", action="store_true",
                   help="actually write the snapshot (default: dry-run)")
    p.add_argument("--out-dir", default=str(DEFAULT_SNAPSHOT_DIR))
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("restore", help="simulate + verify a home restore")
    p.add_argument("--dry-run", action="store_true",
                   help="required; restore execution is not implemented")
    p.add_argument("--snapshot", default=None,
                   help="snapshot path (default: latest in ~/mode-snapshots)")
    p.add_argument("--out-dir", default=str(DEFAULT_SNAPSHOT_DIR))
    p.add_argument("--confirm", action="store_true")
    p.add_argument("--allow-field-switch", action="store_true")
    p.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    probes = probes or Probes()
    if args.command == "preflight":
        if args.config:
            probes.pwn_config = Path(args.config)
        if args.manual_flag:
            probes.manual_flag = Path(args.manual_flag)
        if args.handshakes_dir:
            probes.handshakes_dir = Path(args.handshakes_dir)
    status = collect_status(probes)

    if args.command == "status":
        print(json.dumps(status, indent=2) if args.json
              else "", end="")
        if not args.json:
            _print_status(status)
        return 0

    if args.command == "preflight":
        report = preflight(status, to=args.to)
        first_start = None
        if args.first_start:
            facts = probes.first_start_facts()
            first_start = evaluate_first_start(
                status, facts,
                pairing_session=args.pairing_session,
                expected_ssid=args.expect_ssid,
                expected_bssids=tuple(args.expect_bssid)
                if args.expect_bssid else EXPECTED_HOME_BSSIDS)
            report["first_start"] = first_start
            report["framebuffer_handoff"] = framebuffer_handoff_plan(
                status, fb=facts.get("fb"))
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(f"preflight {report['from_mode']} -> {report['to_mode']}"
                  f": ready={report['ready']}")
            for w in report["warnings"]:
                print(f"  WARNING: {w}")
            for b in report["blockers"]:
                print(f"  BLOCKER: {b}")
            if first_start is not None:
                _print_first_start(first_start)
                _print_handoff(report["framebuffer_handoff"])
        if first_start is not None and not first_start["field_ready"]:
            return 1
        return 0

    if args.command == "handoff":
        if not args.dry_run:
            gate = pause_home(False, False)
            print(json.dumps(gate, indent=2) if args.json
                  else f"refused: handoff is dry-run only; "
                       f"{gate['reason']}")
            return 2
        plan = framebuffer_handoff_plan(status, fb=probes.fb_info())
        if args.json:
            print(json.dumps(plan, indent=2))
        else:
            _print_handoff(plan)
        return 0

    if args.command == "snapshot":
        snap = build_snapshot(status)
        path = snapshot_path(args.out_dir, probes.clock())
        if not args.confirm:
            report = {"dry_run": True, "executed": False,
                      "would_write": str(path), "snapshot": snap}
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                print(f"dry-run: would write {path} "
                      f"(mode={snap['mode_at_snapshot']}, "
                      f"ssid={snap['restore_expectations']['ssid']!r}); "
                      "re-run with --confirm to write. Nothing written.")
            return 0
        written = write_snapshot(snap, args.out_dir, probes.clock())
        report = {"dry_run": False, "executed": True,
                  "written": str(written), "snapshot": snap}
        print(json.dumps(report, indent=2) if args.json
              else f"wrote {written}")
        return 0

    if args.command == "restore":
        if not args.dry_run:
            gate = resume_home(args.confirm, args.allow_field_switch)
            print(json.dumps(gate, indent=2) if args.json
                  else f"refused: {gate['reason']}")
            return 2
        snapshot, snap_error = None, None
        snap_path = args.snapshot or latest_snapshot(args.out_dir)
        if snap_path:
            try:
                snapshot = load_snapshot(snap_path)
            except (OSError, ValueError) as exc:
                snap_error = str(exc)
        if snap_error:
            print(f"refused: cannot load snapshot: {snap_error}")
            return 2
        plan = restore_plan(status, snapshot, confirm=args.confirm,
                            allow_field_switch=args.allow_field_switch)
        plan["snapshot_path"] = str(snap_path) if snap_path else None
        if args.json:
            print(json.dumps(plan, indent=2))
        else:
            print("restore dry-run simulation (nothing executed):")
            for step in plan["steps"]:
                print(f"  {step['step']}: {step['result']} - "
                      f"{step.get('detail') or step.get('reason')}")
            print("verification checks:")
            _print_checks(plan["checks"])
            print(f"all_checks_pass: {plan['all_checks_pass']}"
                  + (f"  failing: {plan['failing']}"
                     if plan["failing"] else ""))
        return 0 if plan["all_checks_pass"] else 1

    return 2  # pragma: no cover - argparse enforces the command set


if __name__ == "__main__":
    sys.exit(main())
