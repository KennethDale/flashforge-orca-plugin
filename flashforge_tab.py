# /// script
# requires-python = ">=3.11"
# dependencies = ["httpx>=0.27"]
#
# [tool.orcaslicer.plugin]
# name = "FlashForge Adventurer 5M"
# description = "Fills OrcaSlicer's Device tab for the FlashForge Adventurer 5M: live status, temperatures, camera, pause/resume/cancel and light, with notifications when a print ends. Talks to the printer directly on your LAN. From github.com/KennethDale/flashforge-orca-plugin."
# author = "Kenneth Dale"
# version = "0.6.0"
# ///
# pyright: reportAttributeAccessIssue=false
# (the ``orca`` module only exists inside OrcaSlicer, so its attributes are unknown to the checker)
"""OrcaSlicer plugin: a device page for the FlashForge Adventurer 5M.

OrcaSlicer's **Device tab** loads a web page from the printer preset's ``print_host_webui`` URL.
The plugin serves that page itself on ``http://127.0.0.1:18898``. Its one capability is a script
whose **Run** (in the Plugins window) reports the plugin's status; loading it starts the service.

The printer client, job tracking and discovery are flashforge-core's ``printer``,
``monitor``, ``store`` and ``discovery`` modules. In the installable file (built by ``build.py``) they are embedded
above this code; in a source checkout they are imported from the installed package.

Everything (the printer polling, the local web server, settings and history files) runs on one
background thread with its own asyncio loop. OrcaSlicer (2.5.4) audits that thread's network access
too, and refuses the attempt that raised a permission prompt. So the plugin declares the targets it
knows of up front (``request_permissions`` at registration) and retries what a prompt refused.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import http.client
import json
import os
import ssl
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import orca  # pyright: ignore[reportMissingImports]  # provided by OrcaSlicer
from flashforge_core.discovery import PROBES, discover
from flashforge_core.monitor import Monitor
from flashforge_core.printer import Printer, PrinterError, PrinterRejected
from flashforge_core.store import Store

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


# --- updates ------------------------------------------------------------------------------------
# CI publishes every build of the single-file plugin as a GitHub release (see .github/workflows).
# The release tag is the build's BUILD_ID, which build.py writes into the file.
REPO = "KennethDale/flashforge-orca-plugin"
RELEASES_API = f"https://api.github.com/repos/{REPO}/releases/latest"
ASSET_NAME = "flashforge_tab.py"
UPDATE_HOSTS = ("api.github.com", "github.com")  # plus *.githubusercontent.com for the download itself
UPDATE_CHECK_INTERVAL = 24 * 3600
UPDATE_RETRY_DELAY = 3.0  # seconds between attempts while OrcaSlicer's permission prompt is open
MAX_DOWNLOAD = 8 * 1024 * 1024


class UpdateError(Exception):
    """Checking for or installing an update failed; the message is shown to the user."""


def build_id() -> str:
    """This file's build, e.g. ``v0.6.0-3020b4c-core.1932686``; empty when running from a source checkout."""
    value = globals().get("BUILD_ID")
    return value if isinstance(value, str) else ""


def _ssl_context() -> ssl.SSLContext:
    # OrcaSlicer's bundled Python may not find the system certificates; httpx brings certifi along.
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _allowed_update_host(host: str) -> bool:
    return host in UPDATE_HOSTS or host.endswith(".githubusercontent.com")


def http_get(url: str, accept: str = "*/*", limit: int = MAX_DOWNLOAD, redirects: int = 5) -> bytes:
    """GET over HTTPS from GitHub only, following redirects. Uses http.client (not urllib) so OrcaSlicer's
    permission check sees stable host names rather than each signed download URL."""
    for _ in range(redirects + 1):
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or not _allowed_update_host(parts.hostname):
            raise UpdateError(f"Refusing to download from {parts.hostname or url}.")
        conn = http.client.HTTPSConnection(parts.hostname, parts.port or 443, timeout=20, context=_ssl_context())
        try:
            path = parts.path + (f"?{parts.query}" if parts.query else "")
            conn.request("GET", path or "/", headers={"Accept": accept, "User-Agent": "flashforge-orca-plugin"})
            response = conn.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location") or ""
                url = location if "://" in location else f"https://{parts.hostname}{location}"
                continue
            if response.status == 404:
                raise UpdateError("No release has been published yet.")
            if response.status != 200:
                raise UpdateError(f"GitHub answered {response.status} {response.reason}.")
            data = response.read(limit + 1)
            if len(data) > limit:
                raise UpdateError("The download is unexpectedly large.")
            return data
        except (OSError, http.client.HTTPException) as error:
            if isinstance(error, PermissionError):
                raise  # OrcaSlicer's permission prompt: the caller retries
            raise UpdateError(f"Could not reach GitHub: {error}") from error
        finally:
            conn.close()
    raise UpdateError("Too many redirects.")


def latest_release() -> dict[str, Any]:
    """The newest published build: tag, download URL, sha256 (if GitHub gives one) and notes."""
    try:
        release = json.loads(http_get(RELEASES_API, "application/vnd.github+json", 1024 * 1024))
    except ValueError as error:
        raise UpdateError("GitHub returned something unexpected.") from error
    asset = next((a for a in release.get("assets", []) if a.get("name") == ASSET_NAME), None)
    if not isinstance(release.get("tag_name"), str) or not asset:
        raise UpdateError("The latest release has no plugin file.")
    digest = asset.get("digest") or ""
    return {
        "tag": release["tag_name"],
        "url": asset.get("browser_download_url", ""),
        "sha256": digest.removeprefix("sha256:") if digest.startswith("sha256:") else "",
        "notes": (release.get("body") or "")[:2000],
        "published": release.get("published_at") or "",
    }


def verify_build(data: bytes, release: dict[str, Any]) -> str:
    """Check a downloaded plugin file before it replaces this one; returns its text."""
    if release.get("sha256") and hashlib.sha256(data).hexdigest() != release["sha256"]:
        raise UpdateError("The download is corrupt (checksum mismatch).")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise UpdateError("The download is not a plugin file.") from error
    if not text.startswith("# /// script") or f"BUILD_ID = {release['tag']!r}" not in text:
        raise UpdateError("The download is not the expected plugin build.")
    try:
        compile(text, ASSET_NAME, "exec")
    except SyntaxError as error:
        raise UpdateError("The download is not valid Python.") from error
    return text


def plugin_file() -> Path | None:
    """This plugin's installed file, or None when it isn't running from OrcaSlicer's plugin folder."""
    path = Path(globals().get("__file__") or "")
    if path.name == ASSET_NAME and "orca_plugins" in path.parts and build_id():
        return path
    return None


def install_build(text: str, target: Path, backup_dir: Path | None) -> None:
    """Replace the plugin file (atomically), keeping the previous build in ``backup_dir``."""
    if backup_dir is not None:
        backup_dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            (backup_dir / "flashforge_tab.previous.py").write_bytes(target.read_bytes())
    tmp = target.with_name(target.name + ".new")  # not *.py: the folder must hold one plugin file
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)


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
        plugin_path: Path | None = None,
        auto_update_check: bool = False,
    ) -> None:
        self.base_config = base_config
        self.plugin_path = plugin_path  # the installed plugin file that Update replaces; None: can't update
        self.auto_update_check = auto_update_check
        self.update: dict[str, Any] = {
            "current": build_id() or "development copy",
            "can_update": plugin_path is not None,
            "latest": "",
            "available": False,
            "busy": False,
            "installed": False,
            "message": "",
            "notes": "",
            "checked": None,
        }
        self._release: dict[str, Any] | None = None
        self._notified_tag = ""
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
        update_task = asyncio.create_task(self._auto_check_updates()) if self.auto_update_check else None
        await self._restart_monitor()
        self._ready.set()
        try:
            await self._stop.wait()
        finally:
            for task in (web_retry, update_task):
                if task:
                    task.cancel()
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

    # --- updates ------------------------------------------------------------------------------
    def _set_update(self, **changes: Any) -> None:
        self.update.update(changes)
        self.broadcast({"type": "update", "update": dict(self.update)})

    async def _github(self, func: Callable[..., Any], *args: Any, attempts: int = 5) -> Any:
        """Run a blocking GitHub call off the loop. OrcaSlicer refuses the attempt that raises its
        permission prompt, so keep trying for a little while the user answers it."""
        for attempt in range(attempts):
            try:
                return await asyncio.to_thread(func, *args)
            except PermissionError as error:
                if attempt == attempts - 1:
                    raise UpdateError("OrcaSlicer didn't allow the plugin to reach GitHub.") from error
                self._set_update(message="OrcaSlicer is asking to let the plugin reach GitHub: answer Yes.")
                await asyncio.sleep(UPDATE_RETRY_DELAY)

    async def check_update(self, quiet: bool = False) -> dict[str, Any]:
        """Look up the latest release. ``quiet`` (the automatic check) gives up on permission prompts."""
        if self.update["busy"]:
            return dict(self.update)
        self._set_update(busy=True, message="Checking for updates…")
        try:
            release = await self._github(latest_release, attempts=1 if quiet else 5)
        except (UpdateError, PermissionError) as error:
            self._set_update(busy=False, message="" if quiet else str(error))
            return dict(self.update)
        self._release = release
        current = build_id()
        available = bool(current) and release["tag"] != current and not self.update["installed"]
        if not current:
            message = "This is a development copy; install a release build to update from here."
        elif self.update["installed"]:
            message = "Update installed: restart OrcaSlicer to use it."
        else:
            message = f"Update available: {release['tag']}" if available else "You have the latest version."
        self._set_update(
            busy=False,
            latest=release["tag"],
            available=available,
            notes=release["notes"],
            checked=time.time(),
            message=message,
        )
        if available and release["tag"] != self._notified_tag and self.notify:
            self._notified_tag = release["tag"]
            with contextlib.suppress(Exception):
                self.notify(
                    "update", f"Update available ({release['tag']}). Open the Device tab, ⚙ Settings, to install it."
                )
        return dict(self.update)

    async def install_update(self) -> dict[str, Any]:
        if self.plugin_path is None:
            self._set_update(message="This copy can't update itself: it isn't running from OrcaSlicer's plugin folder.")
            return dict(self.update)
        if self.update["busy"]:
            return dict(self.update)
        if not self._release or not self.update["available"]:
            await self.check_update()
            if not self.update["available"]:
                return dict(self.update)
        release = self._release
        assert release is not None
        self._set_update(busy=True, message=f"Downloading {release['tag']}…")
        try:
            data = await self._github(http_get, release["url"])
            text = verify_build(data, release)
            install_build(text, self.plugin_path, self.data_dir)
        except (UpdateError, OSError) as error:
            self._set_update(busy=False, message=f"Update failed: {error}")
            return dict(self.update)
        self._set_update(
            busy=False,
            available=False,
            installed=True,
            message=f"Installed {release['tag']}: restart OrcaSlicer to use it.",
        )
        if self.notify:
            with contextlib.suppress(Exception):
                self.notify("update", f"Updated to {release['tag']}. Restart OrcaSlicer to use it.")
        return dict(self.update)

    async def _auto_check_updates(self) -> None:
        await asyncio.sleep(20)  # let the printer connection settle first
        while True:
            await self.check_update(quiet=True)
            await asyncio.sleep(UPDATE_CHECK_INTERVAL)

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
            "update": dict(self.update),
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
        lines.append(f"Version: {self.update['current']}")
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
        elif kind == "check_update":
            await self.check_update()
        elif kind == "install_update":
            await self.install_update()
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
        self._service = Service(
            self.get_config(),
            data_dir,
            self._notify,
            preset_printer_host(),
            plugin_path=plugin_file(),
            auto_update_check=True,
        )
        self._service.start()

    def on_unload(self) -> None:
        service = getattr(self, "_service", None)
        if service:
            service.stop()

    def execute(self) -> Any:
        service: Service | None = getattr(self, "_service", None)
        if not service:
            return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError, "The plugin is not running.")
        status = service.status_text()
        # Runs on OrcaSlicer's UI thread, where its permission prompts wait for the answer.
        try:
            release = latest_release()
        except (UpdateError, OSError) as error:
            return orca.ExecutionResult.success(f"{status}\nUpdate check failed: {error}")
        current = build_id()
        if not current or release["tag"] == current or service.update["installed"]:
            note = (
                "development copy"
                if not current
                else "restart OrcaSlicer to use the update"
                if service.update["installed"]
                else "up to date"
            )
            return orca.ExecutionResult.success(f"{status}\nLatest release: {release['tag']} ({note})")
        if service.plugin_path is None:
            return orca.ExecutionResult.success(f"{status}\nUpdate available: {release['tag']}")
        answer = orca.host.ui.message(
            f"Version {release['tag']} is available (you have {current}).\n\n{release['notes']}\n\nUpdate now?",
            title="FlashForge Adventurer 5M",
            buttons="yes_no",
            icon="question",
        )
        if answer != "yes":
            return orca.ExecutionResult.success(f"{status}\nUpdate available: {release['tag']}")
        try:
            text = verify_build(http_get(release["url"]), release)
            install_build(text, service.plugin_path, service.data_dir)
        except (UpdateError, OSError) as error:
            return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError, f"Update failed: {error}")
        service._call(
            lambda: service._set_update(
                latest=release["tag"],
                available=False,
                installed=True,
                message=f"Installed {release['tag']}: restart OrcaSlicer to use it.",
            )
        )
        return orca.ExecutionResult.success(f"Updated to {release['tag']}. Restart OrcaSlicer to use it.")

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
        # Update checks: OrcaSlicer reports http.client connections by host name.
        orca.request_permissions(threading=True, network_socket=sockets, network_http=list(UPDATE_HOSTS))
        orca.register_capability(DevicePage)
