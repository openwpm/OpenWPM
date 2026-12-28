import json
import logging
import time
import traceback
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .errors import StorageConnectionError
from .storage.storage_controller import DataSocket, VisitReport, VisitState
from .storage.storage_providers import VISIT_EVENTS
from .types import BrowserId, VisitId

REPORT_TIMEOUT = 5  # seconds; a failed visit must not wait out a stuck storage
# Answers from before the visit's finalize, so what storage lost is not in them
EARLY_ANSWERS = (VisitState.SILENT, VisitState.DISCONNECTED)


def _now() -> str:
    """As toISOString() of the extension writes it"""
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    return now.replace("+00:00", "Z")


def ms_since(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def describe(error: BaseException) -> str:
    # Unlike str(), copes with an error that cannot be printed
    return "".join(traceback.format_exception_only(error)).strip()[:500]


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
    settle_ms: Optional[int] = None
    still_open: Dict[str, Any] = field(default_factory=dict)
    restarts: List[Dict[str, Any]] = field(default_factory=list)
    start: float = field(default_factory=time.monotonic)
    saved: bool = False
    """storage confirmed it, so nothing that follows fails it"""
    storage_gone: bool = False
    report: Optional[VisitReport] = None
    to_ask: bool = False
    """whether storage can be asked for a report it has not given"""

    def fail(self, phase: str, detail: Optional[str] = None) -> None:
        """The first failure is the cause"""
        if self.failure_phase is None and not self.saved:
            self.failure_phase, self.failure_detail = phase, detail

    def fail_with(self, error: BaseException, phase: str = "task_manager") -> None:
        self.fail(phase, describe(error))
        if isinstance(error, StorageConnectionError):
            self.storage_gone = True

    def restarted(
        self, when: str, reason: str, start: float, attempts: int, ok: bool
    ) -> Dict[str, Any]:
        """Returns the added entry"""
        restart = {
            "when": when,
            "reason": reason,
            "ms": ms_since(start),
            "attempts": attempts,
            "ok": ok,
        }
        self.restarts.append(restart)
        return restart

    def finalized_as_failed(self) -> None:
        self.to_ask = True

    def add_command_data(self, data: Dict[str, Any]) -> None:
        if "settle_ms" in data:
            self.settle_ms = (self.settle_ms or 0) + data["settle_ms"]
        self.still_open.update(data.get("still_open", {}))

    def drained(self, start: float) -> None:
        self.drain_ms = ms_since(start)

    def to_record(self) -> Dict[str, Any]:
        record = asdict(self)
        record["duration_ms"] = ms_since(record.pop("start"))
        del record["saved"], record["storage_gone"], record["to_ask"]
        report = record.pop("report") or {}
        for column in ("files", "file_bytes", "storage_finalize_ms"):
            record[column] = report.get(column)
        for column in ("records", "lost", "unfinished_handlers"):  # NULL if empty
            value = report.get(column)
            record[column] = json.dumps(value) if value else None
        record["restarts"] = json.dumps(self.restarts) if self.restarts else None
        still_open = {k: v for k, v in self.still_open.items() if v}
        record["still_open"] = json.dumps(still_open) if still_open else None
        return record

    def send(self, sock: DataSocket, closed_on_purpose: bool) -> None:
        try:
            if self.to_ask and (
                self.report is None or self.report.state in EARLY_ANSWERS
            ):
                report = sock.confirm_visit(
                    self.visit_id, self.browser_id, REPORT_TIMEOUT
                )
                if self.report is None or report.state is not VisitState.UNKNOWN:
                    self.report = report
            sock.store_record(VISIT_EVENTS, self.visit_id, self.to_record())
        except StorageConnectionError:
            self.storage_gone = True
        # Also if sent: that succeeds once even though the other end is gone
        if self.storage_gone and not closed_on_purpose:
            logging.getLogger("openwpm").error(
                "Visit event may be lost: %s", json.dumps(self.to_record())
            )
