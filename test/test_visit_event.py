"""The visit_events rows of crawls with real browsers."""

import json
from pathlib import Path
from typing import Any

import psutil
from selenium.webdriver import Firefox

from openwpm.command_sequence import CommandSequence
from openwpm.commands.types import BaseCommand
from openwpm.config import BrowserParamsInternal, ManagerParamsInternal
from openwpm.socket_interface import ClientSocket
from openwpm.storage.leveldb import LevelDbProvider
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.task_manager import TaskManager
from openwpm.utilities import db_utils

from .conftest import FullConfig
from .test_tracing import (  # noqa: F401
    Collector,
    attributes,
    collector,
)
from .test_visit_end import pages  # noqa: F401
from .utilities import ServerUrls

Row = dict[str, Any]

HUNG_LOOKUPS = """
browser.tabs.get = () => new Promise(() => {});
"""


class KillBrowserCommand(BaseCommand):
    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParamsInternal,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        psutil.Process(webdriver.capabilities["moz:processID"]).kill()
        _ = webdriver.title  # fails


def _crawl(params: FullConfig, sequences: list[CommandSequence]) -> Path:
    manager_params, browser_params = params
    manager_params.num_browsers = 1
    data_dir = manager_params.data_directory
    db = data_dir / "crawl-data.sqlite"
    manager = TaskManager(
        manager_params,
        browser_params[:1],
        SQLiteStorageProvider(db),
        LevelDbProvider(data_dir / "content.ldb"),
    )
    with manager:
        for sequence in sequences:
            manager.execute_command_sequence(sequence)
    return db


def _events(db: Path) -> list[Row]:
    query = "SELECT * FROM visit_events ORDER BY started_at"
    return [dict(row) for row in db_utils.query_db(db, query)]


def _rows_per_table(db: Path, visit_id: int) -> dict[str, int]:
    query = (
        "SELECT m.name FROM sqlite_master m, pragma_table_info(m.name) c "
        "WHERE c.name = 'visit_id' AND m.name NOT IN "
        "('visit_events', 'incomplete_visits')"
    )
    counts = {}
    for (table,) in db_utils.query_db(db, query, as_tuple=True):
        [(count,)] = db_utils.query_db(
            db,
            f"SELECT COUNT(*) FROM {table} WHERE visit_id = ?",
            (visit_id,),
            as_tuple=True,
        )
        if count:
            counts[str(table)] = int(str(count))
    return counts


def test_good_visit(default_params: FullConfig, xpi: None, server: ServerUrls) -> None:
    browser_params = default_params[1][0]
    browser_params.http_instrument = True
    browser_params.js_instrument = True
    browser_params.storage_instrument = True
    browser_params.save_content = True
    sequence = CommandSequence(f"{server.base}/simple_a.html")
    sequence.get()
    db = _crawl(default_params, [sequence])

    [event] = _events(db)
    assert event["failure_phase"] is None and event["restarts"] is None
    records = json.loads(event["records"])
    assert records == _rows_per_table(db, event["visit_id"])
    assert {"site_visits", "crawl_history", "http_requests"} <= records.keys()
    assert event["files"] > 0 and event["file_bytes"] > 0
    assert event["lost"] is None
    assert event["duration_ms"] >= event["storage_finalize_ms"]
    assert event["confirm_ms"] is not None and event["drain_ms"] is None


def test_traced_visit(
    default_params: FullConfig,
    xpi: None,
    server: ServerUrls,
    collector: Collector,  # noqa: F811
) -> None:
    default_params[0].tracing = True
    sequence = CommandSequence(f"{server.base}/simple_a.html")
    sequence.get()
    db = _crawl(default_params, [sequence])

    [event] = _events(db)
    assert event["failure_phase"] is None
    query = "SELECT command, command_status, arguments FROM crawl_history"
    history = db_utils.query_db(db, query)
    assert {row["command_status"] for row in history} == {"ok"}
    assert not any("traceparent" in str(row["arguments"]) for row in history)
    *commands, visit = collector.spans()
    assert [s.name for s in commands] == [row["command"] for row in history]
    assert attributes(visit)["openwpm.visit_id"] == event["visit_id"]


def test_killed_browser(
    default_params: FullConfig, xpi: None, server: ServerUrls
) -> None:
    default_params[1][0].http_instrument = True
    killed = CommandSequence(f"{server.base}/simple_a.html")
    killed.get()
    killed.append_command(KillBrowserCommand())
    next_visit = CommandSequence(f"{server.base}/simple_a.html")
    next_visit.get()
    db = _crawl(default_params, [killed, next_visit])

    failed, good = _events(db)
    assert failed["failure_phase"] == "command"
    assert failed["failure_detail"] == "KillBrowserCommand"
    [restart] = json.loads(failed["restarts"])
    assert (restart["reason"], restart["ok"]) == ("command_failed", True)
    records = json.loads(failed["records"])
    assert records == _rows_per_table(db, failed["visit_id"])
    assert records["http_requests"]
    assert good["failure_phase"] is None and good["restarts"] is None


def test_endless_beacon_is_still_open(
    default_params: FullConfig, xpi: None, pages: str  # noqa: F811
) -> None:
    default_params[1][0].http_instrument = True
    sequence = CommandSequence(f"{pages}/silent-beacon")
    sequence.get()
    db = _crawl(default_params, [sequence])

    [event] = _events(db)
    assert event["failure_phase"] is None
    assert json.loads(event["still_open"]) == {"close": {"beacon request": 1}}
    assert event["settle_ms"] >= 7000, "CloseWindowsCommand waits out its limit"


def test_hung_handlers_are_unfinished(
    default_params: FullConfig, xpi: None, server: ServerUrls
) -> None:
    default_params[1][0].http_instrument = True
    default_params[1][0].custom_params["pre_instrumentation_code"] = HUNG_LOOKUPS
    sequence = CommandSequence(f"{server.base}/simple_a.html")
    sequence.get()
    db = _crawl(default_params, [sequence])

    [event] = _events(db)
    assert set(json.loads(event["unfinished_handlers"])) == {
        "onBeforeSendHeaders",
        "onCompleted",
    }
    assert "onCompleted handler" in json.loads(event["still_open"])["close"]
