"""A stand-in for OrcaSlicer's embedded ``orca`` module, enough to load the plugin in tests."""

from __future__ import annotations

import enum
import json
import threading
import types
from typing import Any

registered: list[type] = []
permissions: list[dict[str, Any]] = []
notifications: list[tuple[Any, str]] = []
preset_config: dict[str, Any] = {}
storage_dir: list[str] = [""]


class PythonPluginBase:
    _saved_config = "{}"

    def get_config(self) -> str:
        return self._saved_config

    def save_config(self, config: str) -> bool:
        json.loads(config)
        self._saved_config = config
        return True


class PagesPluginCapabilityBase(PythonPluginBase):
    def __init__(self) -> None:
        self.posted: list[dict[str, Any]] = []
        self.cond = threading.Condition()

    def post_message(self, data: Any) -> None:
        json.dumps(data)  # the real host serialises to JSON
        with self.cond:
            self.posted.append(data)
            self.cond.notify_all()

    def wait_for(self, predicate: Any, timeout: float = 10.0) -> dict[str, Any]:
        with self.cond:
            found: list[dict[str, Any]] = []

            def check() -> bool:
                found[:] = [m for m in self.posted if predicate(m)]
                return bool(found)

            if not self.cond.wait_for(check, timeout):
                raise AssertionError(f"no matching message; got {[m.get('type') for m in self.posted]}")
            return found[-1]


class base:  # noqa: N801  (mirrors orca.base)
    pass


def plugin(cls: type) -> type:
    cls._orca_plugin = True  # type: ignore[attr-defined]
    return cls


def register_capability(cls: type) -> None:
    registered.append(cls)


def request_permissions(**kwargs: Any) -> None:
    permissions.append(kwargs)


class LifecycleEvent(enum.Enum):
    PresetSelected = 1
    ProjectOpened = 2


class _Preset:
    def config_value(self, key: str) -> Any:
        return preset_config.get(key)


class _Collection:
    def selected_preset(self) -> _Preset:
        return _Preset()


class _Bundle:
    printers = _Collection()


class NotificationLevel(enum.Enum):
    RegularNotificationLevel = 1
    ErrorNotificationLevel = 2


def _push_notification(level: Any, text: str, **_: Any) -> None:
    notifications.append((level, text))


def _storage() -> str:
    if not storage_dir[0]:
        raise RuntimeError("no storage")
    return storage_dir[0]


pages = types.SimpleNamespace(PagesPluginCapabilityBase=PagesPluginCapabilityBase)
host = types.SimpleNamespace(
    preset_bundle=lambda: _Bundle(),
    plugin=types.SimpleNamespace(storage=_storage),
    ui=types.SimpleNamespace(NotificationLevel=NotificationLevel, push_notification=_push_notification),
)


def reset() -> None:
    registered.clear()
    permissions.clear()
    notifications.clear()
    preset_config.clear()
    storage_dir[0] = ""
