# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27"]
#
# [tool.orcaslicer.plugin]
# name = "FlashForge Adventurer 5M"
# description = "Adds an Adventurer 5M tab: live status, temperatures, camera, pause/resume/cancel and light, with notifications when a print ends. Talks to the printer directly on your LAN. From github.com/KennethDale/flashforge-monitor."
# author = "Kenneth Dale"
# version = "0.1.0"
# ///
# pyright: reportAttributeAccessIssue=false
# (the ``orca`` module only exists inside OrcaSlicer, so its attributes are unknown to the checker)
"""OrcaSlicer plugin: a device tab for the FlashForge Adventurer 5M.

The printer client and job tracking are flashforge-monitor's own ``printer``, ``monitor`` and
``store`` modules. In the installable file (built by ``plugins/orca/build.py``) they are embedded
above this code; in a source checkout they are imported from the package.

All printer traffic runs on one background thread with its own asyncio loop. OrcaSlicer's audit
hook prompts for network access made from plugin callbacks, but not for work done on a thread the
plugin started, so the plugin only needs the one "create a thread" permission.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any

import orca  # pyright: ignore[reportMissingImports]  # provided by OrcaSlicer

from flashforge_monitor.monitor import Monitor
from flashforge_monitor.printer import Printer, PrinterError, PrinterRejected
from flashforge_monitor.store import Store

DEFAULTS: dict[str, Any] = {
    "host": "",  # empty: use the IP address of the selected FlashForge printer preset
    "check_code": "",
    "serial": "",  # empty: read from the printer
    "name": "Adventurer 5M",
    "camera": True,
    "notifications": True,
    "poll_active": 2.0,
    "poll_idle": 5.0,
    "tcp_port": 8899,
    "api_port": 8898,
    "camera_port": 8080,
}
NOTIFY = {
    "finished": "Print finished",
    "cancelled": "Print cancelled",
    "error": "Print failed",
    "paused": "Print paused",
}


def _page() -> str:
    embedded = globals().get("PAGE_HTML")
    if isinstance(embedded, str):
        return embedded
    return (Path(__file__).with_name("page.html")).read_text(encoding="utf-8")


def merge_settings(stored: str | dict[str, Any] | None) -> dict[str, Any]:
    """Defaults overlaid with the saved configuration; unknown keys and bad types are dropped."""
    values: Any = stored
    if isinstance(stored, str):
        try:
            values = json.loads(stored or "{}")
        except ValueError:
            values = {}
    if not isinstance(values, dict):
        values = {}
    out = dict(DEFAULTS)
    for key, value in values.items():
        if key not in DEFAULTS:
            continue
        default = DEFAULTS[key]
        if isinstance(default, bool):
            out[key] = bool(value)
        elif isinstance(default, (int, float)):
            with contextlib.suppress(TypeError, ValueError):
                out[key] = type(default)(value)
        elif isinstance(value, str):
            out[key] = value.strip()
    return out


class Worker:
    """Runs flashforge-monitor's Monitor on a background thread and forwards its updates.

    ``post`` and ``notify`` are called from the worker thread.
    """

    def __init__(
        self,
        settings: dict[str, Any],
        post: Callable[[dict[str, Any]], None],
        notify: Callable[[str, str], None] | None = None,
        data_dir: Path | None = None,
    ) -> None:
        self.settings = settings
        self.post = post
        self.notify = notify
        self.data_dir = data_dir
        self.monitor: Monitor | None = None
        self.store: Store | None = None
        self.printer: Printer | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stop_event = asyncio.Event()
        self._stopping = False

    # --- thread lifecycle ---------------------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._thread_main, name="ffm-orca", daemon=True)
        self._thread.start()
        self._ready.wait(5)

    def stop(self, timeout: float = 5.0) -> None:
        self._stopping = True
        loop = self._loop
        if loop and loop.is_running():
            loop.call_soon_threadsafe(self._stop_event.set)
        if self._thread:
            self._thread.join(timeout)

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        try:
            loop.run_until_complete(self._main())
        except Exception as error:  # never let the thread die silently
            self.post({"type": "fatal", "message": f"{type(error).__name__}: {error}"})
            raise
        finally:
            with contextlib.suppress(Exception):
                loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    async def _main(self) -> None:
        s = self.settings
        self.printer = Printer(
            host=s["host"],
            serial=s["serial"],
            check_code=s["check_code"],
            tcp_port=int(s["tcp_port"]),
            api_port=int(s["api_port"]),
            camera_port=int(s["camera_port"]),
        )
        self.store = self._open_store()
        self.monitor = Monitor(
            self.printer,
            self.store,
            name=s["name"] or DEFAULTS["name"],
            poll_active=float(s["poll_active"]),
            poll_idle=float(s["poll_idle"]),
            can_control=bool(s["check_code"]),
            on_event=self._on_event,
        )
        queue = self.monitor.subscribe()
        self.monitor.start()
        self._ready.set()
        stop = asyncio.create_task(self._stop_event.wait())
        try:
            while not self._stop_event.is_set():
                get = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait({get, stop}, return_when=asyncio.FIRST_COMPLETED)
                if get not in done:
                    get.cancel()
                    break
                self.post(self.state_message(get.result()))
        finally:
            stop.cancel()
            await self.monitor.stop()
            self.store.close()

    def _open_store(self) -> Store:
        if self.data_dir is not None:
            # An unwritable folder falls back to keeping history in memory.
            with contextlib.suppress(Exception):
                return Store(self.data_dir / "history.sqlite3")
        return Store(":memory:")

    # --- messages -----------------------------------------------------------------------------
    def state_message(self, state: dict[str, Any] | None = None) -> dict[str, Any]:
        monitor = self.monitor
        return {
            "type": "state",
            "state": state if state is not None else (monitor.snapshot() if monitor else {"phase": "unknown"}),
            "temps": list(monitor.temps) if monitor else [],
        }

    def hello_message(self) -> dict[str, Any]:
        msg = self.state_message()
        msg["type"] = "hello"
        msg["history"] = self.history()
        msg["camera_url"] = self.printer.default_camera_url if self.printer and self.settings["camera"] else ""
        return msg

    def history(self) -> list[dict[str, Any]]:
        if not self.store:
            return []
        with contextlib.suppress(Exception):
            return self.store.history(15)
        return []

    async def _on_event(self, kind: str, state: dict[str, Any], job: dict[str, Any] | None) -> None:
        self.post({"type": "history", "history": self.history()})
        if kind in NOTIFY and self.notify and self.settings.get("notifications", True):
            file = (job or {}).get("file") or state.get("file") or ""
            self.notify(kind, f"{NOTIFY[kind]}: {file}" if file else NOTIFY[kind])

    # --- commands -----------------------------------------------------------------------------
    def command(self, name: str, on: bool | None = None, request_id: Any = None) -> Future[None] | None:
        """Run a printer command on the worker loop; the outcome is posted as a ``result`` message."""
        loop, monitor = self._loop, self.monitor
        if not loop or not monitor or self._stopping:
            self.post({"type": "result", "id": request_id, "ok": False, "message": "Not connected yet."})
            return None
        future = asyncio.run_coroutine_threadsafe(monitor.command(name, on=on), loop)

        def done(f: Future[None]) -> None:
            error = f.exception()
            if error is None:
                self.post({"type": "result", "id": request_id, "ok": True, "message": ""})
            else:
                text = str(error) if isinstance(error, (PrinterError, PrinterRejected, ValueError)) else repr(error)
                self.post({"type": "result", "id": request_id, "ok": False, "message": text})

        future.add_done_callback(done)
        return future


def preset_printer_host() -> str:
    """The IP address in the selected printer preset, if it is a FlashForge connection."""
    try:
        preset = orca.host.preset_bundle().printers.selected_preset()
        if str(preset.config_value("host_type") or "").lower() != "flashforge":
            return ""
        host = str(preset.config_value("print_host") or "").strip()
    except Exception:
        return ""
    host = host.removeprefix("http://").removeprefix("https://").split("/")[0]
    return host.split(":")[0] if host.count(":") == 1 else host


class FlashForgeTab(orca.pages.PagesPluginCapabilityBase):
    # pybind11 bases need their own __init__ to run, so no __init__ here: state is created lazily.
    def get_name(self) -> str:
        return "Adventurer 5M"

    def get_ui(self) -> str:
        return _page()

    def get_default_config(self) -> dict[str, Any]:
        return dict(DEFAULTS)

    # --- lifecycle ----------------------------------------------------------------------------
    def on_load(self) -> None:
        self._worker: Worker | None = None
        self._lock = threading.Lock()
        self._page_ready = False
        with contextlib.suppress(Exception):
            self._ensure_worker()

    def on_unload(self) -> None:
        self._stop_worker()

    def _settings(self) -> dict[str, Any]:
        settings = merge_settings(self.get_config())
        if not settings["host"]:
            settings["host"] = preset_printer_host()
            settings["host_from_preset"] = bool(settings["host"])
        return settings

    def _data_dir(self) -> Path | None:
        try:
            return Path(orca.host.plugin.storage())
        except Exception:
            return None

    def _ensure_worker(self) -> Worker | None:
        with self._lock:
            if getattr(self, "_worker", None) is not None:
                return self._worker
            settings = self._settings()
            if not settings["host"]:
                return None
            worker = Worker(settings, self._post, self._notify, self._data_dir())
            worker.start()
            self._worker = worker
            return worker

    def _stop_worker(self) -> None:
        with self._lock:
            worker, self._worker = getattr(self, "_worker", None), None
        if worker:
            worker.stop()

    # --- page messaging -----------------------------------------------------------------------
    def _post(self, data: dict[str, Any]) -> None:
        if not getattr(self, "_page_ready", False):
            return  # the page asks for everything when it loads
        with contextlib.suppress(Exception):
            self.post_message(data)

    def _notify(self, kind: str, text: str) -> None:
        with contextlib.suppress(Exception):
            levels = orca.host.ui.NotificationLevel
            level = levels.ErrorNotificationLevel if kind == "error" else levels.RegularNotificationLevel
            orca.host.ui.push_notification(level, f"Adventurer 5M: {text}")

    def _settings_message(self) -> dict[str, Any]:
        settings = self._settings()
        return {
            "type": "settings",
            "settings": {k: settings[k] for k in ("host", "check_code", "serial", "camera", "notifications")},
            "host_from_preset": settings.get("host_from_preset", False),
            "preset_host": preset_printer_host(),
        }

    def on_message(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        kind = data.get("type")
        if kind == "ready":
            self._page_ready = True
            worker = self._ensure_worker()
            self.post_message(self._settings_message())
            if worker:
                self.post_message(worker.hello_message())
            else:
                self.post_message({"type": "setup"})
        elif kind == "command":
            worker = getattr(self, "_worker", None)
            if worker is None:
                self.post_message({"type": "result", "id": data.get("id"), "ok": False, "message": "Not connected."})
                return
            on = data.get("on")
            worker.command(
                str(data.get("name", "")), on=bool(on) if on is not None else None, request_id=data.get("id")
            )
        elif kind == "save_settings":
            incoming = data.get("settings") or {}
            settings = merge_settings({**merge_settings(self.get_config()), **incoming})
            if not self.save_config(json.dumps(settings)):
                self.post_message({"type": "result", "id": data.get("id"), "ok": False, "message": "Could not save."})
                return
            self._stop_worker()
            worker = self._ensure_worker()
            self.post_message(self._settings_message())
            self.post_message(worker.hello_message() if worker else {"type": "setup"})
            self.post_message({"type": "result", "id": data.get("id"), "ok": True, "message": "Saved."})

    def on_lifecycle_event(self, event: Any, ctx: Any) -> None:
        # A different printer preset may point at a different printer: reconnect if we follow the preset.
        try:
            if event != orca.LifecycleEvent.PresetSelected or getattr(ctx, "msg", "") != "printer":
                return
        except Exception:
            return
        if merge_settings(self.get_config())["host"]:
            return
        worker = getattr(self, "_worker", None)
        if worker and worker.settings.get("host") == preset_printer_host():
            return
        self._stop_worker()
        worker = self._ensure_worker()
        if getattr(self, "_page_ready", False):
            with contextlib.suppress(Exception):
                self.post_message(self._settings_message())
                self.post_message(worker.hello_message() if worker else {"type": "setup"})


@orca.plugin
class FlashForgePlugin(orca.base):
    def register_capabilities(self) -> None:
        orca.request_permissions(threading=True)
        orca.register_capability(FlashForgeTab)
