"""Traces and log records, sent to a fake collector in this process."""

import json
import logging
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Generator, List

import pytest

from openwpm import mp_logger
from openwpm.browser_manager import BrowserManager, ExtensionSocket
from openwpm.command_sequence import CommandSequence
from openwpm.commands.types import BaseCommand
from openwpm.deploy_browsers.selenium_firefox import FirefoxLogInterceptor
from openwpm.errors import ConfigError
from openwpm.mp_logger import MPLogger
from openwpm.task_manager import TaskManager
from openwpm.types import BrowserId, VisitId
from openwpm.utilities import tracing
from openwpm.utilities.multiprocess_utils import Process

from .test_command_thread import Browser, RaiseCommand, SleepCommand
from .test_mp_logger import send_extension_log

pytestmark = pytest.mark.pyonly


class Collector(ThreadingHTTPServer):
    """An OTLP/HTTP receiver that accepts, refuses, redirects or never answers"""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Receive)
        self.mode = "accept"
        self.requests: List[bytes] = []
        self.log_requests: List[bytes] = []
        self.headers: List[dict[str, str]] = []
        self.arrived = threading.Semaphore(0)
        self.release = threading.Event()
        self.answered: List[bool] = []

    def resources(self) -> List[Any]:
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
            ExportTraceServiceRequest,
        )

        return [
            resource
            for body in self.requests
            for resource in ExportTraceServiceRequest.FromString(body).resource_spans
        ]

    def logs(self) -> List[Any]:
        """(service.name, record)"""
        from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
            ExportLogsServiceRequest,
        )

        return [
            (attributes(resource.resource)["service.name"], record)
            for body in self.log_requests
            for resource in ExportLogsServiceRequest.FromString(body).resource_logs
            for scope in resource.scope_logs
            for record in scope.log_records
        ]

    def wait_for_log(self, text: str) -> Any:
        while True:
            for service, record in self.logs():
                if text in record.body.string_value:
                    return service, record
            assert self.arrived.acquire(timeout=10), text

    def spans(self) -> List[Any]:
        return [
            span
            for resource in self.resources()
            for scope in resource.scope_spans
            for span in scope.spans
        ]


class _Receive(BaseHTTPRequestHandler):
    server: Collector

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        logs = self.path.endswith("/v1/logs")
        (self.server.log_requests if logs else self.server.requests).append(body)
        self.server.headers.append({k.lower(): v for k, v in self.headers.items()})
        self.server.arrived.release()
        if self.server.mode == "silent":
            self.server.answered.append(self.server.release.wait(10))
        self.send_response({"error": 500, "redirect": 307}.get(self.server.mode, 200))
        if self.server.mode == "redirect":
            self.send_header("Location", "/elsewhere")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_: Any) -> None:
        pass


def attributes(attributed: Any) -> dict[str, Any]:
    return {
        a.key: getattr(a.value, a.value.WhichOneof("value"))
        for a in attributed.attributes
    }


@pytest.fixture
def collector(monkeypatch: pytest.MonkeyPatch) -> Generator[Collector, None, None]:
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    with Collector() as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", url)
        yield server
        server.release.set()
        server.shutdown()
        thread.join()


@pytest.fixture
def new_tracing(
    collector: Collector,
) -> Generator[Callable[[], tracing.Tracing], None, None]:
    """Closes every instance, also if the test fails"""
    made: List[tracing.Tracing] = []

    def new() -> tracing.Tracing:
        made.append(tracing.Tracing())
        return made[-1]

    yield new
    collector.release.set()
    for traces in made:
        traces.close()
        traces._exporter._thread.join(10)


def warnings(caplog: pytest.LogCaptureFixture) -> List[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    "url",
    [
        "http://collector.example.com:4318",
        "http://10.0.0.1:4318",
        "https://localhost:4318",
        "local:4318",
        "http://user:secret@localhost:4318",
        # urlsplit reads 127.0.0.1, but urllib3 connects to the other host
        "http://192.0.2.1:9\\@127.0.0.1:4318",
        "http://localhost:4318?to=elsewhere",
        "http://localhost.example.com:4318",
    ],
)
def test_only_local_collectors(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", url)
    with pytest.raises(ConfigError):
        tracing.Tracing()


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_local_hosts(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", f"http://{host}:4318/otel/")
    assert tracing._endpoint() == f"http://{host}:4318/otel/v1/traces"


def test_nothing_from_the_environment_is_sent(
    collector: Collector,
    monkeypatch: pytest.MonkeyPatch,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    for name in ("OTEL_EXPORTER_OTLP_HEADERS", "OTEL_EXPORTER_OTLP_TRACES_HEADERS"):
        monkeypatch.setenv(name, "authorization=secret")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "user=somebody")
    monkeypatch.setenv("OTEL_EXPERIMENTAL_RESOURCE_DETECTORS", "*")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "other")
    # A proxy would take the spans off this machine
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    traces = new_tracing()
    traces.tracer.start_span("span").end()
    traces.close()

    assert "authorization" not in collector.headers[0]
    [resource] = collector.resources()
    assert attributes(resource.resource).keys() == {"service.name", "service.version"}


def test_redirects_are_not_followed(
    collector: Collector,
    caplog: pytest.LogCaptureFixture,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    collector.mode = "redirect"
    traces = new_tracing()
    traces.tracer.start_span("span").end()
    traces.close()
    assert len(collector.requests) == 1
    assert warnings(caplog) == ["Losing traces: the collector does not take them"]


def test_no_thread_until_a_span_ends(
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    """So that a TaskManager whose start fails leaves none behind"""
    traces = new_tracing()
    assert traces._exporter._thread.ident is None
    traces.tracer.start_span("span").end()
    assert traces._exporter._thread.ident is not None


def test_each_span_is_sent_by_itself_when_it_ends(
    collector: Collector,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    tracer = new_tracing().tracer
    for name in ("first", "second"):
        tracer.start_span(name).end()
        assert collector.arrived.acquire(timeout=10)
    assert [s.name for s in collector.spans()] == ["first", "second"]
    assert len(collector.requests) == 2


def test_ending_a_span_does_not_wait_for_the_collector(
    collector: Collector,
    monkeypatch: pytest.MonkeyPatch,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    collector.mode = "silent"
    monkeypatch.setattr(tracing, "TIMEOUT", 30)
    new_tracing().tracer.start_span("span").end()
    assert collector.arrived.acquire(timeout=10)
    assert not collector.answered


def test_full_queue_drops_spans_and_warns_once(
    collector: Collector,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    collector.mode = "silent"
    monkeypatch.setattr(tracing, "TIMEOUT", 30)
    monkeypatch.setattr(tracing, "QUEUE_SIZE", 1)
    traces = new_tracing()
    traces.tracer.start_span("sending").end()
    assert collector.arrived.acquire(timeout=10)
    for name in ("queued", "dropped", "dropped too"):
        traces.tracer.start_span(name).end()
    collector.release.set()
    traces.close()

    assert [s.name for s in collector.spans()] == ["sending", "queued"]
    assert warnings(caplog) == ["Losing traces: the collector is too slow"]


def test_close_does_not_wait_for_a_silent_collector(
    collector: Collector,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    collector.mode = "silent"
    monkeypatch.setattr(tracing, "TIMEOUT", 30)
    monkeypatch.setattr(tracing, "CLOSE_TIMEOUT", 0.05)
    traces = new_tracing()
    traces.tracer.start_span("sending").end()
    assert collector.arrived.acquire(timeout=10)
    for name in ("queued", "queued too"):
        traces.tracer.start_span(name).end()
    traces.close()

    assert not collector.answered
    assert warnings(caplog) == ["Traces were not sent: 3 spans are left"]
    collector.release.set()
    traces._exporter._thread.join(10)
    assert not traces._exporter._thread.is_alive()
    assert [s.name for s in collector.spans()] == ["sending"]


def test_exporter_is_shut_down_by_the_sending_thread(
    collector: Collector,
    monkeypatch: pytest.MonkeyPatch,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
        OTLPSpanExporter,
    )

    threads = []
    monkeypatch.setattr(
        OTLPSpanExporter,
        "shutdown",
        lambda _: threads.append(threading.current_thread().name),
    )
    new_tracing().close()

    assert threads == [tracing.THREAD_NAME]


def test_exports_are_not_instrumented(
    collector: Collector,
    monkeypatch: pytest.MonkeyPatch,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    from opentelemetry import context
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
        OTLPSpanExporter,
    )

    export = OTLPSpanExporter.export
    suppressed = []

    def probe(self: Any, spans: Any) -> Any:
        key = context._SUPPRESS_INSTRUMENTATION_KEY
        suppressed.append(context.get_value(key))
        return export(self, spans)

    monkeypatch.setattr(OTLPSpanExporter, "export", probe)
    traces = new_tracing()
    traces.tracer.start_span("span").end()
    traces.close()

    assert suppressed == [True]


def test_sending_goes_on_after_an_exception(
    collector: Collector,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
        OTLPSpanExporter,
    )

    export = OTLPSpanExporter.export

    def fail_first(self: Any, spans: Any) -> Any:
        if spans[0].name == "first":
            raise RuntimeError("the message")
        return export(self, spans)

    monkeypatch.setattr(OTLPSpanExporter, "export", fail_first)
    traces = new_tracing()
    for name in ("first", "second"):
        traces.tracer.start_span(name).end()
    traces.close()

    assert [s.name for s in collector.spans()] == ["second"]
    assert warnings(caplog) == ["Losing traces: RuntimeError"]


def test_spans_after_close_are_warned_about_once(
    collector: Collector,
    caplog: pytest.LogCaptureFixture,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    traces = new_tracing()
    traces.close()
    for _ in range(2):
        traces.tracer.start_span("late").end()

    assert not collector.requests
    assert warnings(caplog) == ["Losing traces: a span ended after the close"]


@pytest.mark.parametrize("mode", ["absent", "error"])
def test_failing_collector_is_warned_about_once(
    mode: str,
    collector: Collector,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    collector.mode = mode
    monkeypatch.setattr(tracing, "TIMEOUT", 0.2)  # No time to try again
    if mode == "absent":
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            port = unused.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", url)
    traces = new_tracing()
    for _ in range(3):
        traces.tracer.start_span("span").end()
    traces.close()

    assert warnings(caplog) == ["Losing traces: the collector does not take them"]


ERROR = 2  # STATUS_CODE_ERROR


def visit_trace(traces: tracing.Tracing) -> tracing.VisitTrace:
    return traces.visit(VisitId(7), BrowserId(1), "https://example.com")


def test_visit_spans(
    collector: Collector,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    traces = new_tracing()
    trace = visit_trace(traces)
    trace.start_command("GetCommand")
    trace.end_command("ok")
    trace.start_command("FinalizeCommand")
    trace.end_command("error", "the traceback's last line\n")
    trace.restart({"reason": "command_failed", "ms": 66_000, "ok": False})
    trace.end(
        {
            "failure_phase": "command",
            "failure_detail": "FinalizeCommand",
            "started_at": "2026-12-28",
            "drain_ms": None,
            "duration_ms": 5,
            "settle_ms": 3,
        }
    )
    traces.close()

    get, finalize, restart, visit = collector.spans()
    children = {s.parent_span_id for s in (get, finalize, restart)}
    assert children == {visit.span_id} and not visit.parent_span_id
    assert [(s.status.code, s.status.message) for s in collector.spans()] == [
        (0, ""),
        (ERROR, "the traceback's last line"),
        (ERROR, ""),
        (ERROR, "command: the traceback's last line"),
    ]
    assert attributes(get)["openwpm.visit_id"] == 7
    assert restart.end_time_unix_nano - restart.start_time_unix_nano == 66 * 10**9
    assert attributes(restart)["openwpm.reason"] == "command_failed"
    assert "openwpm.ms" not in attributes(restart)
    assert attributes(visit)["url.full"] == "https://example.com"
    assert attributes(visit)["openwpm.settle_ms"] == 3
    absent = {"openwpm.drain_ms", "openwpm.started_at", "openwpm.duration_ms"}
    assert not absent & attributes(visit).keys()


class SendCommand(BaseCommand):
    def execute(self, *args: Any) -> None:
        args[-1].send({"action": "Probe"})


@pytest.mark.parametrize("mode", ["accept", "silent"])
def test_visit_of_a_failing_command(
    mode: str,
    collector: Collector,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    collector.mode = mode
    monkeypatch.setattr(tracing, "CLOSE_TIMEOUT", 0.05 if mode == "silent" else 10)
    browser = Browser(tmp_path, monkeypatch)
    traces = browser.handle.tracing = new_tracing()
    with socket.create_server(("127.0.0.1", 0)) as extension:

        def connect(*_: Any) -> ExtensionSocket:  # Runs in the BrowserManager process
            client = ExtensionSocket()
            client.connect(*extension.getsockname())
            return client

        monkeypatch.setattr(BrowserManager, "_start_extension", connect)
        try:
            # Forks a BrowserManager with the extension above
            browser.handle.is_fresh = False
            assert browser.handle.restart_browser_manager(clear_profile=True)
            browser.run(SendCommand(), RaiseCommand(ValueError))
        finally:
            browser.handle.kill_browser_manager()
            traces.close()
        connection, _ = extension.accept()
        with connection, connection.makefile("rb") as received:
            messages = received.read()

    rows = browser.crawl_history()
    assert [r["command_status"] for r in rows] == ["ok", "ok", "error"]
    assert json.loads(rows[1]["arguments"]).keys() == {
        "visit_id",
        "browser_id",
        "start_time",
    }
    assert browser.task_manager.failure_count == 1
    if mode == "silent":
        return
    *commands, restart, visit = collector.spans()
    assert [s.name for s in commands] == [r["command"] for r in rows]
    assert commands[2].status.message == rows[2]["error"].strip()
    assert (restart.name, visit.name) == ("restart", "visit")
    assert attributes(restart)["openwpm.reason"] == "command_failed"
    assert visit.status.message == f"command: {rows[2]['error'].strip()}"
    traceparent = f"00-{visit.trace_id.hex()}-{visit.span_id.hex()}-"
    probe = f'{{"action": "Probe", "traceparent": "{traceparent}'
    assert probe.encode() in messages


def test_timed_out_command_says_so(
    collector: Collector,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    browser = Browser(tmp_path, monkeypatch)
    traces = browser.handle.tracing = new_tracing()
    sequence = CommandSequence("https://example.com")
    sequence.append_command(SleepCommand(), timeout=0)
    try:
        browser.task_manager._start_thread(browser.handle, sequence).join(30)
    finally:
        browser.handle.kill_browser_manager()
        traces.close()

    spans = {s.name: s for s in collector.spans()}
    assert spans["SleepCommand"].status.message == "timed out after 0 s"
    assert spans["visit"].status.message == "command: timed out after 0 s"


def test_command_span_ends_when_the_command_thread_fails(
    collector: Collector,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    browser = Browser(tmp_path, monkeypatch)
    traces = browser.handle.tracing = new_tracing()

    def store_record(table: str, *_: Any) -> None:
        if table == "crawl_history":
            raise RuntimeError("the message")

    browser.sock.store_record.side_effect = store_record
    try:
        browser.run()
    finally:
        browser.handle.kill_browser_manager()
        traces.close()

    # Sent in the order in which they ended: the command before the restart
    command, restart, visit = collector.spans()
    assert [command.name, restart.name] == ["InitializeCommand", "restart"]
    assert command.status.message == "RuntimeError: the message"
    assert command.end_time_unix_nano <= restart.start_time_unix_nano + 10**6
    assert visit.status.code == ERROR


def test_command_span_of_a_saved_visit_says_why_it_failed(
    collector: Collector,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    browser = Browser(tmp_path, monkeypatch)
    traces = browser.handle.tracing = new_tracing()

    def store_record(table: str, _: Any, record: Any) -> None:
        if table == "crawl_history" and record["command"] == "DumpProfileCommand":
            raise RuntimeError("the message")

    browser.sock.store_record.side_effect = store_record
    sequence = CommandSequence("https://example.com")
    sequence.dump_profile(tmp_path / "profile.tar", close_webdriver=True)
    try:
        browser.task_manager._start_thread(browser.handle, sequence).join(30)
    finally:
        browser.handle.kill_browser_manager()
        traces.close()

    spans = {s.name: s for s in collector.spans()}
    message = spans["DumpProfileCommand"].status.message
    assert message == "RuntimeError: the message"


def test_sdk_disabled_sends_nothing(
    collector: Collector,
    monkeypatch: pytest.MonkeyPatch,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    traces = new_tracing()
    visit_trace(traces).end({})
    traces.close()
    assert not collector.requests


def test_context_is_added_to_dicts_only() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        client = ExtensionSocket()
        client.traceparent = "00-ab-cd-01"
        client.connect(*server.getsockname())
        connection, _ = server.accept()
        message = {"action": "Finalize"}
        client.send(message)
        client.send(7)
        client.close()
        with connection, connection.makefile("rb") as received:
            data = received.read()
    assert b'{"action": "Finalize", "traceparent": "00-ab-cd-01"}' in data
    assert data.endswith(b"j7")
    assert message == {"action": "Finalize"}


@pytest.fixture
def log_all(caplog: pytest.LogCaptureFixture) -> logging.Logger:
    caplog.set_level(logging.DEBUG, "openwpm")
    return logging.getLogger("openwpm")


def test_log_records_carry_the_span_they_were_logged_in(
    collector: Collector,
    log_all: logging.Logger,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    from opentelemetry.sdk.trace import TracerProvider

    traces = new_tracing()
    traces.start_logs()
    application = TracerProvider().get_tracer("application")
    with application.start_as_current_span("not ours"):
        log_all.info("before \udcff")
    log_all.debug("a debug record")  # The log file gets it at every level
    trace = visit_trace(traces)
    log_all.info("in the visit")
    trace.start_command("GetCommand")
    log_all.info("in the %s", "command")
    extension = f"00-{'1' * 32}-{'2' * 16}-01"
    log_all.info("from the extension", extra={"traceparent": extension})
    log_all.info("from the extension, late", extra={"traceparent": None})
    trace.end_command("ok")
    try:
        raise ValueError("the message")
    except ValueError:
        log_all.error("after the command", exc_info=True)
    trace.end({})
    log_all.info("after the visit")
    traces.close()

    get, visit = collector.spans()
    records = [record for _, record in collector.logs()]
    assert [(r.body.string_value, r.span_id) for r in records] == [
        ("before ?", b""),
        ("a debug record", b""),
        ("in the visit", visit.span_id),
        ("in the command", get.span_id),
        ("from the extension", bytes.fromhex("2" * 16)),
        ("from the extension, late", b""),
        ("after the command", visit.span_id),
        ("after the visit", b""),
    ]
    assert records[3].trace_id == visit.trace_id
    error = records[6]
    assert (error.severity_text, error.severity_number) == ("ERROR", 17)
    assert attributes(error)["exception.type"] == "ValueError"
    assert "Traceback" in attributes(error)["exception.stacktrace"]
    assert attributes(error)["code.file.path"] == __file__
    assert not any(isinstance(h, tracing.LogHandler) for h in log_all.handlers)


def test_a_forked_process_sends_its_own_records(
    collector: Collector,
    log_all: logging.Logger,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    traces = new_tracing()
    traces.start_logs()
    trace = visit_trace(traces)  # A restart forks in a visit
    child = Process(name="StorageController", target=log_all.info, args=("in child",))
    child.start()
    child.join(30)
    trace.end({})
    traces.close()

    assert child.exitcode == 0
    service, record = collector.wait_for_log("in child")
    assert service == "openwpm-storage-controller"
    assert not record.span_id
    assert attributes(record)["process.pid"] == child.pid


def test_a_child_process_does_not_wait_long_for_the_collector(
    collector: Collector,
    log_all: logging.Logger,
    monkeypatch: pytest.MonkeyPatch,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    collector.mode = "silent"  # For 10 s
    monkeypatch.setattr(tracing, "TIMEOUT", 30)
    monkeypatch.setattr(tracing, "CLOSE_TIMEOUT", 30)
    monkeypatch.setattr(tracing, "CHILD_CLOSE_TIMEOUT", 0.05)
    new_tracing().start_logs()
    child = Process(name="StorageController", target=log_all.info, args=("in child",))
    child.start()
    child.join(8)

    assert child.exitcode == 0


def test_the_browser_manager_logs_in_the_command_span(
    collector: Collector,
    log_all: logging.Logger,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    traces = new_tracing()
    traces.start_logs()
    browser = Browser(tmp_path, monkeypatch)  # Forks the BrowserManager
    browser.handle.tracing = traces
    try:
        browser.run(SendCommand())
        # While the BrowserManager is alive, as a kill does not wait for it
        service, executing = collector.wait_for_log("COMMAND: <test.test_tracing.Send")
    finally:
        browser.handle.kill_browser_manager()
        traces.close()

    assert service == "openwpm-browser-manager"
    [command] = [s for s in collector.spans() if s.name == "SendCommand"]
    assert executing.span_id == command.span_id


def test_failing_to_send_logs_is_not_sent(
    collector: Collector,
    log_all: logging.Logger,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    collector.mode = "error"
    monkeypatch.setattr(tracing, "TIMEOUT", 0.2)  # No time to try again
    traces = new_tracing()
    traces.start_logs()
    log_all.info("first")
    log_all.info("second")
    traces.close()

    assert warnings(caplog) == ["Losing logs: the collector does not take them"]
    assert [r.body.string_value for _, r in collector.logs()] == ["first", "second"]


def test_close_waits_once_for_traces_and_logs(
    collector: Collector,
    log_all: logging.Logger,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    collector.mode = "silent"
    monkeypatch.setattr(tracing, "TIMEOUT", 30)
    monkeypatch.setattr(tracing, "CLOSE_TIMEOUT", 0.05)
    traces = new_tracing()
    traces.start_logs()
    traces.tracer.start_span("span").end()
    log_all.info("record")
    for _ in range(2):
        assert collector.arrived.acquire(timeout=10)
    traces.close()

    assert not collector.answered
    assert warnings(caplog) == [
        "Traces were not sent: 1 spans are left",
        "Logs were not sent: 1 records are left",
    ]


@pytest.mark.parametrize("mode", ["accept", "silent"])
def test_extension_messages_still_on_their_way_at_close(
    mode: str,
    collector: Collector,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_all: logging.Logger,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    collector.mode = mode
    monkeypatch.setattr(tracing, "TIMEOUT", 30)
    monkeypatch.setattr(tracing, "CLOSE_TIMEOUT", 0.05 if mode == "silent" else 10)
    # Which the warnings of the close are written in spite of
    logger = MPLogger(tmp_path / "openwpm.log", log_level_file=logging.ERROR)
    process, drain = logger._process_record, logger._server.drain
    closing = threading.Event()

    def late(obj: Any) -> None:
        if isinstance(obj, list):  # From the extension
            closing.wait(10)
        process(obj)

    def draining(timeout: float) -> bool:
        closing.set()
        return drain(timeout)

    monkeypatch.setattr(logger, "_process_record", late)
    monkeypatch.setattr(logger._server, "drain", draining)
    manager = TaskManager.__new__(TaskManager)
    manager.closing = False
    manager.logging_server = logger
    manager.tracing = new_tracing()
    manager.tracing.start_logs()

    def shut_down_components(*_: Any) -> None:
        send_extension_log(logger.logger_address, "on its way").close()

    monkeypatch.setattr(manager, "_shutdown_components", shut_down_components)
    manager._shutdown_manager()

    if mode == "accept":
        collector.wait_for_log("on its way")
    else:  # What closing the traces logs is in the file
        assert "were not sent" in (tmp_path / "openwpm.log").read_text()


def test_stuck_log_listener_does_not_hang_the_close(
    collector: Collector,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_all: logging.Logger,
    new_tracing: Callable[[], tracing.Tracing],
    capsys: pytest.CaptureFixture[str],
) -> None:
    collector.mode = "silent"
    monkeypatch.setattr(tracing, "TIMEOUT", 30)
    monkeypatch.setattr(tracing, "CLOSE_TIMEOUT", 0.05)
    monkeypatch.setattr(mp_logger, "CLOSE_TIMEOUT", 0.1)
    stuck, release = threading.Event(), threading.Event()

    def block(*_: Any) -> None:  # With the console handler's lock, as if in emit()
        console_lock = log_all.handlers[0].lock
        assert console_lock is not None
        with console_lock:
            stuck.set()
            release.wait(30)

    monkeypatch.setattr(MPLogger, "_process_record", block)
    manager = TaskManager.__new__(TaskManager)
    manager.closing = False
    manager.logging_server = MPLogger(tmp_path / "openwpm.log")
    manager.tracing = new_tracing()
    manager.tracing.start_logs()
    monkeypatch.setattr(manager, "_shutdown_components", lambda *_: None)
    log_all.debug("a record")
    closer = threading.Thread(target=manager._shutdown_manager, daemon=True)
    try:
        assert stuck.wait(10)
        closer.start()
        closer.join(10)
        assert not closer.is_alive()
    finally:
        release.set()
    assert "Logs were not sent" in capsys.readouterr().err


def driver_line(browser_id: BrowserId, line: str) -> None:
    interceptor = FirefoxLogInterceptor(browser_id)
    with interceptor.log_output as log_output:
        log_output.write(line + "\\n")
    interceptor.start()  # A thread of its own, as beside a real browser
    interceptor.join(10)


class DriverLineCommand(BaseCommand):
    def execute(self, *args: Any) -> None:
        driver_line(self.browser_id, "during the command")


def test_driver_lines_are_in_the_command_span(
    collector: Collector,
    log_all: logging.Logger,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new_tracing: Callable[[], tracing.Tracing],
) -> None:
    traces = new_tracing()
    traces.start_logs()
    browser = Browser(tmp_path, monkeypatch)
    browser.handle.tracing = traces
    try:
        driver_line(BrowserId(1), "outside a command")
        browser.run(DriverLineCommand())
        _, during = collector.wait_for_log("driver: during the command")
    finally:
        browser.handle.kill_browser_manager()
        traces.close()

    _, outside = collector.wait_for_log("driver: outside a command")
    [command] = [s for s in collector.spans() if s.name == "DriverLineCommand"]
    assert during.span_id == command.span_id
    assert not outside.span_id


def test_extension_messages_bring_their_span(
    collector: Collector, tmp_path: Path, new_tracing: Callable[[], tracing.Tracing]
) -> None:
    logger = MPLogger(tmp_path / "openwpm.log")
    traces = new_tracing()
    traces.start_logs()
    trace = visit_trace(traces)  # Not what the message is about
    message = {"level": 20, "pathname": "FirefoxExtension", "lineno": 1, "args": None}
    message |= {"exc_info": None, "func": None}
    traceparent = f"00-{'1' * 32}-{'2' * 16}-01"
    for text, sent in [("in a visit", {"traceparent": traceparent}), ("between", {})]:
        message |= {"msg": text}
        logger._handle_extension_log(["EXT", json.dumps(message | sent)])
    trace.end({})
    traces.close()
    logger.close()

    records = [record for _, record in collector.logs()]
    assert [r.span_id for r in records] == [bytes.fromhex("2" * 16), b""]
