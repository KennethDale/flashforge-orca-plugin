"""The OrcaSlicer plugin, loaded against a fake ``orca`` module and the simulator."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import fake_orca  # tests/ is on sys.path under pytest
import httpx
import pytest
from flashforge_core.simulator import CHECK_CODE, SERIAL, SimPrinter

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT


@pytest.fixture
def plugin() -> Iterator[ModuleType]:
    fake_orca.reset()
    sys.modules["orca"] = fake_orca  # type: ignore[assignment]
    spec = importlib.util.spec_from_file_location("ffm_orca_tab_under_test", PLUGIN_DIR / "flashforge_tab.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.__dict__["PROBES"] = ()  # keep discovery off the real network
    yield module
    sys.modules.pop("orca", None)


@pytest.fixture
def sim() -> Iterator[SimPrinter]:
    """A simulator on its own thread and loop (the plugin's worker has a loop of its own)."""
    printer = SimPrinter(speed=1.0)
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def run() -> None:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(printer.start("127.0.0.1"))
        ready.set()
        loop.run_forever()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(5)
    yield printer
    asyncio.run_coroutine_threadsafe(printer.stop(), loop).result(5)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)


def sim_config(sim: SimPrinter, **extra: Any) -> str:
    return json.dumps(
        {
            "check_code": CHECK_CODE,
            "serial": SERIAL,
            "tcp_port": sim.tcp_port,
            "api_port": sim.api_port,
            "camera_port": sim.camera_port,
            "poll_active": 0.05,
            "poll_idle": 0.05,
            "web_port": 0,
            **extra,
        }
    )


class Page:
    """The plugin loaded by OrcaSlicer, plus a page talking to it (like the Device tab does)."""

    def __init__(self, plugin: ModuleType, config: str) -> None:
        self.capability = plugin.DevicePage()
        self.capability._saved_config = config
        self.capability.on_load()
        self.service = self.capability._service
        self.inbox = fake_orca.Inbox()
        self.service.listeners.append(self.inbox)

    def send(self, msg: dict[str, Any]) -> None:
        self.service.submit(msg, self.inbox)

    def wait_for(self, predicate: Any, timeout: float = 10.0) -> dict[str, Any]:
        return self.inbox.wait_for(predicate, timeout)

    def on_unload(self) -> None:
        self.capability.on_unload()


def make_tab(plugin: ModuleType, config: str) -> Page:
    return Page(plugin, config)


def test_registers_a_script_capability_and_permissions(plugin: ModuleType) -> None:
    plugin.FlashForgePlugin().register_capabilities()
    assert fake_orca.registered == [plugin.DevicePage]
    [asked] = fake_orca.permissions
    assert asked["threading"] is True
    assert "('127.0.0.1', 18898)" in asked["network_socket"]
    assert plugin.DevicePage().get_name() == "Adventurer 5M device page"
    page = plugin.browser_page()
    assert "EventSource" in page and "window.orca.postMessage" in page


def test_run_reports_status(plugin: ModuleType) -> None:
    tab = make_tab(plugin, '{"web_port": 0}')
    try:
        result = tab.capability.execute()
        assert result.status == fake_orca.PluginResult.Success
        assert f"http://127.0.0.1:{tab.service.web_port}/" in result.message
        assert "Printer: none found" in result.message and "CheckCode: not set" in result.message
    finally:
        tab.on_unload()


def test_merge_settings_drops_unknown_and_bad_values(plugin: ModuleType) -> None:
    out = plugin.merge_settings('{"host": " 10.0.0.5 ", "poll_idle": "x", "camera": 0, "evil": 1}', {"serial": "S1"})
    assert out["host"] == "10.0.0.5"
    assert out["serial"] == "S1"
    assert out["poll_idle"] == plugin.DEFAULTS["poll_idle"]
    assert out["camera"] is False
    assert "evil" not in out
    assert plugin.merge_settings("not json") == plugin.DEFAULTS


def test_asks_for_setup_without_a_printer(plugin: ModuleType) -> None:
    tab = make_tab(plugin, '{"web_port": 0}')
    try:
        tab.send({"type": "ready"})
        tab.wait_for(lambda m: m["type"] == "setup")
        settings = tab.wait_for(lambda m: m["type"] == "settings")
        assert settings["preset_host"] == ""
        assert settings["web_url"].startswith("http://127.0.0.1:")
    finally:
        tab.on_unload()


def test_finds_the_printer_on_the_network(plugin: ModuleType, sim: SimPrinter) -> None:
    plugin.__dict__["PROBES"] = (("127.0.0.1", sim.discovery_port),)
    tab = make_tab(plugin, sim_config(sim, serial=""))
    try:
        tab.send({"type": "ready"})
        settings = tab.wait_for(lambda m: m["type"] == "settings")
        assert settings["host_source"] == "discovered" and settings["host"] == "127.0.0.1"
        assert settings["settings"]["host"] == ""
        assert settings["discovered"][0]["serial"] == SERIAL
        # The serial from discovery is enough for the HTTP API: controls work without typing it.
        tab.wait_for(lambda m: m["type"] == "state" and m["state"].get("control"))
        tab.send({"type": "discover"})
        found = tab.wait_for(lambda m: m["type"] == "discovered")
        assert [p["host"] for p in found["printers"]] == ["127.0.0.1"]
    finally:
        tab.on_unload()


def test_follows_preset_host_and_controls_the_printer(plugin: ModuleType, sim: SimPrinter, tmp_path: Path) -> None:
    fake_orca.preset_config.update(host_type="flashforge", print_host="127.0.0.1")
    fake_orca.storage_dir[0] = str(tmp_path)
    tab = make_tab(plugin, sim_config(sim))
    try:
        tab.send({"type": "ready"})
        settings = tab.wait_for(lambda m: m["type"] == "settings")
        assert settings["host_from_preset"] is True
        hello = tab.wait_for(lambda m: m["type"] == "hello")
        assert hello["camera_url"] == f"http://127.0.0.1:{sim.camera_port}/?action=stream"

        sim.start_print("thread_guide.gcode")
        state = tab.wait_for(lambda m: m["type"] == "state" and m["state"].get("phase") == "printing")["state"]
        assert state["control"] is True
        assert state["file"] == "thread_guide.gcode"
        # Extra /detail stats reach the page; the 5M's always-zero chamber reading doesn't.
        assert "chamber" not in state
        assert state["filament"] == "PLA" and state["nozzle_size"] == "0.4mm"
        assert state["lifetime_minutes"] == 14917 and state["job_filament_g"] == 12.6
        assert state["thumbnail_url"] == f"http://127.0.0.1:{sim.api_port}/getThum"

        tab.send({"type": "command", "id": 7, "name": "pause"})
        assert tab.wait_for(lambda m: m["type"] == "result" and m["id"] == 7)["ok"] is True
        tab.wait_for(lambda m: m["type"] == "state" and m["state"].get("phase") == "paused")
        assert any("Print paused" in text for _, text in fake_orca.notifications)

        tab.send({"type": "command", "id": 8, "name": "cancel"})
        assert tab.wait_for(lambda m: m["type"] == "result" and m["id"] == 8)["ok"] is True
        history = tab.wait_for(lambda m: m["type"] == "history" and m["history"][0]["result"] == "cancelled")
        assert history["history"][0]["file"] == "thread_guide.gcode"
        assert any("Print cancelled: thread_guide.gcode" in text for _, text in fake_orca.notifications)

        tab.send({"type": "command", "id": 9, "name": "resume"})
        result = tab.wait_for(lambda m: m["type"] == "result" and m["id"] == 9)
        assert result["ok"] is False and "no print" in result["message"]
    finally:
        tab.on_unload()
    assert (tmp_path / "history.sqlite3").exists()


def test_check_code_saved_from_the_page(plugin: ModuleType, sim: SimPrinter, tmp_path: Path) -> None:
    fake_orca.storage_dir[0] = str(tmp_path)
    tab = make_tab(plugin, sim_config(sim, host="127.0.0.1", check_code="wrong"))
    try:
        tab.send({"type": "ready"})
        tab.wait_for(lambda m: m["type"] == "state" and m["state"].get("online") and "refused" in m["state"]["message"])
        tab.send({"type": "save_settings", "id": 3, "settings": {"check_code": CHECK_CODE}})
        assert tab.wait_for(lambda m: m["type"] == "result" and m["id"] == 3)["ok"] is True
        tab.wait_for(lambda m: m["type"] == "state" and m["state"].get("control"))
    finally:
        tab.on_unload()
    saved = tmp_path / "settings.json"
    assert json.loads(saved.read_text()) == {"check_code": CHECK_CODE}
    assert saved.stat().st_mode & 0o077 == 0
    # A restart picks the saved code up again.
    service = plugin.Service(sim_config(sim, host="127.0.0.1", check_code="wrong"), tmp_path)
    assert service.settings["check_code"] == CHECK_CODE


def test_registration_asks_for_the_preset_printer(plugin: ModuleType) -> None:
    fake_orca.preset_config.update(host_type="flashforge", print_host="10.1.2.3")
    plugin.FlashForgePlugin().register_capabilities()
    sockets = fake_orca.permissions[0]["network_socket"]
    assert "('10.1.2.3', 8899)" in sockets and "('10.1.2.3', 8898)" in sockets


def test_device_tab_page_retries_until_it_can_open(plugin: ModuleType) -> None:
    """OrcaSlicer refuses the first network attempt while its permission prompt is up."""
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen()
    port = blocker.getsockname()[1]
    service = plugin.Service({"web_port": port})
    service.start()
    try:
        assert service.web_port == 0 and "isn't available" in service.web_error
        blocker.close()
        deadline = time.monotonic() + 10
        while service.web_port != port and time.monotonic() < deadline:
            time.sleep(0.1)
        assert service.web_port == port and service.web_error == ""
        assert httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=5).text == "ok"
    finally:
        blocker.close()
        service.stop()


def test_device_tab_page_over_http(plugin: ModuleType, sim: SimPrinter) -> None:
    service = plugin.Service(sim_config(sim, host="127.0.0.1"))
    service.start()
    base = f"http://127.0.0.1:{service.web_port}"
    try:
        with httpx.Client(base_url=base, timeout=10) as client:
            page = client.get("/")
            assert page.status_code == 200 and "EventSource" in page.text

            # Requests that don't come from this computer's own pages are refused.
            assert client.get("/", headers={"Host": "evil.example"}).status_code == 403
            msg = {"type": "command", "id": 1, "name": "light", "on": False}
            assert client.post("/message?client=a", json=msg).status_code == 403  # no X-FFM header
            assert client.post("/message?client=a", content="x", headers={"X-FFM": "1"}).status_code == 403

            with client.stream("GET", "/events?client=abc") as events:
                lines = events.iter_lines()

                def next_message(kind: str) -> dict[str, Any]:
                    for line in lines:
                        if line.startswith("data: "):
                            data = json.loads(line[6:])
                            if data["type"] == kind:
                                return data
                    raise AssertionError("stream ended")

                assert next_message("settings")["web_url"] == base + "/"
                assert next_message("hello")["camera_url"]
                response = client.post("/message?client=abc", json=msg, headers={"X-FFM": "1"})
                assert response.status_code == 204
                assert next_message("result") == {"type": "result", "id": 1, "ok": True, "message": ""}
        assert sim.light is False
    finally:
        service.stop()


def test_built_plugin_runs_with_embedded_modules(tmp_path: Path) -> None:
    """The generated single file must work without flashforge_core installed."""
    subprocess.run([sys.executable, str(PLUGIN_DIR / "build.py")], check=True, cwd=ROOT, capture_output=True)
    built = ROOT / "dist" / "flashforge-adventurer-5m" / "flashforge_tab.py"
    script = f"""
import runpy, sys
sys.modules["orca"] = __import__("fake_orca")
g = runpy.run_path({str(built)!r})
import flashforge_core.monitor as m
assert m.__file__.startswith("<embedded"), m.__file__
assert g["DevicePage"]().get_name() == "Adventurer 5M device page"
assert "<html" in g["browser_page"]()
g["FlashForgePlugin"]().register_capabilities()
print("ok")
"""
    env_path = str(Path(__file__).parent)
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={"PYTHONPATH": env_path, "PATH": "/usr/bin:/bin"},
    )
    assert result.stdout.strip() == "ok", result.stderr
