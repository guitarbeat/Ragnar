# Pwnagotchi first start plan

Lane C, 2026-12-26. Aaron approved this lane Dec 26, 2026.
This is a plan only. Nothing in it has been run. Pwnagotchi and
bettercap stay off, wlan0 stays a normal home Wi-Fi client, and the
lamp bridge keeps running until Aaron says go on the day.

Read this top to bottom once before starting. The order matters:
adapter first, checks second, pairing window opened on purpose and
closed right after, manual mode for the whole first run, then back
to Home and prove it.

## Where things stand today (Dec 26, verified)

- Pwnagotchi 2.9.5.8 is installed at /opt/pwnagotchi. The service is
  disabled and inactive. Bettercap is inactive. Good, that is the
  resting state.
- Display is set to waveshare35lcd, rotation 0. Fixed, do not touch.
- The manual-mode flag is set, so the first start boots paused in
  MANU instead of hunting. Confirm it again in preflight anyway.
- The PwnagotchLink plugin is installed and its checksum was verified.
  Pairing is off (`allow_pwnagotchlink_pairing = false`) and
  `local_mode = true`, so it makes no outbound calls. That is the
  right resting state.
- There is no wlan1. No USB Wi-Fi adapter is plugged in. This is the
  one hard blocker. The config expects wlan1 for monitor work, and
  the Dec 7 incident in ops history is exactly what happens without
  it: bettercap fails in a loop and the face stalls.
- The home whitelist in the live config does not yet match the real
  SSID. The merge is ready in `whitelist-draft.toml` next to this
  file and the parent applies it with sudo before the first start.
- The lamp is already unreachable at baseline (matter-lamp heartbeat
  fresh, misses climbing, not advertising). That predates any of
  this. Do not blame the first start for it, and do not expect the
  return-to-Home check to fix it. See "Lamp expectation" below.
- The Echo's MAC is still unknown. It is a TODO, not a blocker,
  because the whitelisted SSID and BSSID are what protect the home
  network. Add the Echo MAC later from the router client list.

## Step 1: Adapter

Goal: a second radio so wlan0 never leaves the home network.

1. Plug in a USB Wi-Fi adapter known to support monitor mode.
   Confirmed-working chipsets are listed in `docs/PWNAGOTCHI.md`.
2. Confirm it appears as wlan1 and wlan0 is untouched:

       ip -br link
       iw dev wlan0 link

   Want: wlan1 present, wlan0 still associated to `Wi-Fi, Wi-Not?`
   at 192.168.0.35. If the adapter shows up as something other than
   wlan1, stop. The config `iface` has to match the real name, and
   that is a parent sudo edit, not a guess.
3. Do not put anything in monitor mode by hand. Bettercap and
   monstart do that during the start. Hand-rolled monitor mode is
   how wlan0 gets taken away from the lamp.

Blocker rule: no wlan1, no first start. The alternative, onboard
nexmon on wlan0, takes the home radio and the lamp bridge down with
it and is a separate decision for Aaron, not a fallback to improvise.

## Step 2: Preflight (all read-only except the two parent sudo items)

Run these while still in Home mode. Every one must pass.

1. Home is healthy right now:

       python3 scripts/mode_manager.py status
       python3 scripts/mode_manager.py preflight --to field
       python3 scripts/mode_manager.py snapshot --confirm

   The snapshot is the return ticket. It records the SSID, gateway,
   DNS, and which units were active, so "back to Home" can be
   checked against facts instead of memory. Expect preflight to warn
   that Alexa loses the lamp in Field mode and that the switch
   itself is still a TODO gate in the mode manager. That warning is
   about the manager, not about this plan: the swap path below is
   the Ragnar bridge, which is the supported route on this box.
   Expect it to also flag the lamp already being degraded. Baseline,
   noted above.

2. Apply the whitelist merge (parent, sudo). Exact snippet, backup,
   and verify grep are in `whitelist-draft.toml`. The one-line
   version of the check afterwards:

       sudo grep -n '^whitelist' /etc/pwnagotchi/config.toml

   Want the merged line with the exact SSID `Wi-Fi, Wi-Not?` first.
   Also confirm no conf.d drop-in overrides it (Step 0 in that file).

3. Check the web UI password without ever printing it (parent, sudo).
   The web UI on port 8080 is how the phone pairs and how Return to
   Ragnar is reached, so its login has to be real before it ever
   listens. Defaults are dangerous here: `defaults.toml` ships
   `auth = false` with username and password both `changeme`, and
   the Ragnar bridge example uses `ragnar`. If the live config never
   overrode those, the UI is either open to the whole LAN or behind
   a password printed in two public repos.

   This checks the effective config in load order (defaults, then
   config.toml, then conf.d drop-ins, later wins) and prints only
   presence, length, and whether the value is a known default:

       sudo python3 - <<'PY'
import glob, os, tomllib

# Effective config order (pwnagotchi/utils.py load_config):
# defaults.toml <- /etc/pwnagotchi/config.toml <- conf.d/*.toml drop-ins.
# Later files win key by key. This prints presence/length/default-flags
# only. It never prints a username or password value.
DEFAULTS = {"changeme", "ragnar"}  # defaults.toml + Ragnar bridge example
sources = [("/opt/pwnagotchi/pwnagotchi/defaults.toml", "defaults"),
           ("/etc/pwnagotchi/config.toml", "config")]
confd = "/etc/pwnagotchi/conf.d"
if os.path.isdir(confd):
    sources += [(p, "conf.d/" + os.path.basename(p))
                for p in sorted(glob.glob(confd + "/*.toml"))]

web, origin = {}, {}
for path, label in sources:
    try:
        with open(path, "rb") as f:
            cfg = tomllib.load(f)
    except FileNotFoundError:
        print(f"{label}: missing"); continue
    for k, v in cfg.get("ui", {}).get("web", {}).items():
        web[k] = v; origin[k] = label

def report(key):
    v = web.get(key)
    if v is None:
        print(f"{key}: ABSENT")
    elif key == "address":
        print(f"{key}: {v!r} from={origin[key]}")
    elif isinstance(v, str):
        print(f"{key}: present len={len(v)} is_known_default={v in DEFAULTS} from={origin[key]}")
    else:
        print(f"{key}: {v!r} from={origin[key]}")

for k in ("enabled", "auth", "address", "port"):
    report(k)
report("username")
report("password")
print("VERDICT:", "OK" if web.get("auth") is True
      and isinstance(web.get("password"), str)
      and len(web["password"]) >= 12
      and web["password"] not in DEFAULTS
      and web.get("username") not in (None, "", "changeme")
      else "FIX BEFORE FIRST START")
       PY

   Good output looks like this (values redacted here on purpose,
   lengths will differ):

       enabled: True from=config
       auth: True from=config
       address: '0.0.0.0' from=config
       port: 8080 from=config
       username: present len=<n> is_known_default=False from=config
       password: present len=<12 or more> is_known_default=False from=config
       VERDICT: OK

   Bad output, any of these, means fix before first start:

       auth: False from=defaults          <- UI open to the LAN, no login at all
       password: present len=8 is_known_default=True from=defaults
       password: present len=6 is_known_default=True from=config
       username: present len=8 is_known_default=True from=defaults
       VERDICT: FIX BEFORE FIRST START

   `from=defaults` on auth, username, or password means the live
   config never set it. `from=conf.d/...` means a drop-in is
   overriding config.toml, so editing config.toml alone will not
   change the effective value. Fix is a parent sudo edit setting
   `auth = true` and a real username and password under `[ui.web]`,
   then re-run the check until it says OK. Keep the password itself
   out of chat, tickets, and this repo.

4. Confirm the resting config values (parent, sudo, grep only):

       sudo grep -n 'allow_pwnagotchlink_pairing\|local_mode\|waveshare35lcd\|rotation' /etc/pwnagotchi/config.toml
       sudo ls -l /etc/pwnagotchi/.ragnar-manual-mode

   Want: pairing false, local_mode true, display waveshare35lcd
   rotation 0, and the manual-mode flag file present. If the flag
   is missing, set Start in Manual mode in the Ragnar dashboard
   (Config, Pwnagotchi Bridge, Swap Control) before going further.
   First start in AUTO at home is the one outcome this plan exists
   to prevent, whitelist or not.

5. Phone ready: PwnagotchLink app installed, version noted, first
   two version numbers matching the plugin (see
   `PWNAGOTCHLINK_INSTALL_PLAN.md`). Phone on the home Wi-Fi, same
   LAN as the Pi. No pairing on guest or public Wi-Fi, ever.

## Step 3: Open the pairing session (parent, sudo, timed)

Pairing is off right now. It goes on for minutes, not for the day.
While it is on, anyone who can reach the web UI on the LAN can pair
and replace Aaron's phone, so this step happens only when Aaron is
sitting there with the phone in hand, ready to do Step 5 right away.

1. Parent flips one key in `/etc/pwnagotchi/config.toml`, with a
   backup first (same pattern as the whitelist snippet):

       [main.plugins.pwnagotchlink]
       allow_pwnagotchlink_pairing = true

   Leave `local_mode = true`. First pairing is local only. Turning
   on notifications and Live Activities is a later, separate choice.
2. Start a mental timer. If pairing has not happened within about
   15 minutes, flip it back to false and stop. An open pairing
   window forgotten overnight is the failure mode.

## Step 4: Manual start

1. Switch using the Ragnar bridge, not by starting services by hand:
   Ragnar dashboard, Config tab, Pwnagotchi Bridge, Switch to
   Pwnagotchi. Internally that stops Ragnar, then starts bettercap,
   pwnagotchi, and the swap-button listener. The dashboard on
   port 8000 going away is expected. That is the swap working.
2. Watch the face and the web UI at `http://192.168.0.35:8080`.
   Log in with the web credentials checked in preflight.
3. Confirm MANU, not AUTO. The face and UI should show manual mode.
   If it comes up in AUTO, switch back to Ragnar immediately
   (Step 7) and find out why the flag did not hold before trying
   again. Do not let it hunt at home on the first run.
4. Confirm the plugin loaded and the pairing warning is showing in
   the log. That warning is expected during this window only.
   If the log says the plugin is disabled for version reasons, stop
   and return to Home. Version was verified, so that would mean
   something changed since Dec 26.
5. Sanity: home Wi-Fi still up for everything else, wlan0 still
   associated, only wlan1 is doing monitor work. If the home
   network drops, return to Home first and debug second.

## Step 5: Pair

1. In the PwnagotchLink app, add the device by its LAN address,
   192.168.0.35. Pair while the window from Step 3 is open.
2. Confirm in the app that the device shows paired and status loads:
   mode MANU, whitelist count matching the merged list (6 entries).
   The count is a real check that the merged whitelist is the one
   the running config loaded.
3. Remember a new pairing replaces the old one. If the app later
   shows a different paired client, treat that as an incident, not
   a glitch.

## Step 6: Pairing off, immediately

Do this as soon as pairing succeeds. Not after exploring the app.

1. Turn pairing off in the app, or parent sets
   `allow_pwnagotchlink_pairing = false` in config.toml and restarts
   pwnagotchi. The app route edits the config for you, so either
   way verify the file itself:

       sudo grep -n 'allow_pwnagotchlink_pairing' /etc/pwnagotchi/config.toml

   Want `false`. Then confirm the pairing boot warning is gone on
   the next restart.
2. Stay in MANU. The first start ends here. Switching to AUTO, at
   home or anywhere, is a new decision on a new day, after the
   return-to-Home check below has passed once end to end.

## Step 7: Return to Home and verify

1. Return through the bridge: open
   `http://192.168.0.35:8080/plugins/ragnar_return` and choose
   Return to Ragnar. It stops pwnagotchi and bettercap, starts
   Ragnar, and redirects the browser to port 8000. The hardware
   button path also works, but the web path proves the portal
   round trip.
2. Verify against the snapshot, not vibes:

       python3 scripts/mode_manager.py restore --dry-run
       ip -br addr show wlan0
       iw dev wlan0 link
       systemctl is-active ragnar.service matter-lamp.service bluetooth.service
       systemctl is-active pwnagotchi.service bettercap.service

   Want: wlan0 managed and associated to `Wi-Fi, Wi-Not?` with
   192.168.0.35 and the default route via 192.168.0.1, Ragnar
   dashboard answering on port 8000, matter-lamp and bluetooth
   active, pwnagotchi and bettercap inactive, no monitor interface
   left behind. The restore dry-run prints each check by name.
   A failing check means not home yet, whatever the face shows.
3. Only after that passes, the Alexa check: ask Alexa to toggle
   the lamp. See the expectation below before judging the result.

## Lamp expectation

The lamp was already unreachable before any of this, with the
bridge heartbeat fresh and misses climbing. So:

- During the Pwnagotchi run, Alexa control of the lamp is not
  expected to work reliably, and if wlan0 were ever taken over it
  would not work at all. With the adapter plan, wlan0 and Bluetooth
  stay up, so the bridge keeps trying exactly as it does today.
- After returning Home, "lamp still not responding to Alexa" is
  the baseline, not proof the return failed. Judge the return by
  the Step 7 checks: network, units, dashboard. Judge the lamp by
  whether its miss count is back to its usual baseline behaviour,
  not by whether it suddenly works.
- If the lamp does answer after the return, great, note it. It
  would be new information about the baseline, not something this
  plan promised.

## Blockers (stop, do not improvise around these)

- No wlan1 adapter, or it enumerates under another name.
- Whitelist merge not applied, or a conf.d drop-in overrides it.
- Web auth check does not say OK.
- Manual-mode flag missing, or the first start comes up in AUTO.
- Pairing window open with nobody pairing. Close it.
- Home network drops during the run. Return Home first.
- Plugin log shows a version disable, or the app and plugin
  versions do not match on the first two numbers.
- Anything needs a password typed into chat or a doc. It does not
  get typed. Parent handles secrets on the box.

## Rollback

- Fastest: Return to Ragnar from the :8080 portal (Step 7). That is
  the designed exit and it cleans up the monitor interface.
- If the portal is unreachable: parent stops pwnagotchi and
  bettercap and starts ragnar.service with sudo, in that order,
  then runs the Step 7 verification. The Dec 7 incident was
  recovered this way in about a minute.
- Config rollback: every parent edit in this plan makes a
  timestamped backup first. Restore the named backup, verify with
  grep, and only then restart anything.
- Pairing rollback: set `allow_pwnagotchlink_pairing = false`.
  To fully revoke a pairing, the plugin identity file under
  /etc/pwnagotchi is deleted by the parent and the device removed
  in the app, per `PWNAGOTCHLINK_INSTALL_PLAN.md`. That is a
  deliberate act, not a troubleshooting step.
- Nothing in this plan deletes captures, handshakes, or plugin
  state. If a first run creates any, they stay until Aaron decides.

## What done looks like

Adapter in as wlan1, whitelist merged and verified, web auth OK,
pairing opened and closed inside one sitting, first start in MANU,
phone paired, pairing verified false in the file, back in Home with
the snapshot checks green and the lamp at its known baseline. Then
stop. AUTO and Field are the next conversation, with this run's
notes in hand.
