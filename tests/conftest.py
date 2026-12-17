from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from flashforge_core.simulator import SimPrinter


@pytest.fixture
async def sim() -> AsyncIterator[SimPrinter]:
    printer = await SimPrinter().start()
    yield printer
    await printer.stop()
