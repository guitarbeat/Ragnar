# PwnagotchLink plugin install plan (Lane D)

Status: PLAN ONLY. Nothing installed or enabled, no Pi changes made.
Prepared 2026-12-26 from the repo Aaron supplied.

## Source read

- Repo: https://github.com/tiimjcb/pwnagotchlink-plugin-test
- Commit read: `154b423f088fbf93523f20d8847431a32546adb8`
  (2026-12-24, "Publish plugin v0.1.0-test.1")
- Files read: `README.md`, `config.toml`, `LICENSE` (MIT), `pwnagotchlink.py`
  (6,462 lines, plugin `__version__ = "0.1.0-test.1"`)
- This is the **TestFlight / preprod** build: `RELEASE_CHANNEL = "preprod"`,
  `BACKEND_BASE_URL = "https://api-preprod.pwnagotch.link"`,
  `UPDATE_REPOSITORY = "tiimjcb/pwnagotchlink-plugin-test"`.
  README warning: if using the App Store app, use the separate stable plugin
  repo (`tiimjcb/pwnagotchlink-plugin`) instead. Do not mix channels.
- TestFlight beta is limited to 15 testers per README; invite comes via their
  Discord. Aaron getting a seat is a precondition, not a given.

## Requirements

- **Pwnagotchi >= 2.9.5.8, jayofelony fork** (README: "Built for Pwnagotchi by
  jayofelony, based on the original project by evilsocket").
  Code enforces it: `MIN_PWNAGOTCHI_VERSION = "2.9.5.8"`; on an older or
  unparseable version the plugin class does not register at all and logs
  `plugin disabled: requires Pwnagotchi >= 2.9.5.8`. Version is read from
  `pwnagotchi.__version__`, else `/etc/pwnagotchi/version`, else
  `/usr/local/share/pwnagotchi/version`.
  Verify the exact installed version on the target image before anything else;
  do not assume a downloaded image is new enough.
- iPhone with the PwnagotchLink TestFlight app (see version matching below).
- Phone and Pwnagotchi on the same trusted LAN for pairing and local use;
  outbound internet on the Pi only if `local_mode = false` features
  (notifications, Live Activities) are wanted.
- A Pwnagotchi web UI reachable by hostname or IP (the app adds the device
  that way). Keep it LAN-only, see Security.

## Plugin file path

- Single file: `pwnagotchlink.py`, copied into the Pwnagotchi **custom plugins
  directory**. README does not give an absolute path, and the code does not
  hardcode one, so read it off the target instead of assuming:
  check `main.custom_plugins` in `/etc/pwnagotchi/config.toml` on the device
  and put the file in exactly that directory.
- Download source per README:
  `https://github.com/tiimjcb/pwnagotchlink-plugin-test/releases/latest/download/pwnagotchlink.py`
  (or a pinned earlier release for version matching). Prefer a pinned release
  tag over `latest` so the installed bytes are known; record tag + sha256.
  The in-app updater verifies a `pwnagotchlink.py.sha256` release asset, so a
  manual install should verify the same checksum before copying.
- Files the plugin itself creates at runtime (know these for backup/rollback):
  - `/etc/pwnagotchi/pwnagotchlink.identity.json` (mode 0600): device_id,
    paired-client auth token, backend token (`backend_auth_token_preprod`),
    backend enrollment private key, pairing metadata.
  - `/etc/pwnagotchi/pwnagotchlink.sync.sqlite3` (mode 0600): handshake sync index.
  - Config backups next to `/etc/pwnagotchi/config.toml`:
    `config.toml.pwnagotchlink.bak` plus `.bak.1` to `.bak.4` (5 total).
  - Handshake sidecars next to captures: `<name>.meta.pwnagotchlink.json`,
    `<name>.gps.pwnagotchlink.json` (it does not overwrite a native
    `<name>.gps.json`).
  - On in-app update: previous plugin kept as `pwnagotchlink.py.bak`.

## config.toml keys (exact, from README + code)

Back up `/etc/pwnagotchi/config.toml` first (README step 3), then add or
update this section in the existing file:

```toml
[main.plugins.pwnagotchlink]
enabled = true
allow_pwnagotchlink_pairing = true
local_mode = false
```

Key-by-key, as the code reads them:

- `enabled = true` — standard Pwnagotchi plugin enable flag.
- `allow_pwnagotchlink_pairing` — the pairing gate. Code reads this key,
  falling back to a legacy `allow_pairing` if absent; default is **false**
  when missing. Use only the long name. Set `true` only for the pairing
  window, then `false` (see Pairing). The plugin logs a loud boot warning
  while it is true. The repo's sample `config.toml` ships it as `false`;
  README's install snippet sets `true` for first pairing. Both are correct
  at different moments, do not leave it true.
- `local_mode` — code checks `local_mode is True` (a real TOML boolean;
  a quoted `"true"` string will not count). `true` disables all outbound
  PwnagotchLink API requests (backend POST/GET helpers short-circuit),
  which also kills notifications and Live Activities. README install uses
  `false` because those features need the test server. Decision for Aaron:
  start with `local_mode = true` for a local-only first pairing test, flip
  to `false` only if he wants notifications/Live Activity. Note local_mode
  does not block the in-app plugin updater's GitHub download.
- Optional, omit unless needed:
  - `handshakes_dir = ""` — override only. Default resolution in code:
    this key, else `bettercap.handshakes` from config, else first existing of
    `/etc/pwnagotchi/handshakes`, `/home/pi/handshakes`, `/root/handshakes`.
    Leave unset so it follows bettercap.
  - `auth_max_skew_seconds` — undocumented in README, present in code,
    default 90, clamped 10 to 900. Leave unset; only touch if signed
    requests fail from clock drift (and fix NTP first).
- Do not hand-edit `config.toml` while the app is saving changes (README);
  the app is a config editor and writes through the plugin with its own
  backups and conflict checks.

## Dependencies

Per README troubleshooting, the plugin's Python environment needs:
**Flask, Flask-WTF, tomlkit, cryptography**. Scapy adds capture metadata.
PiSugar is optional.

From the code, precisely:

- Hard imports at load: `pwnagotchi`, `pwnagotchi.plugins`, `tomlkit`,
  `flask` (`Response, jsonify, send_file, stream_with_context`). Missing
  any of these and the plugin fails to load.
- Lazy imports: `cryptography` (backend enrollment key, sealed config
  transport) and `flask_wtf.csrf` (mutation CSRF). Missing either and
  config saving / secure transport returns `secure_transport_unavailable`
  rather than crashing; pairing mutations also need CSRF.
- Optional: `scapy` (Dot11/RadioTap capture metadata; absence degrades
  metadata, not core function), PiSugar via an already-loaded `pisugarx`
  plugin (battery level; no PiSugar hardware means no battery reporting,
  and the battery backend updates simply do not fire).
- Plan: check imports inside the Pwnagotchi service's own Python environment
  on the target image first (`flask`, `flask_wtf`, `tomlkit`, `cryptography`,
  `scapy`). A current jayofelony image likely already carries most of these.
  Do not pip-install into system Python blindly; if something is missing,
  install into the same environment the service runs, pinned, and record it
  for rollback.

## Pairing steps, then disable pairing

Only when Aaron chooses to go Field (see last section). Order matters:

1. Whitelist first (Home mode warning below) and confirm the unit is in a
   mode that will not attack the home network while pairing at home.
2. Back up `/etc/pwnagotchi/config.toml` off-device (encrypted, see Security).
3. Copy checksum-verified `pwnagotchlink.py` into `main.custom_plugins` dir.
4. Set the config section above with `allow_pwnagotchlink_pairing = true`
   and Aaron's chosen `local_mode`.
5. Restart Pwnagotchi (service restart, not just plugin toggle, so the new
   file and config are picked up cleanly). Check logs for
   `[pwnagotchlink] plugin loaded` and the pairing-mode boot warning, and
   confirm no `plugin disabled: requires Pwnagotchi >= 2.9.5.8` line.
6. On the iPhone, open PwnagotchLink and add the device by hostname or IP
   on the trusted LAN. Pairing is an unsigned `POST /pair` gated by CSRF
   plus the allow flag; it mints a long-lived HMAC auth token, stored in
   the identity file on the Pi and in the app. After pairing, requests are
   HMAC-SHA256 signed (timestamp + nonce + signature headers, 90s skew).
   **A new pairing replaces the previous one** (README and code), so anyone
   who pairs during the window kicks Aaron's phone off.
7. Immediately disable pairing: in the app (README step 5), or set
   `allow_pwnagotchlink_pairing = false` in config.toml and restart
   Pwnagotchi. The app route edits the config file for you; verify the
   file actually shows `false` afterwards, and that the boot warning is
   gone on next restart.
8. If `local_mode = false` and notifications/Live Activity are wanted:
   finish in-app setup, subscribe to Premium inside TestFlight (README:
   test purchases are not charged and do not carry to the App Store
   version), enable iOS notifications, start Live Activity from the
   dashboard. Backend enrollment happens through the app with a short-lived
   code; the Pi pins an EC P-256 enrollment key in the identity file.

## Security

- **Trusted LAN only.** README: "Keep the web interface on a trusted local
  network." The plugin rides the Pwnagotchi web UI; do not port-forward it,
  do not expose it via tunnel/VPN endpoint reachable by others, and do not
  pair on shared/public Wi-Fi. While `allow_pwnagotchlink_pairing = true`,
  anyone who can reach the web UI on that LAN can pair and replace Aaron's
  phone. After pairing, the paired phone can read status, browse/download/
  delete handshakes, edit config (including other plugins), toggle plugins,
  add GPS to captures, and restart/reboot/shutdown the Pi, so the phone and
  its token are effectively admin credentials.
- **Backend data (preprod test server).** With `local_mode = false`, code
  sends to `https://api-preprod.pwnagotch.link`: enrollment (device_id,
  paired client_id, device public key, one-time code), handshake
  notifications (session count, mode, plugin session id, `has_gps` boolean),
  Live Activity heartbeats (session/total counts, mode, missing-wlan flag,
  battery level, phone/receiver GPS **active booleans only**, timestamps),
  battery level changes, and health/hello checks. In the code read, backend
  payloads do **not** include pcap contents, SSIDs/BSSIDs, or GPS
  coordinates; the code comments say only GPS source availability leaves
  the device. Caveats: the app and backend are closed-source, this is a
  preprod/test server with unknown retention, and connection metadata
  (IP, timing, counts, device_id) is still visible to the operator, plus
  Apple push (APNs) for notifications. `local_mode = true` is the only
  setting that keeps the plugin from contacting it at all.
- **Credentials in config and backups.** `config.toml` can contain web UI
  auth, Wi-Fi/plugin API keys and tokens; the plugin masks secret-looking
  keys in the app and seals config transport, but the file on disk and its
  five `config.toml.pwnagotchlink.bak*` backups are plaintext (backups are
  staged mode 0600; the live config keeps its existing mode, check it).
  The identity file holds the pairing token, backend token, and enrollment
  private key. Treat SD-card images, config copies, and support logs as
  secrets: encrypt off-device backups, never paste config/logs/screenshots
  into Discord or email without scrubbing (README support section says the
  same), and rotate web/plugin credentials if a backup leaks.
- **GPS and handshake sensitivity.** Captures (`.pcap`/`.pcapng`), meta and
  GPS sidecars, and `wpa-sec.cracked.potfile` in the handshakes dir map
  where Aaron has been and which networks were captured, with phone GPS
  attached to captures when the app supplies it (accepted up to 90s old,
  50m accuracy). That is location history. Keep the handshakes dir and any
  sync/download off shared storage, decide deliberately whether phone GPS
  tagging is on, and remember deleting a handshake in the app is a real
  delete on the Pi.
- Clock: signed requests tolerate 90s skew and the plugin can sync the Pi
  clock from the phone if NTP is unsynchronized. Keep NTP working so auth
  failures are not misdiagnosed as pairing problems.

## Version matching (app vs plugin)

- README rule: **the first two version numbers must match the app**.
  App `0.1.0` works with plugin `0.1.0-test.1` or `0.1.1-test.2`; pick a
  previous plugin release if the latest does not match the TestFlight build
  Aaron actually has. Record both versions before installing.
- Code-side pairing check is looser (app major >= 0, missing version
  accepted), so the README rule is the real compatibility contract; do not
  rely on pairing succeeding as proof of a supported combination.
- Test builds: `0.1.0-test.2` is newer than `0.1.0-test.1`. Early TestFlight
  builds may skip `-test.N` releases in the in-app updater (README), so
  manual replacement may be needed.

## Update path

- In-app: follow the app prompts. The updater downloads
  `pwnagotchlink.py` plus its `.sha256` from the channel's GitHub repo
  (test repo for preprod), verifies checksum, version/channel/backend
  constants, keeps `pwnagotchlink.py.bak`, swaps the file, and restarts.
  It can also switch channel if the app asks (production vs preprod repos
  and backend hosts are both in the code), so read update prompts before
  accepting; an accidental channel switch points the Pi at the production
  backend with a separate backend token slot.
- Manual: replace only `pwnagotchlink.py` with the compatible,
  checksum-verified download and restart Pwnagotchi. Keep existing config,
  leave pairing disabled (README).
- Before any update: note current plugin version, keep the previous file
  copy off-device, and re-check the app/plugin first-two-numbers rule.

## Rollback / uninstall

Fast rollback (plugin misbehaves, keep Pwnagotchi running):

1. Set `enabled = false` under `[main.plugins.pwnagotchlink]` (or restore
   the pre-install `config.toml` backup) and restart Pwnagotchi.
2. Confirm logs show no pwnagotchlink load and the web UI still works.

Full uninstall:

1. Disable as above, restart, then remove `pwnagotchlink.py` (and
   `pwnagotchlink.py.bak`) from the custom plugins directory.
2. Remove the `[main.plugins.pwnagotchlink]` section from `config.toml`.
3. Delete plugin state: `/etc/pwnagotchi/pwnagotchlink.identity.json`,
   `/etc/pwnagotchi/pwnagotchlink.sync.sqlite3`, and the
   `config.toml.pwnagotchlink.bak*` backups once the restored config is
   verified good. Deleting the identity file revokes the phone pairing and
   backend enrollment locally; also remove the device in the app and, if
   enrolled, forget the backend token in-app first (`backend/forget-token`
   route exists) so the test server association is dropped cleanly.
4. Handshake sidecars (`.meta.pwnagotchlink.json`,
   `.gps.pwnagotchlink.json`) can be deleted with the captures they describe
   or kept; they are inert without the plugin but still location data.
5. If dependencies were added for this plugin, remove only those, only if
   nothing else uses them. Restart and verify clean logs.
6. Version rollback instead of removal: restore the previous
   `pwnagotchlink.py` (`.bak` or off-device copy) with pairing still
   disabled, restart, verify version in logs/status.

## Compatibility: Pi 4B / Ragnar caveats

- Nothing in the repo targets a specific board; it is a Python plugin for
  the jayofelony image. Board model/CPU/RAM are only read for status
  display, and there is a Pi Zero 2 Wi-Fi reset route that is simply
  irrelevant on a Pi 4B. PiSugar battery is optional and absent on a plain
  Pi 4B, so battery/Live Activity battery fields will be empty.
- **Do not co-install on Ragnar.** Aaron's Pi 4B (Ragnar) currently runs the
  Magic Lantern lamp via the matter-lamp container for Alexa. Pwnagotchi is
  a full image that takes over Wi-Fi (monitor mode / bettercap) and the
  network stack; installing it onto Ragnar's running OS, or booting a
  Pwnagotchi card in Ragnar, means the lamp integration is down for the
  duration and home Wi-Fi behavior changes. Plan on a separate device or,
  at minimum, a separate SD card with Ragnar's card pulled and stored, a
  full backup of Ragnar first, and Aaron explicitly accepting lamp downtime.
  Pi 4B power/heat and the onboard Wi-Fi chipset's monitor-mode behavior
  under the jayofelony image should be verified on the bench before any
  field use; a USB Wi-Fi adapter known-good for monitor mode may be needed,
  which is a hardware decision for Aaron, not assumed here.
- Storage: handshake captures plus sync DB and sidecars grow on the card;
  check free space and the image's filesystem-sync settings before field use.

## Home mode warning: whitelist first

Before the unit ever runs in AUTO at home, and before pairing at home:

- Put Aaron's home SSID(s) and any neighbor/landlord networks that must not
  be touched into `main.whitelist` in `config.toml`, and verify the count
  (the plugin status reports `whitelist_count`; config editing in the app
  deliberately cannot edit `main.whitelist`, so this is a file edit).
- Reason: an un-whitelisted Pwnagotchi in AUTO at home will deauth/associate
  against his own network, which can knock the lamp, Alexa devices, and
  everything else off Wi-Fi, and capture handshakes from his own gear.
  Pair and bench-test in manual mode or with the whitelist already in
  place; only switch to AUTO once whitelist + mode are confirmed in the
  live config. This is the single easiest way for this project to cause a
  bad evening at home, so it gates every later step.

## Aaron's physical TestFlight steps (only when he chooses Field)

Nothing here happens until Aaron says go. His hands-on list, in order:

1. Join the PwnagotchLink Discord, request the TestFlight invite (15-tester
   cap), install the app on his iPhone, note the exact app version/build.
2. Decide the host: separate device/SD, not Ragnar's running system; accept
   or decline lamp downtime explicitly if Ragnar hardware is reused.
3. Confirm the Pwnagotchi image version is >= 2.9.5.8 (jayofelony fork) and
   pick the plugin release whose first two numbers match the app.
4. Decide `local_mode` (local-only vs notifications/Live Activity) and
   whether phone GPS tagging of handshakes is on.
5. Whitelist home SSIDs, bench-test in manual mode on the trusted LAN,
   pair, then disable pairing and verify it in config and logs.
6. Only then: field test in AUTO, watching that home network and lamp stay
   up when he returns, and that pairing stayed disabled.

Open decisions for Aaron: TestFlight seat, host hardware vs Ragnar,
`local_mode`, GPS tagging, Premium test subscription, update channel
discipline (stay preprod while on TestFlight).
