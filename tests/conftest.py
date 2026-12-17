from __future__ import annotations

import importlib.util
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import ModuleType

import fake_orca
import pytest
from flashforge_core.simulator import SimPrinter

PLUGIN_FILE = Path(__file__).resolve().parents[1] / "flashforge_tab.py"


@pytest.fixture
def plugin() -> Iterator[ModuleType]:
    """flashforge_tab.py loaded against the fake ``orca`` module."""
    fake_orca.reset()
    sys.modules["orca"] = fake_orca  # type: ignore[assignment]
    spec = importlib.util.spec_from_file_location("ffm_orca_tab_under_test", PLUGIN_FILE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.__dict__["PROBES"] = ()  # keep discovery off the real network
    yield module
    sys.modules.pop("orca", None)


@pytest.fixture
async def sim() -> AsyncIterator[SimPrinter]:
    printer = await SimPrinter().start()
    yield printer
    await printer.stop()
