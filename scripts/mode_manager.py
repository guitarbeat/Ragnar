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
    mode_manager.py snapshot  [--confirm] [--out-dir DIR] [--json]
    mode_manager.py restore   --dry-run [--snapshot PATH]
                              [--confirm] [--allow-field-switch] [--json]

Exit codes: 0 = report produced (status/preflight/snapshot dry-run,
restore simulation), 1 = restore verification has failing checks,
2 = refused (missing gate flags / unreadable snapshot).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1
MATTER_UDP_PORT = 5541
HEARTBEAT_FRESH_S = 120
DEFAULT_STATUS_JSON = Path.home() / "matter-lamp-data" / "status.json"
DEFAULT_SNAPSHOT_DIR = Path.home() / "mode-snapshots"
DEFAULT_RESOLV_CONF = Path("/etc/resolv.conf")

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

class Probes:
    """Injectable probe bundle; tests pass a fake runner + temp files."""

    def __init__(self, runner=default_runner,
                 status_json=DEFAULT_STATUS_JSON,
                 resolv_conf=DEFAULT_RESOLV_CONF, clock=_utcnow):
        self.runner = runner
        self.status_json = Path(status_json)
        self.resolv_conf = Path(resolv_conf)
        self.clock = clock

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


def main(argv=None, probes=None):
    parser = argparse.ArgumentParser(
        description="Ragnar Home/Field mode manager (dry-run first).")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("status", help="derived mode + actual state")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("preflight", help="warn before a mode switch")
    p.add_argument("--to", choices=("field", "home"), default="field")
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
    status = collect_status(probes)

    if args.command == "status":
        print(json.dumps(status, indent=2) if args.json
              else "", end="")
        if not args.json:
            _print_status(status)
        return 0

    if args.command == "preflight":
        report = preflight(status, to=args.to)
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(f"preflight {report['from_mode']} -> {report['to_mode']}"
                  f": ready={report['ready']}")
            for w in report["warnings"]:
                print(f"  WARNING: {w}")
            for b in report["blockers"]:
                print(f"  BLOCKER: {b}")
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
