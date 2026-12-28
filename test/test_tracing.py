"""Traces, sent to a fake collector in this process."""

import json
import logging
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Generator, List

import pytest

from openwpm.browser_manager import BrowserManager, ExtensionSocket
from openwpm.command_sequence import CommandSequence
from openwpm.commands.types import BaseCommand
from openwpm.errors import ConfigError
from openwpm.types import BrowserId, VisitId
from openwpm.utilities import tracing

from .test_command_thread import Browser, RaiseCommand, SleepCommand

pytestmark = pytest.mark.pyonly


class Collector(ThreadingHTTPServer):
    """An OTLP/HTTP receiver that accepts, refuses, redirects or never answers"""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Receive)
        self.mode = "accept"
        self.requests: List[bytes] = []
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
        self.server.requests.append(body)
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
