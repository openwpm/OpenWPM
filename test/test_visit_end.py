"""The extension tells when the closed pages of a visit have settled."""

import itertools
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Generator

import pytest
from selenium.webdriver import Firefox

from openwpm.command_sequence import CommandSequence
from openwpm.commands import browser_commands
from openwpm.commands.browser_commands import (
    set_unused_process_grace,
    tab_restart_browser,
    wait_until_settled,
)
from openwpm.commands.types import BaseCommand
from openwpm.config import BrowserParamsInternal, ManagerParamsInternal
from openwpm.socket_interface import ClientSocket
from openwpm.storage.leveldb import LevelDbProvider
from openwpm.storage.sql_provider import SQLiteStorageProvider
from openwpm.task_manager import TaskManager
from openwpm.types import VisitId
from openwpm.utilities import db_utils

from .conftest import FullConfig, TaskManagerCreator
from .utilities import ServerUrls


class SettleCommand(BaseCommand):
    """Closes the page, and writes what is still open after `limit` s to `report`

    Loads `url` first and closes it at once, sooner than after a GetCommand.
    """

    def __init__(self, limit: float, report: Path, url: str | None = None) -> None:
        self.limit = limit
        self.report = report
        self.url = url

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParamsInternal,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        if self.url:
            webdriver.get(self.url)
        set_unused_process_grace(webdriver, browser_params, 1000)
        tab_restart_browser(webdriver)
        # Nobody waits for this answer.
        abandoned = {"action": "Settle", "request": 0, "visit_id": 1, "timeout": 0}
        extension_socket.send(abandoned)
        # As GetCommand sends it
        extension_socket.send(self.visit_id)
        still_open = wait_until_settled(
            extension_socket, VisitId(self.visit_id), self.limit
        )
        self.report.write_text(json.dumps(still_open))


def _config(params: FullConfig, extension_code: str) -> FullConfig:
    manager_params, browser_params = params
    manager_params.num_browsers = 1
    browser_params[0].http_instrument = True
    browser_params[0].custom_params["pre_instrumentation_code"] = extension_code
    return manager_params, browser_params[:1]


SLOW_LOOKUPS = """
const get = browser.tabs.get;
browser.tabs.get = async (tabId) => {
  await new Promise((resolve) => setTimeout(resolve, 8000));
  return get(tabId);
};
"""


def test_answer_waits_for_handlers(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
    tmp_path: Path,
) -> None:
    manager, db = task_manager_creator(_config(default_params, SLOW_LOOKUPS))
    early, late = tmp_path / "early.json", tmp_path / "late.json"
    with manager:
        sequence = CommandSequence(f"{server.base}/simple_a.html")
        sequence.get()
        sequence.append_command(SettleCommand(0.1, early))
        sequence.append_command(SettleCommand(20, late))
        manager.execute_command_sequence(sequence)
    assert set(json.loads(early.read_text())) == {
        "onBeforeSendHeaders handler",
        "onCompleted handler",
    }
    assert json.loads(late.read_text()) == []
    assert not db_utils.query_db(db, "SELECT * FROM incomplete_visits")


# Notes the tables of the records sent after the extension has said that nothing
# is open any more, or has finalized the visit.
WATCH_LATE_RECORDS = """
const { sendData } = browser.sockets;
const late = [];
let settled = false;
browser.sockets.sendData = (id, data, json) => {
  const message = json ? JSON.parse(data) : null;
  if (message?.action === "Settled") {
    settled = message.open.length === 0;
    browser.profileDirIO.writeFile("late.json", JSON.stringify(late));
  } else if (message?.[0] === "meta_information") {
    settled = message[1].action === "Finalize";
  } else if (settled && message?.[0] !== "EXT") {
    late.push(message[0]);
    browser.profileDirIO.writeFile("late.json", JSON.stringify(late));
  }
  return sendData(id, data, json);
};
"""


class LateRecordsCommand(BaseCommand):
    """Writes the tables of late records to `report`"""

    def __init__(self, report: Path) -> None:
        self.report = report

    def execute(
        self,
        webdriver: Firefox,
        browser_params: BrowserParamsInternal,
        manager_params: ManagerParamsInternal,
        extension_socket: ClientSocket,
    ) -> None:
        threading.Event().wait(5)
        late = Path(webdriver.capabilities["moz:profile"]) / "late.json"
        self.report.write_text(late.read_text())


SCRIPTS = {
    # Silent for longer than the extension takes for a sign that all is over
    "/records": """
        addEventListener("pagehide", () => {
          const start = Date.now();
          while (Date.now() - start < 600);
          for (let i = 0; i < 400; i++) {
            document.cookie;
            localStorage.setItem("key", i);
          }
        });""",
    "/frame": """
        const frame = document.createElement("iframe");
        frame.src = `http://127.0.0.1:${location.port}/records`;
        document.body.append(frame);""",
    "/slow-keepalive": """
        addEventListener("pagehide", () => fetch("/slow", { keepalive: true }));""",
    "/beacons": """
        addEventListener("pagehide", () => {
          for (let i = 0; i < 5; i++) navigator.sendBeacon("/answer");
        });""",
    "/silent-beacon": """
        addEventListener("pagehide", () => navigator.sendBeacon("/silent"));""",
    "/silent-keepalive": 'fetch("/silent", { keepalive: true });',
    "/silent-websocket": "new WebSocket(`ws://${location.host}/silent`);",
    "/slow-download": """
        addEventListener("load", () => {
          setTimeout(() => {
            location.href = "/drip?download";
          });
        });""",
    "/cancelled": """
        addEventListener("load", async () => {
          await new Promise((resolve) => setTimeout(resolve));
          fetch("/silent");
          fetch("/drip").then((response) => response.body.getReader().read());
          new Image().src = "/drip?image";
          new EventSource("/silent");
        });""",
    "/preconnect": """
        for (const rel of ["preconnect", "dns-prefetch", "prefetch", "preload"]) {
          const link = document.createElement("link");
          Object.assign(link, { rel, as: "fetch", href: `//127.0.0.1:${location.port}/` });
          document.head.append(link);
        }""",
    "/workers": """
        new Worker("/beat.js");
        new SharedWorker("/beat.js");""",
    "/beat.js": "setInterval(() => fetch('/'), 100);",
    "/service-worker": """
        const { serviceWorker } = navigator;
        serviceWorker.oncontrollerchange = () => {
          fetch("/answered");
          fetch("/unanswered");
          fetch("/passed-on");
          fetch("/ignored");
        };
        serviceWorker.register("/service-worker.js");""",
    "/service-worker.js": """
        onactivate = (event) => event.waitUntil(clients.claim());
        onfetch = (event) => {
          const answers = {
            "/answered": () => new Response(""),
            "/unanswered": () => new Promise(() => {}),
            "/passed-on": () => fetch(event.request),
          };
          const answer = answers[new URL(event.request.url).pathname];
          if (answer) {
            event.respondWith(answer());
          }
        };""",
    "/plain-worker": 'navigator.serviceWorker.register("/plain-worker.js");',
    "/plain-worker.js": "",
    "/slow-load": "document.write('<script src=/slow.js><\\/script>');",
    "/silent-worker": 'navigator.serviceWorker.register("/silent");',
    "/slow-setup": 'navigator.serviceWorker.register("/slow-setup.js");',
    "/slow-setup.js": """
        const pause = () => new Promise((resolve) => setTimeout(resolve, 1500));
        addEventListener("install", (event) => event.waitUntil(pause()));
        addEventListener("activate", (event) =>
          event.waitUntil(pause().then(() => fetch("/set-up"))),
        );""",
    "/retry": "const go = () => fetch('/').catch(() => {}).then(go); go();",
    "/embed-retry": """
        const frame = document.createElement("iframe");
        frame.src = `http://ads.test:${location.port}/retry`;
        document.body.append(frame);""",
    "/embed": """
        const frame = document.createElement("iframe");
        frame.src = `http://ads.test:${location.port}/`;
        document.body.append(frame);""",
    # Loads until the worker runs
    "/busy-worker": """
        document.write("<img src='/after-beat'>");
        navigator.serviceWorker.register("/busy-worker.js");""",
    "/busy-worker.js": "setInterval(() => fetch('/beat'), 50);",
    "/batching-worker": """
        navigator.serviceWorker.register("/batching-worker.js");
        navigator.serviceWorker.ready.then(({ active }) =>
          addEventListener("pagehide", () => active.postMessage("")),
        );""",
    "/batching-worker.js": """
        const pause = () => new Promise((resolve) => setTimeout(resolve, 2000));
        addEventListener("message", (event) => {
          event.waitUntil(pause().then(() => fetch("/batch")));
          pause().then(() => fetch("/timer"));
        });""",
    "/mail-link": """
        const frame = document.createElement("iframe");
        frame.src = "/mail";
        document.body.append(frame);""",
    "/quick-hops": 'fetch("/quick-hop", { keepalive: true });',
    "/silent-setup": 'navigator.serviceWorker.register("/silent-setup.js");',
    "/silent-setup.js": """
        const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
        addEventListener("install", (event) => {
          event.waitUntil(pause(4000));
          pause(4300).then(() => fetch("/after-setup"));
        });""",
    "/hops": 'fetch("/hop", { keepalive: true });',
    "/popup": 'addEventListener("pagehide", () => open("/"));',
    # Its origin is opaque, and so is that of the popup.
    "/opaque-popup": """
        const frame = document.createElement("iframe");
        frame.src = "data:text/html,<script>onpagehide = () => open('')<\\/script>";
        document.body.append(frame);""",
    "/": "",
}


WAITS = {"/answer": 0.3, "/quick-hop": 0.3, "/hop": 2, "/slow": 2, "/slow.js": 4}


class PageHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    stopped: threading.Event
    beat: threading.Event

    def do_GET(self) -> None:
        path, _, query = self.path.partition("?")
        self.close_connection = True
        if self.headers["If-None-Match"]:
            self.send_response(304)
            self.end_headers()
            return
        if path == "/silent":
            self.stopped.wait()
            return
        if path == "/beat":
            self.beat.set()
        if path == "/after-beat":
            self.beat.wait(30)
        self.stopped.wait(WAITS.get(path, 0))
        if path in ("/hop", "/quick-hop", "/mail"):
            target = "mailto:a@localhost"
            if path != "/mail":
                target = f"{path}?{int(query or 0) + 1}"
            self.send_response(302)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        if path == "/drip":
            if query == "download":
                self.send_header("Content-Disposition", "attachment; filename=drip")
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b"drip")
            self.stopped.wait()
            return
        script = SCRIPTS.get(path, "")
        is_page = not path.endswith(".js")
        body = f"<!doctype html><body><script>{script}</script>" if is_page else script
        self.send_header("Content-Type", "text/html" if is_page else "text/javascript")
        if path == "/plain-worker.js":
            self.send_header("ETag", '"1"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        self.do_GET()


@pytest.fixture
def pages() -> Generator[str, None, None]:
    PageHandler.stopped = threading.Event()
    PageHandler.beat = threading.Event()
    with ThreadingHTTPServer(("localhost", 0), PageHandler) as httpd:
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        yield f"http://localhost:{httpd.server_port}"
        PageHandler.stopped.set()
        httpd.shutdown()


def _visit(
    params: FullConfig,
    urls: list[str],
    last_sleep: int = 3,
    limit: float = 20,
    last_url: str | None = None,
) -> tuple[Path, list[list[str]], list[list[str]]]:
    """The database, and per page what was open at the limit and late records' tables"""
    manager_params, browser_params = _config(params, WATCH_LATE_RECORDS)
    browser_params[0].dns_instrument = True
    browser_params[0].navigation_instrument = True
    browser_params[0].storage_instrument = True
    browser_params[0].save_content = True
    browser_params[0].prefs["browser.download.dir"] = str(manager_params.data_directory)
    browser_params[0].prefs["browser.download.folderList"] = 2
    data_dir = manager_params.data_directory
    db = data_dir / "crawl-data.sqlite"
    manager = TaskManager(
        manager_params,
        browser_params,
        SQLiteStorageProvider(db),
        LevelDbProvider(data_dir / "content.ldb"),
    )
    reports = [data_dir / f"open{i}.json" for i in range(len(urls))]
    late = [data_dir / f"late{i}.json" for i in range(len(urls))]
    with manager:
        for url, report, late_report in zip(urls, reports, late, strict=True):
            sequence = CommandSequence(url)
            is_last = url == urls[-1]
            sequence.get(sleep=last_sleep if is_last else 3)
            settle = SettleCommand(limit, report, last_url if is_last else None)
            sequence.append_command(settle, timeout=60)
            sequence.append_command(LateRecordsCommand(late_report))
            manager.execute_command_sequence(sequence)
    assert not db_utils.query_db(db, "SELECT * FROM incomplete_visits")
    still_open, late_tables = (
        [json.loads(path.read_text()) for path in paths] for paths in (reports, late)
    )
    return db, still_open, late_tables


def _count(db: Path, query: str) -> int:
    [(count,)] = db_utils.query_db(db, f"SELECT COUNT(*) FROM {query}", as_tuple=True)
    assert isinstance(count, int)
    return count


@pytest.mark.parametrize("page", ["records", "frame"])
@pytest.mark.parametrize("instrument", ["js_instrument", "stealth_js_instrument"])
def test_records_of_closing_pages_come_first(
    default_params: FullConfig,
    xpi: None,
    pages: str,
    page: str,
    instrument: str,
) -> None:
    setattr(default_params[1][0], instrument, True)
    db, still_open, late = _visit(default_params, [f"{pages}/{page}"])
    assert still_open == [[]]
    assert late == [[]]
    assert _count(db, "storage_changes") == 400
    assert _count(db, "javascript WHERE symbol LIKE '%cookie'") == 400


def test_response_to_a_closed_page_comes_first(
    default_params: FullConfig, xpi: None, pages: str
) -> None:
    db, still_open, late = _visit(default_params, [f"{pages}/slow-keepalive"])
    assert still_open == [[]]
    assert late == [[]]
    assert _count(db, "http_responses WHERE url LIKE '%/slow'") == 1


def test_responses_to_the_beacons_of_a_closed_page_come_first(
    default_params: FullConfig, xpi: None, pages: str
) -> None:
    """They are lost if the page's process has to end earlier."""
    default_params[1][0].stealth_js_instrument = True
    db, still_open, late = _visit(default_params, [f"{pages}/beacons"])
    assert still_open == [[]]
    assert late == [[]]
    assert _count(db, "http_responses WHERE url LIKE '%/answer'") == 5


@pytest.mark.parametrize(
    "page", ["cancelled", "preconnect", "workers", "service-worker", "mail-link"]
)
def test_requests_that_end_with_their_page(
    default_params: FullConfig,
    xpi: None,
    pages: str,
    page: str,
) -> None:
    _, still_open, late = _visit(default_params, [f"{pages}/{page}"])
    assert still_open == [[]]
    assert late == [[]]


@pytest.mark.parametrize(
    "page, kind",
    [
        ("silent-beacon", "beacon request"),
        ("silent-keepalive", "xmlhttprequest request"),
        ("silent-websocket", "websocket request"),
        ("slow-download", "main_frame request"),
    ],
)
def test_request_without_an_end(
    default_params: FullConfig,
    xpi: None,
    pages: str,
    page: str,
    kind: str,
) -> None:
    """It holds up its own visit until the limit, but not the next one."""
    _, still_open, _ = _visit(default_params, [f"{pages}/{page}", f"{pages}/"], limit=5)
    assert still_open == [[kind], []]


def test_redirect_stays_with_its_visit(
    default_params: FullConfig, xpi: None, pages: str
) -> None:
    """Its 20 hops, 2 s each, go on during the second visit."""
    _, still_open, _ = _visit(default_params, [f"{pages}/hops", f"{pages}/"], limit=5)
    assert still_open == [["xmlhttprequest request"], []]


# Holds back the events of the hop after a redirect: until simple_c.html is
# requested those up to its headers, until simple_d.html the rest.
LATE_NEXT_HOP = """
const held = { "simple_c.html": [], "simple_d.html": [] };
browser.webRequest.onBeforeRequest.addListener(
  ({ url }) => {
    for (const page in held) {
      if (url.endsWith(page)) {
        held[page].splice(0).forEach((deliver) => deliver());
      }
    }
  },
  { urls: ["<all_urls>"] },
);
for (const [name, page] of [
  ["onBeforeRequest", "simple_c.html"],
  ["onBeforeSendHeaders", "simple_c.html"],
  ["onHeadersReceived", "simple_d.html"],
  ["onCompleted", "simple_d.html"],
]) {
  const event = browser.webRequest[name];
  const addListener = event.addListener.bind(event);
  event.addListener = (listener, ...rest) =>
    addListener((details) => {
      if (details.url.endsWith("?next-hop")) {
        held[page].push(() => listener(details));
        return {};
      }
      return listener(details);
    }, ...rest);
}
"""


def test_late_next_hop_stays_with_its_visit(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
    tmp_path: Path,
) -> None:
    """Also after a later visit has settled, and it holds up no later visit."""
    manager, db = task_manager_creator(_config(default_params, LATE_NEXT_HOP))
    target = "/test_pages/simple_a.html%3Fnext-hop"
    urls = [f"{server.base_nopath}/MAGIC_REDIRECT/?dst={target}"]
    urls += [f"{server.base}/simple_{page}.html" for page in "bcd"]
    reports = [tmp_path / f"open{i}.json" for i in range(len(urls))]
    with manager:
        for url, report in zip(urls, reports, strict=True):
            sequence = CommandSequence(url)
            sequence.get()
            sequence.append_command(SettleCommand(5, report), timeout=60)
            manager.execute_command_sequence(sequence)
    assert [json.loads(report.read_text()) for report in reports] == [[]] * 4
    [redirect] = db_utils.query_db(db, "SELECT visit_id FROM http_redirects")
    for table in ["http_requests", "http_responses"]:
        query = f"SELECT visit_id FROM {table} WHERE url LIKE '%?next-hop'"
        [hop] = db_utils.query_db(db, query)
        assert hop["visit_id"] == redirect["visit_id"], table


def test_redirects_do_not_hold_up_the_next_visit(
    default_params: FullConfig, xpi: None, pages: str
) -> None:
    default_params[1][0].prefs["network.http.redirection-limit"] = 1000
    urls = [f"{pages}/quick-hops", f"{pages}/"]
    _, still_open, _ = _visit(default_params, urls, limit=5)
    assert still_open[1] == []


def test_requests_of_the_extension_do_not_count(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    pages: str,
    tmp_path: Path,
) -> None:
    code = f"""
browser.webRequest.onCompleted.addListener(
  () => fetch("{pages}/silent"),
  {{ urls: ["<all_urls>"], types: ["main_frame"] }},
);
"""
    manager, _ = task_manager_creator(_config(default_params, code))
    report = tmp_path / "open.json"
    with manager:
        sequence = CommandSequence(f"{pages}/")
        sequence.get()
        sequence.append_command(SettleCommand(5, report))
        manager.execute_command_sequence(sequence)
    assert json.loads(report.read_text()) == []


def test_update_check_of_a_service_worker_comes_first(
    default_params: FullConfig, xpi: None, pages: str
) -> None:
    """Firefox requests the worker's script again 1 s after the second page."""
    page = f"{pages}/plain-worker"
    db, still_open, late = _visit(default_params, [page, f"{page}?2"], last_sleep=0)
    assert still_open == [[], []]
    assert late == [[], []]
    assert _count(db, "http_requests WHERE url LIKE '%/plain-worker.js'") == 2


def test_update_check_after_a_slow_load_comes_first(
    default_params: FullConfig, xpi: None, pages: str
) -> None:
    """Firefox checks after the navigation, and again after the load."""
    urls = [f"{pages}/plain-worker", f"{pages}/"]
    slow = f"{pages}/slow-load"
    db, still_open, late = _visit(default_params, urls, last_sleep=0, last_url=slow)
    assert still_open == [[], []]
    assert late == [[], []]
    assert _count(db, "http_requests WHERE url LIKE '%/plain-worker.js'") >= 3


def test_page_with_a_service_worker_settles_soon(
    default_params: FullConfig, xpi: None, pages: str
) -> None:
    """Its update check, answered with 304, is over before it closes."""
    urls = [f"{pages}/plain-worker", f"{pages}/"]
    db, still_open, late = _visit(default_params, urls, limit=4)
    assert still_open == [[], []]
    assert late == [[], []]
    assert _count(db, "http_requests WHERE url LIKE '%/plain-worker.js'") == 2


def test_error_while_settling_is_logged_and_answered(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    pages: str,
    tmp_path: Path,
) -> None:
    code = """
browser.pageWindows.count = async () => {
  throw new Error("Firefox has changed");
};
"""
    params = _config(default_params, code)
    manager, db = task_manager_creator(params)
    report = tmp_path / "open.json"
    with manager:
        sequence = CommandSequence(f"{pages}/")
        sequence.get()
        sequence.append_command(SettleCommand(1, report))
        manager.execute_command_sequence(sequence)
    assert json.loads(report.read_text()) == ["unknown"]
    assert "Firefox has changed" in params[0].log_path.read_text()
    assert not db_utils.query_db(db, "SELECT * FROM incomplete_visits")


def test_setup_of_a_service_worker_comes_first(
    default_params: FullConfig, xpi: None, pages: str
) -> None:
    db, still_open, late = _visit(default_params, [f"{pages}/slow-setup"], last_sleep=0)
    assert still_open == [[]]
    assert late == [[]]
    assert _count(db, "http_requests WHERE url LIKE '%/set-up'") == 1


def test_first_request_after_a_silent_setup_comes_first(
    default_params: FullConfig, xpi: None, pages: str
) -> None:
    urls = [f"{pages}/silent-setup"]
    db, still_open, late = _visit(default_params, urls, last_sleep=0)
    assert still_open == [[]]
    assert late == [[]]
    assert _count(db, "http_requests WHERE url LIKE '%/after-setup'") == 1


def test_registration_without_a_worker_holds_up_one_visit(
    default_params: FullConfig, xpi: None, pages: str
) -> None:
    """It also has none after its script has arrived, until that is stored."""
    _, still_open, _ = _visit(
        default_params, [f"{pages}/silent-worker", f"{pages}/"], limit=5
    )
    assert still_open == [["service worker registration", "script request"], []]


@pytest.mark.parametrize("page", ["popup", "opaque-popup"])
def test_window_opened_while_closing_is_open(
    default_params: FullConfig, xpi: None, pages: str, page: str
) -> None:
    _, still_open, _ = _visit(default_params, [f"{pages}/{page}"], limit=5)
    assert still_open == [["window"]]


def test_visits_end_with_all_their_records_and_no_others(
    default_params: FullConfig, task_manager_creator: TaskManagerCreator, pages: str
) -> None:
    manager_params, browser_params = _config(default_params, WATCH_LATE_RECORDS)
    browser_params[0].dns_instrument = True
    browser_params[0].navigation_instrument = True
    browser_params[0].storage_instrument = True
    browser_params[0].stealth_js_instrument = True
    manager, db = task_manager_creator((manager_params, browser_params))
    report = manager_params.data_directory / "late.json"
    # Not the origin of a service worker, whose registration stays.
    empty_page = f"{pages.replace('localhost', '127.0.0.1')}/?empty"
    busy = [
        "frame",
        "slow-keepalive",
        "silent-beacon",
        "cancelled",
        "workers",
        "busy-worker",
        "popup",
    ]
    with manager:
        for page in busy:
            manager.get(f"{pages}/{page}", sleep=3)
            manager.get(empty_page, sleep=1)
        sequence = CommandSequence(empty_page)
        sequence.get()
        sequence.append_command(LateRecordsCommand(report))
        manager.execute_command_sequence(sequence)

    assert not db_utils.query_db(db, "SELECT * FROM incomplete_visits")
    assert json.loads(report.read_text()) == []
    assert _count(
        db,
        "http_requests NATURAL JOIN site_visits"
        " WHERE url LIKE '%/beat' AND site_url LIKE '%/busy-worker'",
    )
    empty = f"SELECT visit_id FROM site_visits WHERE site_url = '{empty_page}'"
    for table in ("http_requests", "http_responses"):
        assert db_utils.query_db(
            db,
            f"SELECT DISTINCT url FROM {table} WHERE visit_id IN ({empty})"
            " AND url NOT LIKE '%/favicon.ico'",
            as_tuple=True,
        ) == [(empty_page,)]
    for table in ("http_requests", "http_responses", "javascript", "storage_changes"):
        assert _count(db, f"{table} WHERE visit_id = -1") == 0, table
    assert _count(db, "storage_changes") == 400
    assert _count(db, "http_responses WHERE url LIKE '%/slow'") == 1
    [(slowest,)] = db_utils.query_db(
        db,
        "SELECT MAX(duration) FROM crawl_history WHERE command = 'CloseWindowsCommand'"
        f" AND visit_id IN ({empty})",
        as_tuple=True,
    )
    assert slowest < 5000


def test_script_without_an_end_does_not_reach_the_next_visit(
    default_params: FullConfig, task_manager_creator: TaskManagerCreator, pages: str
) -> None:
    """The frames of both sites belong to the same process."""
    manager_params, browser_params = _config(default_params, "")
    browser_params[0].stealth_js_instrument = True
    browser_params[0].prefs["network.dns.localDomains"] = "a.test,b.test,ads.test"
    manager, db = task_manager_creator((manager_params, browser_params))
    with manager:
        for _ in range(2):
            manager.get(f"{pages.replace('localhost', 'a.test')}/embed-retry", sleep=3)
            manager.get(f"{pages.replace('localhost', 'b.test')}/embed", sleep=0)
    assert not db_utils.any_command_failed(db)
    assert not db_utils.query_db(db, "SELECT * FROM incomplete_visits")
    assert (
        _count(
            db,
            "http_responses NATURAL JOIN site_visits"
            " WHERE url LIKE 'http://ads.test:%/' AND site_url LIKE '%/embed'",
        )
        == 2
    )


def test_service_worker_goes_on_after_its_page(
    default_params: FullConfig, task_manager_creator: TaskManagerCreator, pages: str
) -> None:
    """What it does later is lost if it is ended as soon as the page has settled."""
    manager, db = task_manager_creator(_config(default_params, ""))
    with manager:
        manager.get(f"{pages}/batching-worker", sleep=3)
        manager.get(f"{pages}/", sleep=0)
    for path in ("batch", "timer"):
        assert (
            _count(
                db,
                "http_responses NATURAL JOIN site_visits"
                f" WHERE url LIKE '%/{path}' AND site_url LIKE '%/batching-worker'",
            )
            == 1
        ), path


@pytest.mark.parametrize("fission", [True, False])
def test_only_without_fission_all_visits_wait_for_service_workers(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    pages: str,
    fission: bool,
) -> None:
    manager_params, browser_params = _config(default_params, "")
    browser_params[0].prefs["fission.autostart"] = fission
    manager, db = task_manager_creator((manager_params, browser_params))
    with manager:
        manager.get(f"{pages}/", sleep=0)
    [(duration,)] = db_utils.query_db(
        db,
        "SELECT duration FROM crawl_history WHERE command = 'CloseWindowsCommand'",
        as_tuple=True,
    )
    assert (duration > 5000) != fission


@pytest.mark.parametrize("fission", [True, False])
def test_process_that_is_left_restarts_the_browser(
    default_params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    pages: str,
    fission: bool,
) -> None:
    """No page is known to leave one with Fission, so the count is faked."""
    code = """
const { count } = browser.pageWindows;
browser.pageWindows.count = async (end) => ({ ...(await count(end)), processes: 1 });
"""
    manager_params, browser_params = _config(default_params, code)
    browser_params[0].prefs["fission.autostart"] = fission
    manager, db = task_manager_creator((manager_params, browser_params))
    with manager:
        manager.get(f"{pages}/", sleep=0)
        manager.get(f"{pages}/", sleep=0)
    log = manager_params.log_path.read_text()
    assert ("restart initiated" in log) == fission
    assert not db_utils.any_command_failed(db)
    assert not db_utils.query_db(db, "SELECT * FROM incomplete_visits")


def test_visit_goes_on_without_an_answer(
    default_params: FullConfig, task_manager_creator: TaskManagerCreator, pages: str
) -> None:
    code = """
const { count } = browser.pageWindows;
let isFirst = true;
browser.pageWindows.count = async (end) => {
  if (isFirst) {
    isFirst = false;
    await new Promise((resolve) => setTimeout(resolve, 18000)); // Too late
  }
  return count(end);
};
"""
    params = _config(default_params, code)
    manager, db = task_manager_creator(params)
    with manager:
        manager.get(f"{pages}/")
        manager.get(f"{pages}/")
    log = params[0].log_path.read_text()
    assert "goes on without an answer" in log
    assert "restart initiated" in log
    assert not db_utils.any_command_failed(db)
    assert not db_utils.query_db(db, "SELECT * FROM incomplete_visits")


@pytest.mark.pyonly
def test_missing_answer_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_commands, "SETTLE_ANSWER_TIMEOUT", 0.1)
    monkeypatch.setattr(browser_commands, "_settle_requests", itertools.count(1))
    client, extension = ClientSocket(), ClientSocket()
    client.sock, extension.sock = socket.socketpair()
    extension.send({"request": 0, "open": []})
    with pytest.raises(TimeoutError):
        wait_until_settled(client, VisitId(2), 0)
    extension.send({"request": 1, "open": []})  # Too late
    extension.send({"request": 2, "open": ["window"]})
    assert wait_until_settled(client, VisitId(2), 0) == ["window"]
