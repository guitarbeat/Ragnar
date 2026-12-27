# Home / Field mode

Ragnar is a home appliance first. In **Home mode** `wlan0` stays a
managed client of the home AP, Bluetooth stays powered, and the
single `matter-lamp` container bridges the MELK-OA21 corner lamp to
Alexa over Matter (UDP 5541) + BLE. **Field mode** (monitor-mode
radio work) would take that same radio off the home network, so it
is treated as a deliberate, reversible excursion, never a default.

`scripts/mode_manager.py` is the mode manager. Today it is
**read-only status + dry-run planning only**: the monitor switch is
an explicit TODO gate, not implemented. Nothing in this lane touches
display code, so TFT pretty rendering, night dim, ambient mode, and
the single Lamp pill are preserved exactly as they are. Security
fixes already in the tree are untouched; this lane adds new files
only.

## CLI

```sh
python3 scripts/mode_manager.py status [--json]
python3 scripts/mode_manager.py preflight [--to field|home] [--json]
python3 scripts/mode_manager.py snapshot [--confirm] [--out-dir DIR] [--json]
python3 scripts/mode_manager.py restore --dry-run [--snapshot PATH] [--json]
```

Exit codes: `0` report produced, `1` restore verification has
failing checks, `2` refused (missing gate flags / bad snapshot).

## Status is derived, never remembered

`status` derives the mode from actual state on every run; there is
no saved mode flag to drift from reality:

- systemd units via `systemctl show`: `ragnar`, `matter-lamp`
  (active/exited is its healthy state), `bluetooth`,
  `NetworkManager`, `tailscaled`
- wifi type/SSID/channel via `iw dev` (managed vs monitor)
- IPv4 via `ip -br addr`, gateway via `ip route`, DNS from
  `/etc/resolv.conf`
- Bluetooth powered via `bluetoothctl show`
- Matter bridge listening on UDP 5541 via `ss -lun`
- lamp health from `~/matter-lamp-data/status.json`: heartbeat age,
  `consecutive_misses`, reachable/BLE state, error class

Mode derivation: any wlan in monitor type is `field`; a managed
wlan with SSID + IPv4 + a default route through it is `home`;
managed but incomplete networking is `degraded`; no wlan at all is
`unknown`. Lamp health is reported separately from transport mode,
so "home but lamp unseen (N consecutive misses)" is visible instead
of being flattened into a fake green. That was the live state on
2026-12-27: home transport, fresh heartbeat, double-digit misses,
`not_advertising`.

All probes are argv-list, read-only, no sudo, no shell. The runner
refuses any argv outside a small read-only allowlist, and the tests
assert that.

## Preflight: Home to Field

`preflight` (default `--to field`) prints warnings and blockers and
changes nothing. The headline warning, by design:

> Alexa breaks: the matter-lamp bridge needs wlan0 on the home LAN
> (Matter UDP 5541) plus Bluetooth to reach the lamp. Monitor mode
> takes wlan0 off the home AP, so Alexa loses the lamp until Home
> mode is restored and verified.

It also warns that IPv4/gateway/DNS/Tailscale-over-wifi drop with
the association, that a snapshot should be taken first, and if the
lamp is already degraded, so a pre-existing miss count is not later
blamed on the switch. Preflight from a non-home state is blocked,
and the not-yet-implemented switch is always listed as a blocker.

## Snapshot

Dry-run is the default: `snapshot` prints the path it *would* write
and writes nothing, not even the directory. The one real action in
this lane needs `--confirm`:

```sh
python3 scripts/mode_manager.py snapshot --confirm
# writes ~/mode-snapshots/mode-snapshot-YYYYMMDDTHHMMSSZ.json
```

Directory `0700`, file `0600`, atomic replace. The snapshot holds
the full collected status plus `restore_expectations` (SSID,
primary wlan, IPv4, gateway, DNS, Bluetooth powered, Matter port,
active units). No MAC addresses are retained.

## Restore: simulation + verification

`restore --dry-run` simulates the return to Home and verifies
current actual state, executing nothing:

1. load snapshot expectations (latest in `~/mode-snapshots/`, or
   `--snapshot PATH`; generic home expectations if none)
2. pause field/monitor (TODO gate, reports `blocked`)
3. rejoin home SSID as managed client (simulated)
4. verify network, Bluetooth + Matter, lamp heartbeat (checks below)
5. manual Alexa check: ask Alexa to toggle the lamp. Only an Echo
   round-trip proves the bridge end to end.

Verification checks, each with its own pass/fail and actual value:
`wifi_managed`, `wifi_ssid_matches_snapshot` (when a snapshot
exists), `wifi_not_monitor`, `ipv4_present`, `default_gateway`,
`dns_present`, `bluetooth_powered`, `matter_udp_5541`,
`lamp_heartbeat_fresh` (within 120s), `lamp_seen_no_misses`, and
`unit_<name>_active` for `ragnar`, `matter-lamp`, `bluetooth`.
Exit code is `1` while any check fails, with the failing names
listed. A restore that "ran" but leaves misses climbing is a
failed restore, and the output says so.

## TODO gates: pause / resume

`pause_home()` / `resume_home()` in `scripts/mode_manager.py` are
the future switch hooks. They return `blocked` unless **both**
`--confirm` and `--allow-field-switch` are given, and even then
return `blocked_todo_not_implemented`. `restore` without
`--dry-run` is refused the same way. Tests never switch modes and
assert every flag combination stays blocked.

Implementing the real switch later needs, at minimum: a reviewed
change that pauses matter-lamp cleanly, moves only the intended
interface to monitor, restores managed association from the
snapshot, then passes every verification check above plus the
manual Alexa round-trip, with a timed auto-restore if the operator
goes silent. Until that lands and is tested on hardware, Home mode
is the only mode this manager will put the box in, which is to say
it leaves the box exactly as it found it.

## Tests

```sh
python3 -m pytest tests/test_mode_manager.py -q
```

Mocked probes only: canned `systemctl`/`iw`/`ip`/`bluetoothctl`/`ss`
output, temp `status.json`/`resolv.conf`, snapshot writes under
`tmp_path`. Coverage includes parsers, mode derivation
(home/field/degraded/unknown), home-but-lamp-degraded health,
preflight Alexa warning, snapshot dry-run vs `--confirm`
permissions, TODO gates in all flag combinations, restore dry-run
simulation with pass/fail checks, and a source scan proving no
mutating commands exist in the module.
