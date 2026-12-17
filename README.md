# OrcaSlicer plugin: Adventurer 5M tab

Adds an **Adventurer 5M** tab to OrcaSlicer (2.5 or newer), next to Prepare, Preview and Device.
OrcaSlicer's own Device tab stays blank for FlashForge printers. This tab gives you:

- progress, time left, finish time, layer, and the file name
- nozzle, bed and chamber temperatures, with a 30-minute chart
- the printer's camera
- pause, resume, cancel (click twice to confirm) and the light
- a notification in OrcaSlicer when a print finishes, is cancelled, fails or pauses
- a history of prints, kept in the plugin's own folder

The plugin talks to the printer directly on your LAN. It doesn't need the web app, a server or
a login. Sending prints still goes through OrcaSlicer's built-in FlashForge print host, as before.

## Install

```sh
python plugins/orca/build.py --install
```

Then restart OrcaSlicer. You can also build without `--install` and use **Plugins → Install local
plugin** on `dist/flashforge-adventurer-5m/flashforge_tab.py`.

On first load, OrcaSlicer asks to let the plugin create a thread; answer **Yes**. It also installs
the one dependency, `httpx`.

## Set up

1. On the printer, turn on **LAN-only mode** (Settings → Network) and note the **CheckCode**.
2. Open the **Adventurer 5M** tab and click **⚙ Settings**.
3. Enter the CheckCode.
4. Leave the IP address empty to use the one in the selected FlashForge printer preset
   (Printer settings → Connection), or enter it here.

Without the CheckCode the tab is a read-only monitor with basic readings.

The settings are stored in OrcaSlicer's plugin configuration. You can also edit them as JSON under
**Plugins → FlashForge Adventurer 5M → Config**.

| Key | Default | Meaning |
|---|---|---|
| `host` | empty | Printer IP. Empty: use the selected FlashForge printer preset's IP |
| `check_code` | empty | Enables controls and detailed status |
| `serial` | empty | Read from the printer if empty |
| `camera` | `true` | Show the camera |
| `notifications` | `true` | OrcaSlicer notifications when a print ends or pauses |
| `poll_active` / `poll_idle` | `2` / `5` | Seconds between polls |
| `tcp_port`, `api_port`, `camera_port` | `8899`, `8898`, `8080` | Only if you changed them |

## Notes

- The printer serves its camera to one viewer at a time. The tab only opens the stream while it's
  visible. If the web app or another viewer already has the stream, the tab shows "Camera not
  available" and retries.
- Errors from the plugin go to OrcaSlicer's `log/python_*.log` in its data folder.

## How it's built

`flashforge_tab.py` is the plugin, and `page.html` is the tab. It reuses the web app's
`printer.py`, `monitor.py` and `store.py` unchanged. OrcaSlicer loads a single `.py` file, so
`build.py` embeds those modules and the page into one file and registers them as the
`flashforge_monitor` package at import time.

All printer traffic runs on one background thread with its own asyncio loop. OrcaSlicer prompts for
network access made from plugin callbacks, but not for work on a thread the plugin started. So the
plugin asks only for thread permission, and buttons are forwarded to that thread.

Tests: `tests/test_orca_plugin.py` runs the plugin against a fake `orca` module and the simulator,
including the built single file.
