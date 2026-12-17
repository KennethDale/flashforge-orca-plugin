# FlashForge Adventurer 5M: OrcaSlicer device page

OrcaSlicer's **Device** tab stays blank for FlashForge printers. This plugin (OrcaSlicer 2.5 or newer)
fills it in. The page gives you:

- progress, time left, finish time, layer, and the file name
- the print's thumbnail, toolhead speed and the job's filament estimate
- nozzle and bed temperatures with a 30-minute chart, the part fan, and the chamber on printers that have
  a chamber sensor (the 5M Pro; the 5M has none)
- printer details: filament type, nozzle size, Z offset, free storage, firmware, and lifetime print time
  and filament
- the printer's camera
- pause, resume, cancel (click twice to confirm) and the light
- a notification in OrcaSlicer when a print finishes, is cancelled, fails or pauses
- a history of prints, kept in the plugin's own folder

![The Device tab in OrcaSlicer](docs/orca-device-tab.png)

The plugin talks to the printer directly on your LAN. It doesn't need the [web app](https://github.com/KennethDale/flashforge-web-monitor), a server or a
login. Sending prints still goes through OrcaSlicer's built-in FlashForge print host, as before.

## Install

Download `flashforge_tab.py` from the [latest release](https://github.com/KennethDale/flashforge-orca-plugin/releases/latest)
and install it with the **Install plugin** button in **File → Plugins**. Or build it yourself:

```sh
git clone https://github.com/KennethDale/flashforge-orca-plugin.git && cd flashforge-orca-plugin
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python build.py --install
```

The build embeds the latest `main` of [flashforge-core](https://github.com/KennethDale/flashforge-core).

Then restart OrcaSlicer, open **File → Plugins**, and enable **FlashForge Adventurer 5M**
and its one capability, **Adventurer 5M device page** (expand the plugin's row to see it).

![File → Plugins: FlashForge Adventurer 5M activated, with its Adventurer 5M device page capability](docs/orca-plugins-window.png)

The plugin adds no tab of its own. It runs in
the background and serves the page the Device tab shows. **Run** on the capability shows its status.
You can also run `python build.py` without `--install` and use the **Install plugin** button in the Plugins window on
`dist/flashforge-adventurer-5m/flashforge_tab.py`.

On first load, OrcaSlicer asks once for the plugin's permissions; answer **Yes**. These cover
creating a thread, the local page on port 18898, discovery, and the printer's ports. It also installs
the one dependency, `httpx`. Later, OrcaSlicer may ask about other network targets, for example
after you choose a different printer. While a prompt is open the first attempt is refused, and the
plugin keeps retrying until you answer.

### Show it in the Device tab

The Device tab shows the web page named in the printer preset's `print_host_webui` setting. The
plugin serves its page at `http://127.0.0.1:18898/`. OrcaSlicer has no field for this setting on
FlashForge printers, so add it to your user printer preset's JSON file (with OrcaSlicer closed):

```
~/Library/Application Support/OrcaSlicer/user/<id>/machine/<your printer preset>.json    (macOS)
%APPDATA%\OrcaSlicer\user\<id>\machine\<your printer preset>.json                        (Windows)
```

```json
"print_host_webui": "http://127.0.0.1:18898/",
```

Reopen OrcaSlicer and select that printer preset; its Device tab now shows the page. You can also
open the address in a browser on the same computer.

## Set up

1. On the printer, turn on **LAN-only mode** (Settings → Network) and note the **CheckCode**.
2. Open the Device tab. Until the code is set, the warning bar at the top
   has a **CheckCode** box: type it in and click **Save**.
3. You don't need to enter the IP address. The plugin uses the selected FlashForge printer preset's
   address (Printer settings → Connection). Without one, it finds the printer on the network:
   printers answer a UDP broadcast with their name, serial number and firmware. If it finds
   several, choose one under **⚙ Settings → Find printers on the network**. Choosing one also
   records its serial number, so the plugin finds that printer again if its address changes. You
   can still type an address under Settings.

![The Settings panel: printer address, CheckCode, serial number, camera and notifications](docs/orca-device-settings.png)

Without the CheckCode the page is a read-only monitor with basic readings.

The page saves its settings to `settings.json` in the plugin's data folder
(`orca_plugins/plugin_data/<plugin>/`), readable only by you. Those values override the JSON under
**Plugins → FlashForge Adventurer 5M → Config** (capability *Adventurer 5M device page*), which also
holds the less common settings:

| Key | Default | Meaning |
|---|---|---|
| `host` | empty | Printer IP. Empty: the selected FlashForge printer preset's IP, else the printer found on the network |
| `check_code` | empty | Enables controls and detailed status |
| `serial` | empty | Read from the printer if empty. With several printers, picks which one discovery uses |
| `camera` | `true` | Show the camera |
| `notifications` | `true` | OrcaSlicer notifications when a print ends or pauses |
| `poll_active` / `poll_idle` | `2` / `5` | Seconds between polls |
| `tcp_port`, `api_port`, `camera_port` | `8899`, `8898`, `8080` | Only if you changed them |
| `web_port` | `18898` | Port of the local page for the Device tab |

## Updates

Every change to the plugin, and every new flashforge-core commit (checked daily), is built by CI and
published as a [release](https://github.com/KennethDale/flashforge-orca-plugin/releases). Its tag is
the build id, for example `v0.6.0-3020b4c-core.1932686`: the plugin version, the plugin commit, and
the core commit.

- The plugin checks for a new release when OrcaSlicer starts, and then once a day. When one is out,
  the Device page shows **Update available** and OrcaSlicer shows a notification. Nothing installs
  without a click.
- To update, open **⚙ Settings → Plugin version** and click **Update**. Or, in **File → Plugins**,
  click **Run** on *Adventurer 5M device page*: it checks, shows the release notes, and asks before
  installing.
- Restart OrcaSlicer to run the new version.

The update downloads only from GitHub over HTTPS. It checks the file against the checksum GitHub
publishes, and checks that it carries the expected build id and compiles before replacing the plugin
file. The previous build is kept as `flashforge_tab.previous.py` in the plugin's data folder.

The first check asks OrcaSlicer's permission to reach GitHub. A copy you built yourself with
`build.py` offers any newer release. A development copy (run from the source checkout) can't update
itself.

To build a newer core yourself instead:

```sh
git pull
pip install --upgrade --force-reinstall --no-deps -r requirements-dev.txt
python build.py --install
```

## Notes

- The local page listens on 127.0.0.1 only. It refuses requests whose `Host` isn't localhost, and
  messages without its own header. This blocks DNS rebinding and cross-site posts from web pages.
- The printer serves its camera to one viewer at a time. The page only opens the stream while it's
  visible. If the [web app](https://github.com/KennethDale/flashforge-web-monitor) or another viewer already has the stream, the page shows "Camera not
  available" and retries.
- Errors from the plugin go to OrcaSlicer's `log/python_*.log` in its data folder. Permission
  prompts and refusals are logged as `[AUDIT ...]` lines in `log/debug_*.log`.

## Troubleshooting

- **The Device tab is blank.** Open **Plugins**, select the plugin, and click **Run** on
  *Adventurer 5M device page*. If it says the plugin isn't running, enable the plugin and that
  capability. If the page isn't available yet, OrcaSlicer is probably waiting on a permission
  prompt: answer **Yes** and the page opens within a few seconds. Also check that the selected
  printer preset has `print_host_webui` set (see above).
- **"The printer refused the serial number or CheckCode".** Enter the CheckCode from the printer's
  screen in the warning bar. If it's right, check that the printer is in LAN-only mode.
- **"No printer found on the network".** The printer must be on and on the same network. Some
  networks block broadcasts between Wi-Fi and wired devices; enter the IP address under ⚙ Settings.

## How it's built

`flashforge_tab.py` is the plugin, and `page.html` is the page. It reuses the printer client from
[flashforge-core](https://github.com/KennethDale/flashforge-core) (`printer`, `monitor`, `store` and `discovery`) unchanged. OrcaSlicer loads a single `.py` file, so
`build.py` embeds those modules and the page into one file and registers them as the
`flashforge_core` package at import time.

One background thread with its own asyncio loop does all the work: polling the printer, serving the
local page, and reading and writing the settings and history. OrcaSlicer 2.5.4 audits that thread
too. Before any network access, the plugin declares the targets it knows of through
`orca.request_permissions` and retries what a pending prompt refused.

The plugin registers a single capability, a script named **Adventurer 5M device page**, because a
plugin needs at least one capability to load. Loading the plugin starts the service, and **Run**
in the Plugins window shows its status: the page address, which printer it uses, and whether the
CheckCode is set.

The page talks to the plugin through a small `window.orca` bridge, which the server adds to the page
it serves. The bridge uses `fetch` and an `EventSource` stream.

Tests: `pytest` runs `tests/test_orca_plugin.py`, which runs the plugin against a fake `orca` module and the simulator.
It covers discovery, controls, the CheckCode, the local page over HTTP (including the localhost
checks and retries) and the built single file.
