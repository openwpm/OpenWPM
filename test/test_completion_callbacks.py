import fcntl
import logging
import threading
from collections import defaultdict
from functools import partial
from pathlib import Path
from typing import DefaultDict, Dict, List
from unittest.mock import Mock

import pytest

from openwpm.command_sequence import CommandSequence
from openwpm.storage.local_storage import LocalArrowProvider
from openwpm.storage.storage_controller import DataSocket, StorageControllerHandle
from openwpm.storage.storage_providers import TableName
from openwpm.task_manager import TaskManager
from openwpm.types import VisitId
from openwpm.utilities.multiprocess_utils import Process

pytestmark = pytest.mark.pyonly

NUM_VISITS = 450  # Few enough for the Parquet provider to report them all at shutdown
# Their size is that of real visit ids
VISIT_IDS = [VisitId(2**52 + i) for i in range(NUM_VISITS)]


class Crawl:
    """A TaskManager without browsers, and the callback invocations per visit"""

    def __init__(self, path: Path) -> None:
        self.calls: DefaultDict[VisitId, List[bool]] = defaultdict(list)
        handle = StorageControllerHandle(LocalArrowProvider(path), None)
        pipe = handle.completion_queue._writer.fileno()
        fcntl.fcntl(pipe, fcntl.F_SETPIPE_SZ, 4096)
        handle.launch()
        assert handle.listener_address is not None
        assert isinstance(handle.storage_controller, Process)
        self.process = handle.storage_controller

        self.manager = manager = TaskManager.__new__(TaskManager)
        manager.closing = False
        manager._storage_closed = threading.Event()
        manager.browsers = []
        manager.logger = logging.getLogger("openwpm")
        manager.logging_server = Mock()
        manager.storage_controller_handle = handle
        manager.sock = DataSocket(handle.listener_address, "Test")
        manager.unsaved_command_sequences = {}
        manager.callback_thread = threading.Thread(
            target=manager._mark_command_sequences_complete, daemon=True
        )

    def callback(self, visit_id: VisitId, success: bool) -> None:
        self.calls[visit_id].append(success)
        if visit_id == VISIT_IDS[0]:
            raise ValueError("raised by the first callback")

    def add_callbacks(self, visit_ids: List[VisitId]) -> None:
        for visit_id in visit_ids:
            self.manager.unsaved_command_sequences[visit_id] = CommandSequence(
                "https://example.com", callback=partial(self.callback, visit_id)
            )

    def store_visits(self) -> None:
        for visit_id in VISIT_IDS:
            data = {"browser_id": 1, "site_url": "https://example.com"}
            self.manager.sock.store_record(TableName("site_visits"), visit_id, data)
            self.manager.sock.finalize_visit_id(visit_id, True)

    def close(self) -> None:
        self.manager.callback_thread.start()
        closer = threading.Thread(target=self.manager.close, daemon=True)
        closer.start()
        closer.join(40)
        assert not closer.is_alive(), "close() hangs"


@pytest.mark.parametrize(
    "with_callback",
    [[], VISIT_IDS[:200], VISIT_IDS],
    ids=["none", "some", "all"],
)
def test_visits_reported_at_shutdown(
    tmp_path: Path, with_callback: List[VisitId]
) -> None:
    crawl = Crawl(tmp_path)
    crawl.add_callbacks(with_callback)
    crawl.store_visits()
    crawl.close()
    assert crawl.process.exitcode == 0
    expected: Dict[VisitId, List[bool]] = {v: [True] for v in with_callback}
    assert crawl.calls == expected


def test_unreported_visits_fail(tmp_path: Path) -> None:
    crawl = Crawl(tmp_path)
    crawl.add_callbacks(VISIT_IDS[:2])
    crawl.process.kill()
    crawl.close()
    assert crawl.calls == {v: [False] for v in VISIT_IDS[:2]}
