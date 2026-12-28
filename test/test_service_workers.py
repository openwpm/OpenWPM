"""Service workers that go on after their page has gone."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Generator, List, Optional, Set, Tuple, Type

import pytest
from selenium.webdriver.support.expected_conditions import title_is
from selenium.webdriver.support.ui import WebDriverWait

from openwpm.command_sequence import CommandSequence
from openwpm.commands.browser_commands import EndServiceWorkersCommand
from openwpm.commands.types import BaseCommand
from openwpm.utilities import db_utils

from .conftest import FullConfig, TaskManagerCreator
from .utilities import ServerUrls


class NoWaitSequence(CommandSequence):
    def get_commands_with_timeout(self) -> List[Tuple[BaseCommand, int]]:
        return [
            (
                (EndServiceWorkersCommand(timeout=0), timeout)
                if isinstance(command, EndServiceWorkersCommand)
                else (command, timeout)
            )
            for command, timeout in super().get_commands_with_timeout()
        ]


class WaitForWorkerCommand(BaseCommand):
    def execute(self, webdriver, browser_params, manager_params, extension_socket):
        WebDriverWait(webdriver, 20).until(title_is("Ready"))


def _visit(
    url: str, sequence_class: Type[CommandSequence] = CommandSequence
) -> CommandSequence:
    """Without the wait, the visit can end before its worker has started"""
    sequence = sequence_class(url)
    sequence.get()
    sequence.append_command(WaitForWorkerCommand())
    return sequence


class LateScriptHandler(BaseHTTPRequestHandler):
    """Sends the worker's script only once /second is requested"""

    ready_after = "fetch('%s').then(() => (document.title = 'Ready'))"
    bodies = {
        "/first": "<script>navigator.serviceWorker.register('/worker.js');"
        f"{ready_after % '/registered'}</script>",
        "/second": f"<script>{ready_after % '/started'}</script>",
        "/worker.js": "setInterval(() => fetch('/?beat'), 100)",
    }
    # Answered only once the other path has been requested
    waits_for = {
        "/registered": "/worker.js",
        "/worker.js": "/second",
        "/started": "/?beat",
    }
    requested: Dict[str, threading.Event]

    def _requested(self, path: str) -> threading.Event:
        return self.requested.setdefault(path, threading.Event())

    def do_GET(self) -> None:
        self._requested(self.path).set()
        if self.path in self.waits_for:
            self._requested(self.waits_for[self.path]).wait(60)
        script = self.path == "/worker.js"
        self.send_response(200)
        self.send_header("Content-Type", "text/javascript" if script else "text/html")
        self.end_headers()
        self.wfile.write(self.bodies.get(self.path, "").encode())


@pytest.fixture
def late_script_server() -> Generator[str, None, None]:
    LateScriptHandler.requested = {}
    with ThreadingHTTPServer(("localhost", 0), LateScriptHandler) as httpd:
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        yield f"http://localhost:{httpd.server_port}"
        httpd.shutdown()


@pytest.fixture(params=["js_instrument", "stealth_js_instrument"])
def params(request: pytest.FixtureRequest, default_params: FullConfig) -> FullConfig:
    manager_params, browser_params = default_params
    manager_params.num_browsers = 1
    setattr(browser_params[0], request.param, True)
    browser_params[0].http_instrument = True
    return manager_params, browser_params[:1]


def _visits_with(db: Path, query_string: str) -> Set[Optional[int]]:
    """Which visits have a request with this query string, counted from 0.

    None is a request outside any visit.
    """
    starts = "SELECT visit_id FROM crawl_history WHERE command = 'InitializeCommand'"
    visits = [visit for visit, in db_utils.query_db(db, starts, as_tuple=True)]
    rows = db_utils.query_db(
        db,
        "SELECT DISTINCT visit_id FROM http_requests WHERE url LIKE ?",
        (f"%?{query_string}",),
        as_tuple=True,
    )
    return {visits.index(visit) if visit in visits else None for visit, in rows}


def test_worker_ends_with_its_visit(
    params: FullConfig, task_manager_creator: TaskManagerCreator, server: ServerUrls
) -> None:
    manager, db = task_manager_creator(params)
    with manager:
        for _ in range(2):
            manager.execute_command_sequence(
                _visit(f"{server.base}/service_worker_beats.html")
            )
            manager.get(f"{server.base}/simple_a.html")
    assert _visits_with(db, "beat") == {0, 2}
    # The registration stays.
    assert _visits_with(db, "controlled=true") == {2}


@pytest.mark.parametrize("state, registered", [("installing", set()), ("waiting", {2})])
def test_worker_that_is_not_active_ends_with_its_visit(
    params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    server: ServerUrls,
    state: str,
    registered: Set[int],
) -> None:
    manager, db = task_manager_creator(params)
    with manager:
        url = f"{server.base}/service_worker_not_active.html?{state}"
        manager.execute_command_sequence(_visit(url))
        manager.get(f"{server.base}/simple_a.html")
        manager.execute_command_sequence(_visit(url))
    assert _visits_with(db, f"reached={state}") == {0, 2}
    assert _visits_with(db, "not-active") == {0, 2}
    assert _visits_with(db, "registered=true") == registered
    # Firefox itself would take over 20 s.
    durations = (
        "SELECT duration FROM crawl_history WHERE command = 'EndServiceWorkersCommand'"
    )
    assert max(ms for ms, in db_utils.query_db(db, durations, as_tuple=True)) < 10000


def test_worker_with_late_script_ends_with_the_next_visit(
    params: FullConfig,
    task_manager_creator: TaskManagerCreator,
    late_script_server: str,
) -> None:
    manager, db = task_manager_creator(params)
    with manager:
        for page in ("first", "second"):
            manager.execute_command_sequence(_visit(f"{late_script_server}/{page}"))
        manager.get(f"{late_script_server}/third", sleep=3)
    assert _visits_with(db, "beat") == {1}


def test_visit_waits_for_unregistered_worker(
    params: FullConfig, task_manager_creator: TaskManagerCreator, server: ServerUrls
) -> None:
    manager, db = task_manager_creator(params)
    with manager:
        url = f"{server.base}/service_worker_beats.html?unregister"
        manager.execute_command_sequence(_visit(url))
        manager.get(f"{server.base}/simple_a.html")
    assert _visits_with(db, "beat") == {0}
    assert "s for the service workers of" in params[0].log_path.read_text()


def test_worker_outlasts_the_wait(
    params: FullConfig, task_manager_creator: TaskManagerCreator, server: ServerUrls
) -> None:
    """The visit still counts, and the worker does not reach the next one."""
    manager, db = task_manager_creator(params)
    with manager:
        url = f"{server.base}/service_worker_beats.html?unregister"
        manager.execute_command_sequence(_visit(url, NoWaitSequence))
        manager.get(f"{server.base}/simple_a.html", sleep=3)
    # Until the restart, it has no visit.
    assert _visits_with(db, "beat") - {None} == {0}
    assert "still run" in params[0].log_path.read_text()
    assert not db_utils.query_db(db, "SELECT * FROM incomplete_visits")
