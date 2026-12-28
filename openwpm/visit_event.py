import json
import logging
import time
import traceback
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from .errors import StorageConnectionError
from .storage.storage_controller import DataSocket
from .storage.storage_providers import VISIT_EVENTS
from .types import BrowserId, VisitId


def _now() -> str:
    """As toISOString() of the extension writes it"""
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    return now.replace("+00:00", "Z")


def ms_since(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


@dataclass
class VisitEvent:
    """The visit_events row of the current visit"""

    visit_id: VisitId
    browser_id: BrowserId
    started_at: str = field(default_factory=_now)
    failure_phase: Optional[str] = None
    failure_detail: Optional[str] = None
    confirm_ms: Optional[int] = None
    drain_ms: Optional[int] = None
    start: float = field(default_factory=time.monotonic)
    saved: bool = False
    """storage confirmed it, so nothing that follows fails it"""
    storage_gone: bool = False

    def fail(self, phase: str, detail: Optional[str] = None) -> None:
        """The first failure is the cause"""
        if self.failure_phase is None and not self.saved:
            self.failure_phase, self.failure_detail = phase, detail

    def fail_with(self, error: BaseException, phase: str = "task_manager") -> None:
        # Unlike str(), copes with an error that cannot be printed
        message = "".join(traceback.format_exception_only(error)).strip()
        self.fail(phase, message[:500])
        if isinstance(error, StorageConnectionError):
            self.storage_gone = True

    def drained(self, start: float) -> None:
        self.drain_ms = ms_since(start)

    def to_record(self) -> Dict[str, Any]:
        record = asdict(self)
        record["duration_ms"] = ms_since(record.pop("start"))
        del record["saved"], record["storage_gone"]
        return record

    def send(self, sock: DataSocket, closed_on_purpose: bool) -> None:
        record = self.to_record()
        try:
            sock.store_record(VISIT_EVENTS, self.visit_id, record)
        except StorageConnectionError:
            self.storage_gone = True
        # Also if sent: that succeeds once even though the other end is gone
        if self.storage_gone and not closed_on_purpose:
            logging.getLogger("openwpm").error(
                "Visit event may be lost: %s", json.dumps(record)
            )
