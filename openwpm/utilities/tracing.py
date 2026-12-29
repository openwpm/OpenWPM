"""OpenTelemetry spans and log records, for a local collector.

Spans are of visits and their commands and only the TaskManager's process exports
them. Every process exports what it logs. OpenTelemetry is imported lazily, as it
is installed only where somebody wants traces.
"""

import logging
import os
import queue
import re
import threading
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence

from ..errors import ConfigError
from ..types import BrowserId, VisitId

TIMEOUT = 2  # seconds for an export
CLOSE_TIMEOUT = 2  # seconds to send what is left
# The same for a child process. Theirs add up, and a BrowserManager exits on
# every restart
CHILD_CLOSE_TIMEOUT = 0.5
QUEUE_SIZE = 1000  # spans or log records
THREAD_NAME = "OpenWPM-tracing"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")


current_traceparent: ContextVar[Optional[str]] = ContextVar(
    "openwpm_traceparent", default=None
)
"""of the span that log records belong to"""
TRACEPARENT = re.compile("00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})")


def _endpoint(signal: str = "traces") -> str:
    """<signal> is traces or logs"""
    # The parser that requests connects with. Others read some URLs differently
    from urllib3.util import parse_url

    url = os.environ.get(f"OTEL_EXPORTER_OTLP_{signal.upper()}_ENDPOINT")
    if not url:
        base = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "http://localhost:4318"
        url = base.rstrip("/") + f"/v1/{signal}"
    error = ConfigError(
        "The OTLP endpoint must be http://localhost, 127.0.0.1 or [::1], with a "
        "port and path at most"
    )
    try:
        parsed = parse_url(url)
    except ValueError:
        raise error from None
    if (
        "\\" in url
        or parsed.scheme != "http"
        or parsed.host not in LOCAL_HOSTS
        or parsed.auth is not None
        or parsed.query is not None
        or parsed.fragment is not None
    ):
        raise error
    return parsed.url


def _from_elsewhere(record: logging.LogRecord) -> bool:
    return record.threadName != THREAD_NAME


def _session() -> Any:
    """Takes no headers from OTEL_* variables and follows no redirect"""
    import requests

    class Session(requests.Session):
        def request(self, method: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
            kwargs["headers"] = {"Content-Type": "application/x-protobuf"}
            kwargs["allow_redirects"] = False
            response = super().request(method, url, *args, **kwargs)
            if 300 <= response.status_code < 400:
                # The exporter would take it for a success
                raise requests.TooManyRedirects("The collector redirects")
            return response

    session = Session()
    session.trust_env = False  # No proxy, no credentials from ~/.netrc
    return session


def _resource(process: str) -> Any:
    from opentelemetry.sdk.resources import Resource

    version = (Path(__file__).parents[2] / "VERSION").read_text().strip()
    # Not Resource.create, which adds what the environment asks for
    return Resource({"service.name": f"openwpm-{process}", "service.version": version})


class _BackgroundExporter:
    """An exporter that hands the items to a thread, so that no caller waits"""

    def __init__(self, exporter: Any, what: str = "traces", item: str = "span") -> None:
        self._exporter = exporter
        self._what = what
        self._item = item
        self._queue: queue.Queue[Sequence[Any]] = queue.Queue(QUEUE_SIZE)
        self._warned: set[str] = set()
        self._report: Callable[[str], None] = logging.getLogger("openwpm").warning
        self._thread = threading.Thread(
            target=self._send, name=THREAD_NAME, daemon=True
        )
        self._starting = threading.Lock()

    def export(self, spans: Sequence[Any]) -> Any:
        from opentelemetry.sdk.trace.export import SpanExportResult

        try:
            self._queue.put_nowait(spans)
        except queue.Full:
            self._warn("the collector is too slow")
        except queue.ShutDown:
            self._warn(f"a {self._item} ended after the close")
        else:
            self._start()
        return SpanExportResult.SUCCESS

    def _start(self) -> None:
        """Not before there is something to do: a TaskManager whose start fails
        is never closed"""
        with self._starting:
            if self._thread.ident is None:
                self._thread.start()

    def _send(self) -> None:
        from opentelemetry import context

        while True:
            try:
                spans = self._queue.get()
            except queue.ShutDown:
                self._exporter.shutdown()
                return
            try:
                # An instrumented requests would otherwise trace every export
                key = context._SUPPRESS_INSTRUMENTATION_KEY
                context.attach(context.set_value(key, True))
                # The results of spans and log records are different enums
                if self._exporter.export(spans).name != "SUCCESS":
                    self._warn("the collector does not take them")
            except Exception as e:
                logging.getLogger("openwpm").debug("Export failed", exc_info=True)
                self._warn(type(e).__name__)

    def _warn(self, reason: str) -> None:
        """Each only once, or a dead collector would fill the log"""
        if reason not in self._warned:
            self._warned.add(reason)
            self._report(f"Losing {self._what}: {reason}")

    def stop(self, report: Optional[Callable[[str], None]] = None) -> None:
        """Takes no more, so that the thread ends once the queue is empty.
        Warnings go to <report> from now on."""
        self._report = report or self._report
        self._queue.shutdown()
        self._start()  # It shuts the wrapped exporter down

    def shutdown(self, deadline: Optional[float] = None) -> None:
        """Waits for what is left, until <deadline> of time.monotonic()"""
        self.stop()
        if deadline is None:
            deadline = time.monotonic() + CLOSE_TIMEOUT
        self._thread.join(max(0, deadline - time.monotonic()))
        if not self._thread.is_alive():
            return
        left = 1  # The one being sent
        # Discards the rest, so that the thread ends after that one
        try:
            while True:
                self._queue.get_nowait()
                left += 1
        except (queue.Empty, queue.ShutDown):
            self._report(
                f"{self._what.capitalize()} were not sent: "
                f"{left} {self._item}s are left"
            )

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


class LogHandler(logging.Handler):
    """Sends each record to the collector, with the span it was logged in"""

    def __init__(self, endpoint: str, process: str) -> None:
        super().__init__()
        from opentelemetry.exporter.otlp.proto.http import Compression
        from opentelemetry.exporter.otlp.proto.http.log_exporter import (
            OTLPLogExporter,
        )
        from opentelemetry.sdk.util.instrumentation import InstrumentationScope

        self.endpoint = endpoint
        exporter = OTLPLogExporter(
            endpoint=endpoint,
            timeout=TIMEOUT,
            compression=Compression.NoCompression,
            session=_session(),
        )
        logging.getLogger(OTLPLogExporter.__module__).addFilter(_from_elsewhere)
        self._resource = _resource(process)
        self._scope = InstrumentationScope("openwpm")
        self._sender = _BackgroundExporter(exporter, "logs", "record")

    def stop(self, report: Optional[Callable[[str], None]] = None) -> None:
        """Takes no more records, but goes on sending those it has"""
        logging.getLogger("openwpm").removeHandler(self)
        self._sender.stop(report)

    def finish(self, deadline: Optional[float] = None) -> None:
        """Stops and waits for what is left"""
        self.stop()
        self._sender.shutdown(deadline)

    def emit(self, record: logging.LogRecord) -> None:
        if record.pathname == __file__:  # About the export itself
            return
        try:
            self._sender.export([self._translate(record)])
        except Exception as e:  # noqa: BLE001 - handleError() prints to stderr
            self._sender._warn(type(e).__name__)

    def _translate(self, record: logging.LogRecord) -> Any:
        from opentelemetry.logs import LogRecord, SeverityNumber
        from opentelemetry.sdk.logs import ReadableLogRecord
        from opentelemetry.trace import TraceFlags

        def text(value: str) -> str:
            # Page data can hold lone surrogates, which protobuf refuses
            return value.encode("utf-8", "replace").decode()

        attributes: Dict[str, Any] = {
            "code.file.path": record.pathname,
            "code.function.name": record.funcName,
            "code.line.number": record.lineno,
            "thread.name": record.threadName,
            "process.pid": record.process,
        }
        if record.exc_info and record.exc_info[0] is not None:
            attributes["exception.type"] = record.exc_info[0].__name__
            attributes["exception.message"] = text(str(record.exc_info[1]))
            attributes["exception.stacktrace"] = text(
                logging.Formatter().formatException(record.exc_info)
            )
        log_record = LogRecord(
            timestamp=int(record.created * 1e9),
            severity_number=SeverityNumber(
                max(1, min(record.levelno // 10 * 4 + 1, 21))
            ),
            severity_text=record.levelname,
            body=text(record.getMessage()),
            attributes={k: v for k, v in attributes.items() if v is not None},
        )
        # The record of an extension message brings its own
        traceparent = getattr(record, "traceparent", current_traceparent.get())
        match = TRACEPARENT.fullmatch(str(traceparent))
        trace_id, span_id, flags = (
            (int(part, 16) for part in match.groups()) if match else (0, 0, 0)
        )
        # Set here: left to itself it takes the application's current span
        log_record.trace_id = trace_id
        log_record.span_id = span_id
        log_record.trace_flags = TraceFlags(flags)
        return ReadableLogRecord(log_record, self._resource, self._scope)


def restart_log_handler(process: str) -> Optional[LogHandler]:
    """For a forked process, which inherits the handler without its thread.

    Returns None if the parent does not export log records.
    """
    # A fork copies the context of the thread, which may be in a visit
    current_traceparent.set(None)
    logger = logging.getLogger("openwpm")
    for handler in logger.handlers:
        if isinstance(handler, LogHandler):
            name = "-".join(re.findall("[A-Z][a-z]+", process)).lower()
            new = LogHandler(handler.endpoint, name)
            logger.removeHandler(handler)
            logger.addHandler(new)
            return new
    return None


class Tracing:
    """A private tracer provider: the global one is left to the application"""

    def __init__(self) -> None:
        endpoint = _endpoint()
        self._logs_endpoint = _endpoint("logs")
        self._log_handler: Optional[LogHandler] = None
        try:
            # Only to fail here, if it is missing
            import opentelemetry.exporter.otlp.proto.http.log_exporter  # noqa: F401
            from opentelemetry.exporter.otlp.proto.http import Compression
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                OTLPSpanExporter,
            )
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        except ImportError as e:
            raise ConfigError(
                "ManagerParams.tracing needs the packages opentelemetry-sdk and "
                "opentelemetry-exporter-otlp-proto-http"
            ) from e

        exporter = OTLPSpanExporter(
            endpoint=endpoint,
            timeout=TIMEOUT,
            compression=Compression.NoCompression,
            session=_session(),
        )
        # The thread warns once instead of the exporter for every span
        logging.getLogger(OTLPSpanExporter.__module__).addFilter(_from_elsewhere)
        self._exporter = _BackgroundExporter(exporter)
        self.provider = TracerProvider(
            resource=_resource("task-manager"), shutdown_on_exit=False
        )
        processed: Any = self._exporter  # Duck-typed SpanExporter
        self.provider.add_span_processor(SimpleSpanProcessor(processed))
        self.tracer = self.provider.get_tracer("openwpm")

    def visit(self, visit_id: VisitId, browser_id: BrowserId, url: str) -> "VisitTrace":
        return VisitTrace(self.tracer, visit_id, browser_id, url)

    def start_logs(self) -> None:
        """Sends what is logged, also in processes forked later. Of every level, as
        the log file gets records below its level too.

        To be called once MPLogger has set up the logger.
        """
        if os.environ.get("OTEL_SDK_DISABLED", "").strip().lower() != "true":
            self._log_handler = LogHandler(self._logs_endpoint, "task-manager")
            logging.getLogger("openwpm").addHandler(self._log_handler)

    def close(self, report: Optional[Callable[[str], None]] = None) -> None:
        """Waits at most CLOSE_TIMEOUT for what is not sent yet. Warnings go to
        <report> instead of the logger."""
        deadline = time.monotonic() + CLOSE_TIMEOUT
        handler, self._log_handler = self._log_handler, None
        if handler:
            handler.stop(report)  # Sends while the spans are waited for
        self._exporter.stop(report)
        self._exporter.shutdown(deadline)
        if handler:
            handler.finish(deadline)


def _traceparent_of(span: Any) -> Optional[str]:
    from opentelemetry.trace import set_span_in_context
    from opentelemetry.trace.propagation.tracecontext import (
        TraceContextTextMapPropagator,
    )

    carrier: Dict[str, str] = {}
    TraceContextTextMapPropagator().inject(carrier, set_span_in_context(span))
    return carrier.get("traceparent")


class VisitTrace:
    """The span of a command sequence, and those of its commands and restarts"""

    def __init__(
        self, tracer: Any, visit_id: VisitId, browser_id: BrowserId, url: str
    ) -> None:
        from opentelemetry.context import Context
        from opentelemetry.trace import set_span_in_context

        self._tracer = tracer
        self._ids = {"openwpm.visit_id": visit_id, "openwpm.browser_id": browser_id}
        # An empty context: not the child of the application's current span
        self._span = tracer.start_span(
            "visit", context=Context(), attributes={**self._ids, "url.full": url}
        )
        self._context = set_span_in_context(self._span, Context())
        self._command: Optional[Any] = None
        self._error: Optional[str] = None
        """of the last command that did not succeed"""
        self.traceparent = _traceparent_of(self._span)
        current_traceparent.set(self.traceparent)

    def start_command(self, name: str) -> Optional[str]:
        """Returns the traceparent of the command's span"""
        self._command = self._tracer.start_span(
            name, context=self._context, attributes=self._ids
        )
        current_traceparent.set(_traceparent_of(self._command))
        return current_traceparent.get()

    def end_command(
        self, status: Optional[str] = None, error: Optional[str] = None
    ) -> None:
        """Without a status the command did not get to its end"""
        from opentelemetry.trace import StatusCode

        span, self._command = self._command, None
        current_traceparent.set(self.traceparent)
        if span is None:
            return
        if error is not None:
            error = error.strip()
        if status is not None:
            span.set_attribute("openwpm.command_status", status)
        if status != "ok":
            self._error = error
            span.set_status(StatusCode.ERROR, error)
        span.end()

    def restart(self, restart: Dict[str, Any]) -> None:
        """<restart> is the entry of visit_events.restarts that has just ended"""
        from opentelemetry.trace import StatusCode

        end = time.time_ns()
        span = self._tracer.start_span(
            "restart",
            context=self._context,
            start_time=end - restart["ms"] * 1_000_000,
            attributes={
                **self._ids,
                # The span has its own duration
                **{f"openwpm.{k}": v for k, v in restart.items() if k != "ms"},
            },
        )
        if not restart["ok"]:
            span.set_status(StatusCode.ERROR)
        span.end(end)

    def end(self, event: Dict[str, Any]) -> None:
        """<event> is the visit_events row"""
        from opentelemetry.trace import StatusCode

        self.end_command()
        self._span.set_attributes(
            {
                f"openwpm.{k}": v
                for k, v in event.items()
                # The span has its own times
                if v is not None and k not in ("started_at", "duration_ms")
            }
        )
        phase = event.get("failure_phase")
        if phase is not None:
            # For a command the detail is only its name
            text = self._error if phase == "command" else event.get("failure_detail")
            if text is not None:
                text = text.strip()
            self._span.set_status(
                StatusCode.ERROR, ": ".join(filter(None, [phase, text]))
            )
        self._span.end()
        current_traceparent.set(None)
