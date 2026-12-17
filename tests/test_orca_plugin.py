"""The OrcaSlicer plugin (plugins/orca), loaded against a fake ``orca`` module and the simulator."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

import fake_orca  # tests/ is on sys.path under pytest
from flashforge_monitor.simulator import CHECK_CODE, SERIAL, SimPrinter

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "orca"


@pytest.fixture
def plugin() -> Iterator[ModuleType]:
    fake_orca.reset()
    sys.modules["orca"] = fake_orca  # type: ignore[assignment]
    spec = importlib.util.spec_from_file_location("ffm_orca_tab_under_test", PLUGIN_DIR / "flashforge_tab.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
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
            **extra,
        }
    )


def make_tab(plugin: ModuleType, config: str) -> Any:
    tab = plugin.FlashForgeTab()
    tab._saved_config = config
    tab.on_load()
    return tab


def test_registers_tab_with_thread_permission(plugin: ModuleType) -> None:
    plugin.FlashForgePlugin().register_capabilities()
    assert fake_orca.registered == [plugin.FlashForgeTab]
    assert fake_orca.permissions == [{"threading": True}]
    tab = plugin.FlashForgeTab()
    assert tab.get_name() == "Adventurer 5M"
    assert "window.orca.postMessage" in tab.get_ui()


def test_merge_settings_drops_unknown_and_bad_values(plugin: ModuleType) -> None:
    out = plugin.merge_settings('{"host": " 10.0.0.5 ", "poll_idle": "x", "camera": 0, "evil": 1}')
    assert out["host"] == "10.0.0.5"
    assert out["poll_idle"] == plugin.DEFAULTS["poll_idle"]
    assert out["camera"] is False
    assert "evil" not in out
    assert plugin.merge_settings("not json") == plugin.DEFAULTS


def test_asks_for_setup_without_a_printer(plugin: ModuleType) -> None:
    tab = make_tab(plugin, "{}")
    tab.on_message({"type": "ready"})
    tab.wait_for(lambda m: m["type"] == "setup")
    settings = tab.wait_for(lambda m: m["type"] == "settings")
    assert settings["preset_host"] == ""


def test_follows_preset_host_and_controls_the_printer(plugin: ModuleType, sim: SimPrinter, tmp_path: Path) -> None:
    fake_orca.preset_config.update(host_type="flashforge", print_host="127.0.0.1")
    fake_orca.storage_dir[0] = str(tmp_path)
    tab = make_tab(plugin, sim_config(sim))
    try:
        tab.on_message({"type": "ready"})
        settings = tab.wait_for(lambda m: m["type"] == "settings")
        assert settings["host_from_preset"] is True
        hello = tab.wait_for(lambda m: m["type"] == "hello")
        assert hello["camera_url"] == f"http://127.0.0.1:{sim.camera_port}/?action=stream"

        sim.start_print("thread_guide.gcode")
        state = tab.wait_for(lambda m: m["type"] == "state" and m["state"].get("phase") == "printing")["state"]
        assert state["control"] is True
        assert state["file"] == "thread_guide.gcode"

        tab.on_message({"type": "command", "id": 7, "name": "pause"})
        assert tab.wait_for(lambda m: m["type"] == "result" and m["id"] == 7)["ok"] is True
        tab.wait_for(lambda m: m["type"] == "state" and m["state"].get("phase") == "paused")
        assert any("Print paused" in text for _, text in fake_orca.notifications)

        tab.on_message({"type": "command", "id": 8, "name": "cancel"})
        assert tab.wait_for(lambda m: m["type"] == "result" and m["id"] == 8)["ok"] is True
        history = tab.wait_for(lambda m: m["type"] == "history" and m["history"][0]["result"] == "cancelled")
        assert history["history"][0]["file"] == "thread_guide.gcode"
        assert any("Print cancelled: thread_guide.gcode" in text for _, text in fake_orca.notifications)

        tab.on_message({"type": "command", "id": 9, "name": "resume"})
        result = tab.wait_for(lambda m: m["type"] == "result" and m["id"] == 9)
        assert result["ok"] is False and "no print" in result["message"]
    finally:
        tab.on_unload()
    assert (tmp_path / "history.sqlite3").exists()


def test_saving_settings_reconnects(plugin: ModuleType, sim: SimPrinter) -> None:
    tab = make_tab(plugin, sim_config(sim, check_code=""))
    try:
        tab.on_message({"type": "ready"})
        tab.wait_for(lambda m: m["type"] == "setup")  # no host yet
        tab.on_message({"type": "save_settings", "id": 3, "settings": {"host": "127.0.0.1", "check_code": CHECK_CODE}})
        assert tab.wait_for(lambda m: m["type"] == "result" and m["id"] == 3)["ok"] is True
        assert json.loads(tab.get_config())["host"] == "127.0.0.1"
        tab.wait_for(lambda m: m["type"] == "state" and m["state"].get("online") and m["state"].get("control"))
    finally:
        tab.on_unload()


def test_built_plugin_runs_with_embedded_modules(tmp_path: Path) -> None:
    """The generated single file must work without flashforge_monitor installed."""
    subprocess.run([sys.executable, str(PLUGIN_DIR / "build.py")], check=True, cwd=ROOT, capture_output=True)
    built = ROOT / "dist" / "flashforge-adventurer-5m" / "flashforge_tab.py"
    script = f"""
import runpy, sys
sys.modules["orca"] = __import__("fake_orca")
g = runpy.run_path({str(built)!r})
import flashforge_monitor.monitor as m
assert m.__file__.startswith("<embedded"), m.__file__
tab = g["FlashForgeTab"]()
assert "<html" in tab.get_ui()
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
