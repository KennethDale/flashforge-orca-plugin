"""The Update button: release lookup, download checks, install, and the Service flow."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from types import ModuleType
from typing import Any

import fake_orca
import pytest

TAG = "v9.9.9-abcdef0-core.1234567"


def built_file(tag: str = TAG) -> bytes:
    return f'# /// script\n# version = "9.9.9"\n# ///\nBUILD_ID = {tag!r}\nprint("new build")\n'.encode()


def release(data: bytes, tag: str = TAG, sha: bool = True) -> dict[str, Any]:
    return {
        "tag": tag,
        "url": "https://github.com/KennethDale/flashforge-orca-plugin/releases/download/x/flashforge_tab.py",
        "sha256": hashlib.sha256(data).hexdigest() if sha else "",
        "notes": "Better things.",
        "published": "",
    }


def test_verify_build_accepts_the_right_file(plugin: ModuleType) -> None:
    data = built_file()
    assert "new build" in plugin.verify_build(data, release(data))
    assert "new build" in plugin.verify_build(data, release(data, sha=False))


@pytest.mark.parametrize(
    ("data", "rel", "error"),
    [
        (built_file(), release(b"other"), "checksum"),
        (built_file("v1.0.0-other"), release(built_file("v1.0.0-other"), tag=TAG), "expected plugin build"),
        (b"<html>not python</html>", release(b"<html>not python</html>"), "expected plugin build"),
        (b"\xff\xfe", release(b"\xff\xfe"), "not a plugin file"),
    ],
)
def test_verify_build_rejects_bad_downloads(plugin: ModuleType, data: bytes, rel: dict[str, Any], error: str) -> None:
    with pytest.raises(plugin.UpdateError, match=error):
        plugin.verify_build(data, rel)


def test_verify_build_rejects_invalid_python(plugin: ModuleType) -> None:
    data = built_file() + b"def broken(:\n"
    with pytest.raises(plugin.UpdateError, match="valid Python"):
        plugin.verify_build(data, release(data))


def test_http_get_only_talks_to_github(plugin: ModuleType) -> None:
    for url in ("http://github.com/x", "https://evil.example/x", "https://github.com.evil.example/x"):
        with pytest.raises(plugin.UpdateError, match="Refusing"):
            plugin.http_get(url)


def test_latest_release_parses_the_github_api(plugin: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    api = {
        "tag_name": TAG,
        "body": "notes",
        "published_at": "2026-12-17T20:00:00Z",
        "assets": [
            {"name": "other.zip", "browser_download_url": "https://x"},
            {"name": "flashforge_tab.py", "browser_download_url": "https://dl", "digest": "sha256:abc"},
        ],
    }
    monkeypatch.setattr(plugin, "http_get", lambda url, accept="", limit=0: json.dumps(api).encode())
    assert plugin.latest_release() == {
        "tag": TAG,
        "url": "https://dl",
        "sha256": "abc",
        "notes": "notes",
        "published": "2026-12-17T20:00:00Z",
    }
    api["assets"] = []
    with pytest.raises(plugin.UpdateError, match="no plugin file"):
        plugin.latest_release()


def test_install_build_replaces_the_file_and_keeps_a_backup(plugin: ModuleType, tmp_path: Path) -> None:
    target = tmp_path / "orca_plugins" / "flashforge-adventurer-5m" / "flashforge_tab.py"
    target.parent.mkdir(parents=True)
    target.write_text("old")
    plugin.install_build("new", target, tmp_path / "data")
    assert target.read_text() == "new"
    assert (tmp_path / "data" / "flashforge_tab.previous.py").read_text() == "old"
    assert [p.name for p in target.parent.iterdir()] == ["flashforge_tab.py"]  # one plugin file only


def test_plugin_file_only_in_orca_plugins_with_a_build_id(plugin: ModuleType, tmp_path: Path) -> None:
    assert plugin.plugin_file() is None  # source checkout: no BUILD_ID
    installed = tmp_path / "orca_plugins" / "x" / "flashforge_tab.py"
    plugin.__dict__.update(BUILD_ID=TAG, __file__=str(installed))
    assert plugin.plugin_file() == installed


def wait_update(service: Any, predicate: Any, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate(service.update):
            return service.update
        time.sleep(0.02)
    raise AssertionError(service.update)


def test_service_checks_and_installs(plugin: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    target = tmp_path / "orca_plugins" / "flashforge-adventurer-5m" / "flashforge_tab.py"
    target.parent.mkdir(parents=True)
    target.write_text("old build")
    data = built_file()
    plugin.__dict__["BUILD_ID"] = "v0.5.0-1111111-core.2222222"
    attempts = []

    def flaky_release() -> dict[str, Any]:
        attempts.append(1)
        if len(attempts) == 1:  # OrcaSlicer refuses the attempt that raised its permission prompt
            raise PermissionError("audit permission required")
        return release(data)

    monkeypatch.setattr(plugin, "latest_release", flaky_release)
    monkeypatch.setattr(plugin, "http_get", lambda url, accept="", limit=0: data)
    monkeypatch.setattr(plugin, "UPDATE_RETRY_DELAY", 0.01)
    inbox = fake_orca.Inbox()
    notes: list[str] = []
    service = plugin.Service(
        {"web_port": 0}, tmp_path / "data", lambda kind, text: notes.append(text), plugin_path=target
    )
    service.listeners.append(inbox)
    service.start()
    try:
        service.submit({"type": "check_update"}, inbox)
        state = wait_update(service, lambda u: u["checked"] and not u["busy"])
        assert state["available"] and state["latest"] == TAG and len(attempts) == 2
        assert any("Update available" in n for n in notes)
        inbox.wait_for(lambda m: m["type"] == "update" and "answer Yes" in m["update"]["message"])

        service.submit({"type": "install_update"}, inbox)
        state = wait_update(service, lambda u: u["installed"])
        assert "restart OrcaSlicer" in state["message"] and not state["available"]
        assert target.read_bytes() == data
        assert (tmp_path / "data" / "flashforge_tab.previous.py").read_text() == "old build"
    finally:
        service.stop()


def test_service_up_to_date_and_dev_copy(plugin: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plugin, "latest_release", lambda: release(built_file()))
    service = plugin.Service({"web_port": 0})
    service.start()
    try:
        service.submit({"type": "check_update"}, lambda m: None)
        state = wait_update(service, lambda u: u["checked"])
        assert not state["available"] and "development copy" in state["message"] and not state["can_update"]
        plugin.__dict__["BUILD_ID"] = TAG
        service.submit({"type": "check_update"}, lambda m: None)
        wait_update(service, lambda u: u["message"] == "You have the latest version.")
        service.submit({"type": "install_update"}, lambda m: None)
        wait_update(service, lambda u: "can't update itself" in u["message"])
    finally:
        service.stop()


def test_run_offers_the_update(plugin: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    target = tmp_path / "orca_plugins" / "f" / "flashforge_tab.py"
    target.parent.mkdir(parents=True)
    target.write_text("old")
    data = built_file()
    plugin.__dict__.update(BUILD_ID="v0.5.0-1111111-core.2222222", __file__=str(target))
    monkeypatch.setattr(plugin, "latest_release", lambda: release(data))
    monkeypatch.setattr(plugin, "http_get", lambda url, accept="", limit=0: data)
    asked: list[str] = []
    answers = iter(["no", "yes"])

    def message(text: str, **_: Any) -> str:
        asked.append(text)
        return next(answers)

    monkeypatch.setattr(fake_orca.host.ui, "message", message, raising=False)
    capability = plugin.DevicePage()
    capability._saved_config = '{"web_port": 0}'
    capability.on_load()
    try:
        result = capability.execute()
        assert f"Update available: {TAG}" in result.message and target.read_text() == "old"
        result = capability.execute()
        assert result.message == f"Updated to {TAG}. Restart OrcaSlicer to use it."
        assert target.read_bytes() == data and "Better things." in asked[0]
        wait_update(capability._service, lambda u: u["installed"])
    finally:
        capability.on_unload()
