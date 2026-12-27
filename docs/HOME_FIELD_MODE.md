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
python3 scripts/mode_manager.py preflight --first-start [--pairing-session]
    [--expect-ssid SSID] [--expect-bssid MAC ...]
    [--config PATH] [--manual-flag PATH] [--handshakes-dir PATH] [--json]
python3 scripts/mode_manager.py handoff --dry-run [--json]
python3 scripts/mode_manager.py snapshot [--confirm] [--out-dir DIR] [--json]
python3 scripts/mode_manager.py restore --dry-run [--snapshot PATH] [--json]
```

Exit codes: `0` report produced (and, with `--first-start`, the
first-start prerequisites are met), `1` restore verification or
first-start preflight has failing checks, `2` refused (missing
gate flags / bad snapshot). Plain `preflight` without
`--first-start` keeps its original output shape and exit code.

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

## First-start preflight: Field prerequisites

`preflight --first-start` (2026-12-26, Aaron approved) adds the
Field first-start checklist to the normal preflight report, in
both human and `--json` form (`first_start` key, plus
`framebuffer_handoff`). It is read-only: no sudo, no service
commands, no monitor mode, no lamp commands. Each check is
`pass` / `fail` / `warn` / `unknown` with a plain human reason;
blockers make `field_ready` false and the CLI exit `1`. The
switch itself stays unimplemented (`ready` / `switch_implemented`
unchanged), so field-ready means prerequisites met, nothing more.

Checks, in order:

- `wlan1_present`: a second wifi adapter exists, so `wlan0` stays
  the home client. No `wlan1` is a blocker. Already-monitor
  `wlan1` warns.
- `pwn_config_readable`: `/etc/pwnagotchi/config.toml` read and
  summarised. Unreadable (on the live Pi it is root-only, so an
  unprivileged run gets permission denied), missing, or invalid
  TOML is `unknown`/blocked with the reason, and every
  config-derived check below reports unknown instead of guessing.
  Secret values are never printed: the web password is reduced to
  presence, length, and is-default; the username to is-default.
- `display_waveshare35lcd_rotation0`: `ui.display.type` is
  `waveshare35lcd`, rotation `0`, not disabled, so Pwnagotchi
  drives the ili9486 480x320 TFT landscape.
- `manual_mode_flag`: `/etc/pwnagotchi/.ragnar-manual-mode`
  present, so Pwnagotchi cannot auto-start on boot. A parent
  directory that cannot be traversed is `unknown`, not absent.
- `pairing_state`: `allow_pwnagotchlink_pairing` (legacy
  `allow_pairing` fallback) disarmed passes. Armed pairing is
  always reported as a warning, and field-ready additionally
  requires `--pairing-session` on the command line, so pairing is
  never left armed by accident. Disarm it right after pairing.
- `local_mode` / `plugin_enabled`: warnings only. `local_mode`
  must be a real TOML boolean `true` for local-only operation.
- `whitelist_home_ssid` / `whitelist_home_bssid`: `main.whitelist`
  contains the home SSID (default: the current managed SSID) and
  the verified home BSSID `de:36:0c:fd:53:50` (MAC-prefix entries
  count; `--expect-ssid` / `--expect-bssid` override). The draft
  gateway MAC `de:36:0c:fd:53:51` is a warning-only extra.
- `web_password_set`: present, non-default, at least 8 chars
  (presence/length only). `ui.web.auth = false` is called out.
- `dependencies_required` / `dependencies_optional`: `flask`,
  `flask_wtf`, `tomlkit`, `cryptography` importable (checked with
  `find_spec`, nothing imported); missing `scapy` only warns.
- `handshakes_dir`: exists (path from `--handshakes-dir`, else
  plugin `handshakes_dir`, else `bettercap.handshakes`, else
  `/etc/pwnagotchi/handshakes`). Missing/unknown blocks; present
  but not writable by the invoking user warns, because the
  services run as root and only a root check can confirm.
- `lamp_baseline_recorded`: `status.json` present with a fresh
  heartbeat, recording misses/reachable/error as the pre-Field
  baseline. Misses or unreachable warn (pre-existing, for example
  the lamp moved on 2026-12-26) and never block by themselves;
  a missing or stale baseline blocks, because restore would have
  nothing to verify against.

Expected live verdict until the blockers are fixed: blocked, no
`wlan1` adapter, config/manual-flag/handshakes unverifiable
without root, and the BSSID whitelist entry unapplied/unverified.
Parent/root steps to clear those are listed under Tests below.

## Framebuffer handoff: dry-run plan

`handoff --dry-run` (also embedded in `--first-start` output)
prints the ordered plan for handing `/dev/fb0` between the Ragnar
portrait renderer and Pwnagotchi. Every step is data only
(`executed: false`, `result: dry_run`), the future `systemctl`
argv is recorded for review, and the probe runner still refuses
to run any of it. `handoff` without `--dry-run` is refused.

1. verify fb device (ili9486drmfb, 480,320) and snapshot Home state
2. verify Ragnar is the fb0 owner, pwnagotchi/bettercap inactive
3. stop `ragnar.service`, verify fb0 released
4. start `bettercap.service`, then `pwnagotchi.service`
   (confirm the launcher does not double-start bettercap first)
5. verify Pwnagotchi owns fb0 landscape and `wlan1`, not `wlan0`,
   is the monitor radio
6. manual Field session (pairing only in a declared session)
7. stop `pwnagotchi.service`, then `bettercap.service`, verify
   fb0 released
8. start `ragnar.service` (its `ExecStartPre` also stops
   pwnagotchi/bettercap, a restore backstop)
9. verify Ragnar owns fb0, run restore checks against the
   pre-Field lamp baseline, manual Alexa round-trip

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
mutating commands can run (the handoff plan's future argv is inert
data and the runner refuses it). First-start coverage: all-ready
with lamp misses as a warning, the live blocked mirror (no
`wlan1`, unreadable config), pairing armed with and without
`--pairing-session`, display/whitelist/password blockers with the
password value asserted absent from every report, dependency and
handshakes/manual-flag failures, stale/missing lamp baseline,
config state classification, MAC-prefix whitelist entries, and
handoff step ordering with zero probe calls. Tests never start
Pwnagotchi/bettercap, never enter monitor mode, and never send
lamp commands.

Parent/root steps the first-start report will ask for until done:
confirm `/etc/pwnagotchi/.ragnar-manual-mode` exists, apply the
reviewed whitelist draft (home SSID + BSSID) to
`/etc/pwnagotchi/config.toml`, confirm display
`waveshare35lcd` rotation `0`, pairing disarmed outside a pairing
session, a non-default web password, and that
`/etc/pwnagotchi/handshakes` exists and is root-writable, then
re-run `preflight --first-start` as a user who can read the
config (or verify those items by hand). The remaining hardware
blocker is a `wlan1` adapter.
