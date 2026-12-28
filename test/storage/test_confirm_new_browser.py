"""Confirming a visit before the browser's connection is registered"""

import asyncio
import json
import struct
from unittest.mock import Mock

import pytest

from openwpm.storage import storage_controller
from openwpm.storage.storage_controller import (
    ACTION_TYPE_FINALIZE,
    ACTION_TYPE_INITIALIZE,
    RECORD_TYPE_META,
    StorageController,
    VisitState,
)
from openwpm.types import BrowserId, VisitId

pytestmark = pytest.mark.pyonly

BROWSER = BrowserId(1)
VISIT = VisitId(1)


class Connection:
    """A connection of the browser, fed to the handler without a socket"""

    def __init__(self, controller: StorageController) -> None:
        self.reader = asyncio.StreamReader()
        writer = Mock(spec=asyncio.StreamWriter)
        self.handler = asyncio.create_task(controller.handler(self.reader, writer))
        self.send(f"Browser-{BROWSER}")

    def send(self, message: object) -> None:
        body = json.dumps(message).encode()
        self.reader.feed_data(struct.pack(">Lc", len(body), b"j") + body)

    def meta(self, visit_id: VisitId, action: str) -> None:
        data = {"visit_id": visit_id, "action": action, "success": True}
        self.send([RECORD_TYPE_META, data])

    async def close(self) -> None:
        self.reader.feed_eof()
        await self.handler


def confirm(controller: StorageController) -> "asyncio.Task[VisitState]":
    finalized = controller._confirming[VISIT] = asyncio.Event()
    return asyncio.create_task(controller._wait_for_visit(VISIT, BROWSER, finalized))


@pytest.mark.asyncio
@pytest.mark.parametrize("restarted", [False, True])
async def test_browser_that_registers_after_the_question(restarted: bool) -> None:
    controller = StorageController(Mock(), None, Mock(), Mock(), Mock())
    if restarted:
        old = Connection(controller)
        old.meta(VisitId(2), ACTION_TYPE_INITIALIZE)
        await old.close()
    answer = confirm(controller)
    await asyncio.sleep(0)
    assert not answer.done()
    browser = Connection(controller)
    browser.meta(VISIT, ACTION_TYPE_FINALIZE)
    assert await answer is VisitState.SAVED
    await browser.close()


@pytest.mark.asyncio
async def test_browser_of_the_visit_that_is_gone() -> None:
    controller = StorageController(Mock(), None, Mock(), Mock(), Mock())
    browser = Connection(controller)
    browser.meta(VISIT, ACTION_TYPE_INITIALIZE)
    await browser.close()
    answer = confirm(controller)
    await asyncio.sleep(0)
    assert answer.done() and answer.result() is VisitState.DISCONNECTED


@pytest.mark.asyncio
async def test_browser_that_never_registers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage_controller, "SILENT_CHECK_INTERVAL", 0)
    controller = StorageController(Mock(), None, Mock(), Mock(), Mock())
    assert await confirm(controller) is VisitState.DISCONNECTED
