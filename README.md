# OpenCreator Power Manager

A standalone OpenCreator plugin that switches and automates **any number of power devices** (smart plugs, relays, strips, hosts) from one web page, with safe automatic OFF after printing, **triggers** (macro called / printer event → action on a device) and per-device energy and cost tracking.

> **Disclaimer**
>
> This plugin is provided "as is", without warranty of any kind, express or implied. Whoever installs or uses it does so entirely at
> their own risk and under their own full responsibility. To the maximum extent permitted by law, the author accepts no
> liability of any kind for any damage, loss or injury, direct or indirect, to the printer, to prints, to property, to data or
> to people, arising from installing it, using it or not being able to use it. By installing it you accept these terms.

**It adds nothing to Moonraker**: no `[power]` sections, no `moonraker.conf` edits, no "Power" entry in the Mainsail top bar. It talks to Moonraker only through its HTTP API. The only integration is the OpenCreator entry in the left Mainsail menu.

- Settings page: `http://<printer IP>:8890/`
- Runs on the SOC. With the optional SBC (Tunneled mode) it reads the SBC's Moonraker automatically.
- Everything is local (LAN only). The only cloud service is SmartThings, and only if you add it.

---

## Native core (v1.5)

The resident service is a native C binary (`scripts/oc-power-manager`): web UI, printer
monitoring, automation and macro/event triggers. Python is started **only on demand**
(`app/pm_helper.py`, one-shot) to talk to the device protocols (Tasmota, Shelly, MQTT, Kasa ...)
and to edit the Klipper macros for the triggers, then exits. `app/power_manager.py` stays in the
plugin: the helper uses it, and `uninstall.sh` runs its `--remove-config` cleanup.

Build on the Ubuntu VM with the Creator 5 toolchain:

    make CROSS_COMPILE=/path/to/mips-xburst2-linux-gnu-

## 1. How it works

1. You add **devices**. Each one has a protocol (how to talk to it), its own settings, its own automation and its own OFF protection.
2. A background worker polls Moonraker (print state, hotend/bed temperatures) and applies each device's automation.
3. **Triggers** run an ON/OFF on a device when a macro is called or when the printer changes state.
4. Whatever the source (button, automation, trigger), an **OFF** always passes the same safety check.

Settings are saved in `/usr/data/opencreator/opencreator_power_manager_data` (devices, triggers, energy history). Secrets (tokens, passwords) are stored there and are never sent back to the web page (shown as `********`).

---

## 2. Supported devices and protocols

| Protocol | What it controls | Notes |
|---|---|---|
| Tasmota | Tasmota plugs/relays | HTTP, optional user/password |
| Shelly | Gen1 and Gen2/Gen3 | HTTP (also "Shelly HTTP" for custom URLs) |
| ESPHome | ESPHome switches | web_server REST |
| Home Assistant | any switch/light/... entity | REST + long-lived token |
| MQTT | anything on a broker | built-in client, MQTT 3.1.1, **no TLS**; command/state topics and payloads are yours |
| **Zigbee2MQTT** | Zigbee plugs | via the MQTT broker, topic `<base>/<name>/set` with `{"state":"ON"}` |
| **openHAB** | any item | REST, optional token or user/password |
| **Domoticz** | any switch (idx) | JSON API, optional user/password |
| **ioBroker** | any state | `simple-api` adapter |
| **Sonoff DIY** | Sonoff in DIY mode | local HTTP (port 8081), no cloud |
| TP-Link Kasa | HS1xx/HS3xx | legacy local protocol (older firmware only) |
| Philips Hue | light or group | bridge API v1, application key |
| Samsung SmartThings | any device | **cloud API** (token); the only cloud protocol |
| HomeSeer, Loxone | by reference/output | untested |
| WLED | a WLED controller | on/off through its JSON API |
| HTTP / webhook | anything with URLs | your own ON, OFF and status URLs |
| **Klipper macros** | whatever your macros do | pick the ON and OFF macro from the list read from Klipper (e.g. the macros that already switch your ESPHome plug); optional status object |
| **Klipper object** | `output_pin`, `fan_generic` | e.g. a relay on an MCU pin (SET_PIN / SET_FAN_SPEED) |
| **Existing Moonraker power device** | GPIO / RF / USB hub | only if *you* already defined it in `moonraker.conf`; the plugin just switches it by name, with its own protection. It never creates one |
| **Wake-on-LAN** | PC, NAS, SBC | **ON only** (magic packet); optional status check (host + TCP port) |
| **Shut down host** | the SBC or another LAN host | **OFF only**: clean `/machine/shutdown` through that host's Moonraker. Refused while that host is printing and never aimed at this printer. Typical combo: shut down the SBC, then cut its plug |

Only LAN addresses are accepted (plus the fixed SmartThings host). "Test" reads the real state of the device before you save the automation.

---

## 3. Devices page

For each device:

- **Enabled**, label, protocol and its fields (macro fields are drop-down lists filled from Klipper).
- **Automation mode**: manual · ON at print start · OFF after print · both.
- **At startup**: none / ON / OFF. Careful: OFF on the plug that powers the printer itself switches it off after every boot.
- **Print start**: action and optional hotend/bed thresholds to wait for.
- **After print**: action, delay, hotend threshold (and bed, if "use bed" is on). OFF happens only once everything is cooler than the thresholds (default 50 °C).
- **Protect OFF**, hotend/bed thresholds, "use bed".
- **Energy** (optional): see section 6.
- Manual **ON / OFF / Refresh** buttons.

All ON actions run before any OFF action. A failed automatic OFF is retried with a growing delay (up to 5 minutes).

---

## 4. Triggers (inside each device card, under the print/cooldown settings)

A trigger runs **ON or OFF on a saved device**, with an optional delay, when:

**A macro is called** (e.g. macro `PIPPO` → turn on WLED)
Klipper/Moonraker have no "macro called" event, so the plugin does this:
1. It adds one line to the macro's `gcode:` block, in the `.cfg` files of the SOC **and of the SBC if present**:
   ```
   {action_respond_info("OCPM:<device_id>:ON")}      (or :OFF)
   ```
   at the start or at the end of the macro, as you choose. The line only prints a console note.
2. It watches the console; when it sees the line, it runs the action on that device.
3. Several lines in one macro are fine (e.g. `wled:ON` and `esphome:OFF`).
4. The line is removed when you delete the trigger, disable it, delete the device, and on uninstall.
5. After each change Klipper is restarted (waiting for the end of the print if one is running). If Klipper does not come back, the change is undone. A `.ocpm.bak` backup stays next to every edited file.
6. Macros with G-code on the `gcode:` line itself are refused (move it to the next line). Only macros in your `.cfg` files can be edited.
7. A line works only if an enabled trigger exists for that device and action.

**A printer event happens**: print started, paused, resumed, cancelled, complete, error · homing complete (X, Y, Z) · Klipper error/shutdown · printer idle.

The page shows the result of the last macro update and, per trigger, the last time it ran.

---

## 5. OFF safety

With **Protect OFF** (default), any OFF is refused when:
- Moonraker is unreachable;
- the print state is printing, paused or unknown;
- a detected hotend (or the bed, if enabled) is above its threshold or has a target set.

The check is done on the saved settings, so it cannot be bypassed from the web API (cross-origin and non-JSON requests are rejected). Limit: it cannot stop commands that do not go through this plugin (console, other plugins, the plug's own app).

---

## 6. Energy

Each device can read its own cumulative meter (HTTP) or a Moonraker sensor. The meter is read only at print start and print end; kWh and cost (your price per kWh and currency) are stored per device.

---

## 7. SOC / SBC

- SOC mode: talks to Moonraker at `127.0.0.1:7125`.
- Tunneled mode: talks to the SBC's Moonraker (address from OpenCreator's link, else `remote_host` in `api-server.json`, resolved when needed, so the service starts even if the SBC is offline).
- Macro triggers edit the config on both, when both are reachable.

---

### Printer or SBC?

There is a version for the SBC too, [oc-tunneled-power-manager](https://github.com/pappicio/oc-tunneled-power-manager), and one is
enough. If an SBC is found, the installer asks **here or on the SBC**. On the SBC it can also switch the plug of the printer **on**
again, but it cannot shut down the SBC itself. If the other one is already installed the installer stops, after copying its devices,
triggers and energy history if there are none here. Passwords and tokens are not copied: the installer lists the devices.

## 8. Install / uninstall

- Install with the OpenCreator plugin manager (`oc-plugin install <repo url>`), then open the settings page on port 8890.
- Uninstall removes the menu entry and the trigger lines from your macros (SOC and SBC, with Klipper restart when idle), plus the old marker block that versions before 1.2 wrote into `moonraker.conf` (with backup). Settings, triggers and history stay in the data folder: the lines are back in the macros at the next installation.

---

## 9. Honest limits

- Tested with simulated devices and a simulated Moonraker, not on every real device. HomeSeer and Loxone are untested.
- Kasa: older firmware only. MQTT: no TLS.
- GPIO / RF / USB-hub: only through an existing Moonraker power device you defined yourself.
- Wake-on-LAN can only turn ON; "Shut down host" can only turn OFF.

## 10. Tests

`python3 tests/test_power.py` (20 tests: protocols, OFF protection, secrets, triggers with macro editing).

## On the touchscreen

With [HappyScreen](https://opencreatorcfw.github.io/happyscreen/) 0.8.0 or newer the printer's touchscreen can have a **Power Manager**
page. Turn on **Add to HappyScreen** in the settings page and tick the devices to show; both are saved at once. It is off until you
want it. On the screen: **Settings**, **HappyPlugins**, or hold a widget on the home screen and add **Power**.

- Turning a device **off takes two taps**. The protections are the same as here: not during a print, not with a hot nozzle, and the
  screen says why.
- Only the ticked devices can be switched from there. Their state is asked only while the page is open.
- The choice is kept on the printer, so it is the same for this plugin and for oc-tunneled-power-manager.
- The page talks with this plugin through Moonraker, never through Klipper. The API Server of the printer (1.24.11 or newer) puts it
  there and takes it away.

## What it installs or checks

The OpenCreator plugins work together, so installing or updating any of them checks that these are present on both
machines, and installs the missing ones:

| Machine | Plugin | What it is for |
|---|---|---|
| Creator 5 (SoC) | [api-server](https://github.com/pappicio/api-server) | dashboard of the Creator, SoC / tunneled switch, sync with the SBC |
| SBC | [oc-plugin manager for SBC](https://github.com/pappicio/oc-plugin-manager-for-SBC-) | `oc-plugin` on the SBC: installs and starts its plugins |
| SBC | [oc-tunneled-mode-monitor](https://github.com/pappicio/oc-tunneled-mode-monitor) | dashboard of the SBC, SoC / tunneled switch, sync with the Creator |

The two machines find each other with OpenCreator's own link ([oc-plugin link](https://opencreatorcfw.github.io/cfw/rpi-klipper/link/)): mDNS is not needed any more. The plugins opencreator-mdns and oc-tunneled-mdns are removed when all the plugins on both machines are up to date.

For itself, this plugin also installs or checks:

- its settings file and the Mainsail menu entry

- **At install** it asks if an SBC is connected. If yes, it asks IP address (suggested when the two are linked), user `[pi]`,
  SSH port `[22]` and password. Without an SBC, only the Creator side is installed.
- What is already there is updated only when its repository has a newer version; its settings stay. The password goes to `ssh` only and is not stored.
- **An update** asks for the other machine only if something is missing there or too old.
- If the other machine is off or the password is wrong, this plugin is installed all the same.
- During a print nothing of this is installed. To run the check later, from the plugin folder: `sh scripts/oc-peer.sh`
- **Uninstalling** removes only this plugin, never the ones in the table.
