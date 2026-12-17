# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27"]
#
# [tool.orcaslicer.plugin]
# name = "FlashForge Adventurer 5M"
# description = "Fills OrcaSlicer's Device tab for the FlashForge Adventurer 5M: live status, temperatures, camera, pause/resume/cancel and light, with notifications when a print ends. Talks to the printer directly on your LAN. From github.com/KennethDale/flashforge-monitor."
# author = "Kenneth Dale"
# version = "0.4.0"
# ///
# pyright: reportAttributeAccessIssue=false
# (the ``orca`` module only exists inside OrcaSlicer, so its attributes are unknown to the checker)
"""OrcaSlicer plugin: a device page for the FlashForge Adventurer 5M.

OrcaSlicer's **Device tab** loads a web page from the printer preset's ``print_host_webui`` URL.
The plugin serves that page itself on ``http://127.0.0.1:18898``. Its one capability is a script
whose **Run** (in the Plugins window) reports the plugin's status; loading it starts the service.

The printer client, job tracking and discovery are flashforge-monitor's own ``printer``,
``monitor``, ``store`` and ``discovery`` modules. In the installable file (built by ``plugins/orca/build.py``) they are embedded
above this code; in a source checkout they are imported from the package.

Everything (the printer polling, the local web server, settings and history files) runs on one
background thread with its own asyncio loop. OrcaSlicer (2.5.4) audits that thread's network access
too, and refuses the attempt that raised a permission prompt. So the plugin declares the targets it
knows of up front (``request_permissions`` at registration) and retries what a prompt refused.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import orca  # pyright: ignore[reportMissingImports]  # provided by OrcaSlicer

from flashforge_monitor.discovery import PROBES, discover
from flashforge_monitor.monitor import Monitor
from flashforge_monitor.printer import Printer, PrinterError, PrinterRejected
from flashforge_monitor.store import Store

WEB_PORT = 18898
DEFAULTS: dict[str, Any] = {
    "host": "",  # empty: the selected FlashForge printer preset's IP, else find the printer on the LAN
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
    "web_port": WEB_PORT,  # local page for the Device tab; 0 picks a free port (tests)
}
# Settings the page can change. They are saved in the plugin's folder and override Plugins → Config.
EDITABLE = ("host", "check_code", "serial", "camera", "notifications")
NOTIFY = {
    "finished": "Print finished",
    "cancelled": "Print cancelled",
    "error": "Print failed",
    "paused": "Print paused",
}
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}
MAX_BODY = 64 * 1024

Reply = Callable[[dict[str, Any]], None]

# Served to a browser (the Device tab) instead of OrcaSlicer's injected window.orca bridge.
BROWSER_BRIDGE = """<script>
(function () {
  if (window.orca) return;
  const client = Math.random().toString(36).slice(2) + Date.now().toString(36);
  const handlers = [];
  window.orca = {
    postMessage(message) {
      if (message && message.type === "ready") return;  // the event stream sends everything on connect
      fetch("/message?client=" + client, {
        method: "POST", headers: { "Content-Type": "application/json", "X-FFM": "1" }, body: JSON.stringify(message),
      }).catch(() => handlers.forEach((h) => h({ type: "disconnected" })));
    },
    onMessage(handler) { handlers.push(handler); },
  };
  window.addEventListener("DOMContentLoaded", () => {
    const events = new EventSource("/events?client=" + client);
    events.onmessage = (event) => { const data = JSON.parse(event.data); handlers.forEach((h) => h(data)); };
    events.onerror = () => handlers.forEach((h) => h({ type: "disconnected" }));
  });
})();
</script>
"""


def _page() -> str:
    embedded = globals().get("PAGE_HTML")
    if isinstance(embedded, str):
        return embedded
    return (Path(__file__).with_name("page.html")).read_text(encoding="utf-8")


def browser_page() -> str:
    return _page().replace("</head>", BROWSER_BRIDGE + "</head>", 1)


def merge_settings(*layers: str | dict[str, Any] | None) -> dict[str, Any]:
    """Defaults overlaid with each layer in turn; unknown keys and bad types are dropped."""
    out = dict(DEFAULTS)
    for layer in layers:
        values: Any = layer
        if isinstance(layer, str):
            try:
                values = json.loads(layer or "{}")
            except ValueError:
                values = {}
        if not isinstance(values, dict):
            continue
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


def clean_host(value: str) -> str:
    host = value.strip().removeprefix("http://").removeprefix("https://").split("/")[0]
    return host.split(":")[0] if host.count(":") == 1 else host


class Service:
    """The plugin's background thread: printer monitor, local web server, settings and routing.

    Public methods are safe to call from any thread. Replies and broadcasts are delivered from the
    service thread.
    """

    def __init__(
        self,
        base_config: str | dict[str, Any] | None = None,
        data_dir: Path | None = None,
        notify: Callable[[str, str], None] | None = None,
        preset_host: str = "",
        discovery_probes: tuple[tuple[str, int], ...] | None = None,
    ) -> None:
        self.base_config = base_config
        self.data_dir = data_dir
        self.notify = notify
        self.preset_host = preset_host
        self.discovery_probes = PROBES if discovery_probes is None else discovery_probes
        self.discovered: list[dict[str, Any]] = []
        self.discovered_host = ""
        self.stored = self._read_stored()
        self.listeners: list[Reply] = []  # extra receivers of every broadcast (besides the open pages)
        self.web_port = 0
        self.web_error = ""
        self.monitor: Monitor | None = None
        self.printer: Printer | None = None
        self.store: Store | None = None
        self._clients: dict[str, asyncio.Queue[dict[str, Any]]] = {}
        self._forwarder: asyncio.Task[None] | None = None
        self._server: asyncio.Server | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stop: asyncio.Event | None = None

    # --- settings -----------------------------------------------------------------------------
    @property
    def settings(self) -> dict[str, Any]:
        """Effective settings. The printer is, in order: the host set in the plugin, the selected
        FlashForge printer preset's host, or the printer found on the LAN."""
        out = merge_settings(self.base_config, self.stored)
        if out["host"]:
            out["host_source"] = "settings"
        elif self.preset_host:
            out["host"], out["host_source"] = self.preset_host, "preset"
        elif self.discovered_host:
            out["host"], out["host_source"] = self.discovered_host, "discovered"
        else:
            out["host_source"] = ""
        out["host_from_preset"] = out["host_source"] == "preset"
        return out

    def _pick_discovered(self) -> str:
        """The printer to use from the last discovery: the configured serial, else the only one."""
        serial = merge_settings(self.base_config, self.stored)["serial"]
        if serial:
            return next((p["host"] for p in self.discovered if p["serial"] == serial), "")
        return self.discovered[0]["host"] if len(self.discovered) == 1 else ""

    async def _discover(self) -> list[dict[str, Any]]:
        try:
            self.discovered = await discover(2.0, self.discovery_probes)
        except OSError:
            self.discovered = []
        return self.discovered

    def _settings_file(self) -> Path | None:
        return self.data_dir / "settings.json" if self.data_dir else None

    def _read_stored(self) -> dict[str, Any]:
        path = self._settings_file()
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path and path.exists() else {}
        except (OSError, ValueError):
            data = {}
        return {k: v for k, v in data.items() if k in EDITABLE} if isinstance(data, dict) else {}

    def _write_stored(self) -> None:
        path = self._settings_file()
        if not path:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        # Plain open() + chmod: OrcaSlicer allows these inside its own data folder without a prompt
        # (os.open with flags is audited as an unknown write and always prompts).
        with open(tmp, "w", encoding="utf-8") as handle:
            os.chmod(tmp, 0o600)  # it holds the CheckCode
            json.dump(self.stored, handle, indent=2)
        os.replace(tmp, path)

    # --- thread lifecycle ---------------------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._thread_main, name="ffm-orca", daemon=True)
        self._thread.start()
        self._ready.wait(10)

    def stop(self, timeout: float = 5.0) -> None:
        loop, stop = self._loop, self._stop
        if loop and stop and loop.is_running():
            loop.call_soon_threadsafe(stop.set)
        if self._thread:
            self._thread.join(timeout)

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        try:
            loop.run_until_complete(self._main())
        finally:
            with contextlib.suppress(Exception):
                loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    async def _main(self) -> None:
        self._stop = asyncio.Event()
        self.store = self._open_store()
        web_retry = None if await self._start_web() else asyncio.create_task(self._keep_trying_web())
        await self._restart_monitor()
        self._ready.set()
        try:
            await self._stop.wait()
        finally:
            if web_retry:
                web_retry.cancel()
            await self._stop_monitor()
            for queue in self._clients.values():
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait({"type": "_close"})
            if self._server:
                self._server.close()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._server.wait_closed(), 2)
            self.store.close()

    def _open_store(self) -> Store:
        if self.data_dir is not None:
            # An unwritable folder falls back to keeping history in memory.
            with contextlib.suppress(Exception):
                self.data_dir.mkdir(parents=True, exist_ok=True)
                return Store(self.data_dir / "history.sqlite3")
        return Store(":memory:")

    def _call(self, func: Callable[[], Any]) -> None:
        """Run ``func`` (a plain function or a coroutine function) on the service loop."""
        loop = self._loop
        if not loop or loop.is_closed():
            return

        def run() -> None:
            result = func()
            if asyncio.iscoroutine(result):
                asyncio.ensure_future(result)

        with contextlib.suppress(RuntimeError):  # loop closed in between
            loop.call_soon_threadsafe(run)

    # --- monitor ------------------------------------------------------------------------------
    async def _stop_monitor(self) -> None:
        if self._forwarder:
            self._forwarder.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._forwarder
            self._forwarder = None
        if self.monitor:
            await self.monitor.stop()
        self.monitor = self.printer = None

    async def _restart_monitor(self) -> None:
        await self._stop_monitor()
        explicit = merge_settings(self.base_config, self.stored)["host"]
        if not explicit and not self.preset_host:
            await self._discover()
            self.discovered_host = self._pick_discovered()
        s = self.settings
        if not s["host"]:
            return
        assert self.store is not None
        found = next((p for p in self.discovered if p["host"] == s["host"]), None)
        self.printer = Printer(
            host=s["host"],
            serial=s["serial"] or (found or {}).get("serial", ""),
            check_code=s["check_code"],
            tcp_port=int(s["tcp_port"]),
            api_port=int(s["api_port"]),
            camera_port=int(s["camera_port"]),
        )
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
        queue.get_nowait()  # the initial "Connecting…" snapshot; hello messages carry it
        self.monitor.start()
        self._forwarder = asyncio.create_task(self._forward(queue))

    async def _forward(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        while True:
            self.broadcast(self.state_message(await queue.get()))

    async def _on_event(self, kind: str, state: dict[str, Any], job: dict[str, Any] | None) -> None:
        self.broadcast({"type": "history", "history": self.history()})
        if kind in NOTIFY and self.notify and self.settings.get("notifications", True):
            file = (job or {}).get("file") or state.get("file") or ""
            with contextlib.suppress(Exception):
                self.notify(kind, f"{NOTIFY[kind]}: {file}" if file else NOTIFY[kind])

    def set_preset_host(self, host: str) -> None:
        async def apply() -> None:
            if host == self.preset_host:
                return
            self.preset_host = host
            if not merge_settings(self.base_config, self.stored)["host"]:
                await self._restart_monitor()
                self._broadcast_intro()

        self._call(apply)

    # --- messages -----------------------------------------------------------------------------
    def state_message(self, state: dict[str, Any] | None = None) -> dict[str, Any]:
        monitor = self.monitor
        return {
            "type": "state",
            "state": state if state is not None else (monitor.snapshot() if monitor else {"phase": "unknown"}),
            "temps": list(monitor.temps) if monitor else [],
        }

    def hello_message(self) -> dict[str, Any]:
        if not self.monitor or not self.printer:
            return {"type": "setup"}
        msg = self.state_message()
        msg["type"] = "hello"
        msg["history"] = self.history()
        msg["camera_url"] = self.printer.default_camera_url if self.settings["camera"] else ""
        return msg

    def settings_message(self) -> dict[str, Any]:
        s = self.settings
        return {
            "type": "settings",
            "settings": {k: ("" if k == "host" and s["host_source"] != "settings" else s[k]) for k in EDITABLE},
            "host_from_preset": s["host_from_preset"],
            "host_source": s["host_source"],
            "host": s["host"],
            "discovered": self.discovered,
            "preset_host": self.preset_host,
            "web_url": f"http://127.0.0.1:{self.web_port}/" if self.web_port else "",
            "web_error": self.web_error,
        }

    def status_text(self) -> str:
        """A short summary for the Plugins window (read from another thread: a snapshot is enough)."""
        s = self.settings
        source = {
            "settings": "set in the plugin",
            "preset": "from the printer preset",
            "discovered": "found on the network",
        }
        lines = [
            f"Device tab page: http://127.0.0.1:{self.web_port}/"
            if self.web_port
            else (self.web_error or "Device tab page: starting"),
            f"Printer: {s['host']} ({source.get(s['host_source'], '')})" if s["host"] else "Printer: none found",
        ]
        state = self.monitor.snapshot() if self.monitor else {}
        if state:
            lines.append(
                f"Status: {state.get('phase', 'unknown')}" + (f" - {state['message']}" if state.get("message") else "")
            )
        if not s["check_code"]:
            lines.append("CheckCode: not set (enter it in the Device tab)")
        return "\n".join(lines)

    def history(self) -> list[dict[str, Any]]:
        if not self.store:
            return []
        with contextlib.suppress(Exception):
            return self.store.history(15)
        return []

    def broadcast(self, msg: dict[str, Any]) -> None:
        for listener in list(self.listeners):
            with contextlib.suppress(Exception):
                listener(msg)
        for queue in list(self._clients.values()):
            _offer(queue, msg)

    def _broadcast_intro(self) -> None:
        self.broadcast(self.settings_message())
        self.broadcast(self.hello_message())

    def submit(self, msg: dict[str, Any], reply: Reply) -> None:
        """Handle a message from a page (any thread)."""
        self._call(lambda: self.handle(msg, reply))

    async def handle(self, msg: dict[str, Any], reply: Reply) -> None:
        kind = msg.get("type")
        if kind == "ready":
            reply(self.settings_message())
            reply(self.hello_message())
        elif kind == "command":
            reply(await self._command(msg))
        elif kind == "discover":
            reply({"type": "discovered", "printers": await self._discover()})
        elif kind == "save_settings":
            incoming = msg.get("settings")
            if not isinstance(incoming, dict):
                reply({"type": "result", "id": msg.get("id"), "ok": False, "message": "Nothing to save."})
                return
            for key in EDITABLE:
                if key in incoming:
                    self.stored[key] = merge_settings({key: incoming[key]})[key]
            try:
                self._write_stored()
            except OSError as error:
                reply({"type": "result", "id": msg.get("id"), "ok": False, "message": f"Could not save: {error}"})
                return
            await self._restart_monitor()
            self._broadcast_intro()
            reply({"type": "result", "id": msg.get("id"), "ok": True, "message": "Saved."})

    async def _command(self, msg: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {"type": "result", "id": msg.get("id"), "ok": False, "message": ""}
        if not self.monitor:
            result["message"] = "Not connected to a printer."
            return result
        on = msg.get("on")
        try:
            await self.monitor.command(str(msg.get("name", "")), on=bool(on) if on is not None else None)
        except (PrinterError, PrinterRejected) as error:
            result["message"] = str(error)
        except ValueError:
            result["message"] = "Unknown command."
        else:
            result["ok"] = True
        return result

    # --- local web server (the Device tab) ----------------------------------------------------
    async def _start_web(self) -> bool:
        port = int(self.settings["web_port"])
        try:
            self._server = await asyncio.start_server(self._http, "127.0.0.1", port)
        except OSError as error:  # includes PermissionError from OrcaSlicer's permission prompt
            self.web_error = f"The Device tab page on port {port} isn't available yet: {error.strerror or error}"
            return False
        self.web_port = self._server.sockets[0].getsockname()[1]
        self.web_error = ""
        return True

    async def _keep_trying_web(self) -> None:
        """Retry the local page until it opens.

        OrcaSlicer asks permission for network access off the main thread without waiting for the
        answer: the first attempt is refused and a later one succeeds once the user says Yes.
        """
        delay = 2.0
        while not await self._start_web():
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, 15.0)
        self.broadcast(self.settings_message())

    async def _http(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await self._serve(reader, writer)
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, ValueError):
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        request_line, *header_lines = head.decode("latin-1").split("\r\n")
        method, target, _ = request_line.split(" ", 2)
        headers = {}
        for line in header_lines:
            name, sep, value = line.partition(":")
            if sep:
                headers[name.strip().lower()] = value.strip()
        url = urlsplit(target)
        client = (parse_qs(url.query).get("client") or [""])[0][:64]

        # Only this computer's own pages may talk to the plugin: a web page elsewhere could
        # otherwise reach localhost (DNS rebinding, cross-site POSTs) and cancel a print.
        host = headers.get("host", "")
        host_name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
        if host_name not in LOCAL_HOSTS:
            await _respond(writer, 403, "text/plain", b"Forbidden")
            return

        if method == "GET" and url.path == "/":
            await _respond(writer, 200, "text/html; charset=utf-8", browser_page().encode())
        elif method == "GET" and url.path == "/healthz":
            await _respond(writer, 200, "text/plain", b"ok")
        elif method == "GET" and url.path == "/events" and client:
            await self._events(writer, client)
        elif method == "POST" and url.path == "/message":
            # A custom header can't be sent cross-site without a CORS preflight, which we never allow.
            if headers.get("x-ffm") != "1" or not headers.get("content-type", "").startswith("application/json"):
                await _respond(writer, 403, "text/plain", b"Forbidden")
                return
            length = int(headers.get("content-length") or 0)
            if length > MAX_BODY:
                await _respond(writer, 413, "text/plain", b"Too large")
                return
            try:
                msg = json.loads(await asyncio.wait_for(reader.readexactly(length), 10) or b"null")
            except ValueError:
                msg = None
            if not isinstance(msg, dict) or msg.get("type") == "ready":
                await _respond(writer, 400, "text/plain", b"Bad message")
                return
            queue = self._clients.get(client)
            await _respond(writer, 204, "text/plain", b"")
            await self.handle(msg, (lambda m: _offer(queue, m)) if queue else (lambda m: None))
        else:
            await _respond(writer, 404, "text/plain", b"Not found")

    async def _events(self, writer: asyncio.StreamWriter, client: str) -> None:
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\n"
            b"Connection: keep-alive\r\nX-Accel-Buffering: no\r\n\r\n"
        )
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        old = self._clients.get(client)
        if old:
            _offer(old, {"type": "_close"})
        self._clients[client] = queue
        try:
            await self.handle({"type": "ready"}, lambda m: _offer(queue, m))
            while True:
                try:
                    msg = await asyncio.wait_for(queue.get(), 15)
                except TimeoutError:
                    writer.write(b": ping\n\n")
                else:
                    if msg.get("type") == "_close":
                        return
                    writer.write(b"data: " + json.dumps(msg).encode() + b"\n\n")
                await writer.drain()
        finally:
            if self._clients.get(client) is queue:
                del self._clients[client]


def _offer(queue: asyncio.Queue[dict[str, Any]] | None, msg: dict[str, Any]) -> None:
    if queue is None:
        return
    if queue.full():
        with contextlib.suppress(asyncio.QueueEmpty):
            queue.get_nowait()
    with contextlib.suppress(asyncio.QueueFull):
        queue.put_nowait(msg)


async def _respond(writer: asyncio.StreamWriter, status: int, content_type: str, body: bytes) -> None:
    reason = {200: "OK", 204: "No Content", 400: "Bad Request", 403: "Forbidden", 404: "Not Found", 413: "Too Large"}
    writer.write(
        f"HTTP/1.1 {status} {reason.get(status, 'Error')}\r\nContent-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n".encode()
        + body
    )
    await writer.drain()


def preset_printer_host() -> str:
    """The IP address in the selected printer preset, if it is a FlashForge connection."""
    try:
        preset = orca.host.preset_bundle().printers.selected_preset()
        if str(preset.config_value("host_type") or "").lower() != "flashforge":
            return ""
        return clean_host(str(preset.config_value("print_host") or ""))
    except Exception:
        return ""


class DevicePage(orca.script.ScriptPluginCapabilityBase):
    """Runs the service for the plugin's lifetime. **Run** in the Plugins window reports its status."""

    # pybind11 bases need their own __init__ to run, so no __init__ here: state is set in on_load.
    def get_name(self) -> str:
        return "Adventurer 5M device page"

    def get_default_config(self) -> dict[str, Any]:
        return dict(DEFAULTS)

    def on_load(self) -> None:
        try:
            data_dir: Path | None = Path(orca.host.plugin.storage())
        except Exception:
            data_dir = None
        self._service = Service(self.get_config(), data_dir, self._notify, preset_printer_host())
        self._service.start()

    def on_unload(self) -> None:
        service = getattr(self, "_service", None)
        if service:
            service.stop()

    def execute(self) -> Any:
        service: Service | None = getattr(self, "_service", None)
        if not service:
            return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError, "The plugin is not running.")
        return orca.ExecutionResult.success(service.status_text())

    def _notify(self, kind: str, text: str) -> None:
        levels = orca.host.ui.NotificationLevel
        level = levels.ErrorNotificationLevel if kind == "error" else levels.RegularNotificationLevel
        orca.host.ui.push_notification(level, f"Adventurer 5M: {text}")

    def on_lifecycle_event(self, event: Any, ctx: Any) -> None:
        # Another printer preset may point at another printer.
        service: Service | None = getattr(self, "_service", None)
        with contextlib.suppress(Exception):
            if service and event == orca.LifecycleEvent.PresetSelected and getattr(ctx, "msg", "") == "printer":
                service.set_preset_host(preset_printer_host())


@orca.plugin
class FlashForgePlugin(orca.base):
    def register_capabilities(self) -> None:
        # Ask once, up front, for the network targets we know of. Without this OrcaSlicer prompts on
        # first use from the plugin's thread and refuses that first attempt.
        sockets = [f"('127.0.0.1', {WEB_PORT})", "('0.0.0.0', 0)", *(str(target) for target in PROBES)]
        host = preset_printer_host()
        if host:
            sockets += [f"('{host}', {DEFAULTS['tcp_port']})", f"('{host}', {DEFAULTS['api_port']})"]
        orca.request_permissions(threading=True, network_socket=sockets)
        orca.register_capability(DevicePage)
