"""OpenTelemetry spans of visits and their commands, for a local collector.

Only the TaskManager's process exports. OpenTelemetry is imported lazily, as it is installed only where somebody wants
traces.
"""

import logging
import os
import queue
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from ..errors import ConfigError
from ..types import BrowserId, VisitId

TIMEOUT = 2  # seconds for an export
CLOSE_TIMEOUT = 2  # seconds to send what is left
QUEUE_SIZE = 1000  # spans
THREAD_NAME = "OpenWPM-tracing"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")


def _endpoint() -> str:
    # The parser that requests connects with. Others read some URLs differently
    from urllib3.util import parse_url

    url = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    if not url:
        base = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "http://localhost:4318"
        url = base.rstrip("/") + "/v1/traces"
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


class _BackgroundExporter:
    """A SpanExporter that hands the spans to a thread, so that no caller waits"""

    def __init__(self, exporter: Any) -> None:
        self._exporter = exporter
        self._queue: queue.Queue[Sequence[Any]] = queue.Queue(QUEUE_SIZE)
        self._warned: set[str] = set()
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
            self._warn("a span ended after the close")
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
        from opentelemetry.sdk.trace.export import SpanExportResult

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
                if self._exporter.export(spans) is not SpanExportResult.SUCCESS:
                    self._warn("the collector does not take them")
            except Exception as e:
                logging.getLogger("openwpm").debug("Export failed", exc_info=True)
                self._warn(type(e).__name__)

    def _warn(self, reason: str) -> None:
        """Each only once, or a dead collector would fill the log"""
        if reason not in self._warned:
            self._warned.add(reason)
            logging.getLogger("openwpm").warning("Losing traces: %s", reason)

    def shutdown(self) -> None:
        self._queue.shutdown()
        self._start()  # It shuts the wrapped exporter down
        self._thread.join(CLOSE_TIMEOUT)
        if not self._thread.is_alive():
            return
        left = 1  # The one being sent
        # Discards the rest, so that the thread ends after that one
        try:
            while True:
                self._queue.get_nowait()
                left += 1
        except (queue.Empty, queue.ShutDown):
            logging.getLogger("openwpm").warning(
                "Traces were not sent: %d spans are left", left
            )

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


class Tracing:
    """A private tracer provider: the global one is left to the application"""

    def __init__(self) -> None:
        endpoint = _endpoint()
        try:
            import requests
            from opentelemetry.exporter.otlp.proto.http import Compression
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                OTLPSpanExporter,
            )
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        except ImportError as e:
            raise ConfigError(
                "ManagerParams.tracing needs the packages opentelemetry-sdk and "
                "opentelemetry-exporter-otlp-proto-http"
            ) from e

        class Session(requests.Session):
            """Takes no headers from OTEL_* variables and follows no redirect"""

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
        exporter = OTLPSpanExporter(
            endpoint=endpoint,
            timeout=TIMEOUT,
            compression=Compression.NoCompression,
            session=session,
        )
        # The thread warns once instead of the exporter for every span
        logging.getLogger(OTLPSpanExporter.__module__).addFilter(_from_elsewhere)
        version = (Path(__file__).parents[2] / "VERSION").read_text().strip()
        # Not Resource.create, which adds what the environment asks for
        resource = Resource(
            {"service.name": "openwpm-task-manager", "service.version": version}
        )
        self._exporter = _BackgroundExporter(exporter)
        self.provider = TracerProvider(resource=resource, shutdown_on_exit=False)
        processed: Any = self._exporter  # Duck-typed SpanExporter
        self.provider.add_span_processor(SimpleSpanProcessor(processed))
        self.tracer = self.provider.get_tracer("openwpm")

    def visit(self, visit_id: VisitId, browser_id: BrowserId, url: str) -> "VisitTrace":
        return VisitTrace(self.tracer, visit_id, browser_id, url)

    def close(self) -> None:
        """Waits at most CLOSE_TIMEOUT for the spans not sent yet"""
        self._exporter.shutdown()


class VisitTrace:
    """The span of a command sequence, and those of its commands and restarts"""

    def __init__(
        self, tracer: Any, visit_id: VisitId, browser_id: BrowserId, url: str
    ) -> None:
        from opentelemetry.context import Context
        from opentelemetry.trace import set_span_in_context
        from opentelemetry.trace.propagation.tracecontext import (
            TraceContextTextMapPropagator,
        )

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
        carrier: Dict[str, str] = {}
        TraceContextTextMapPropagator().inject(carrier, self._context)
        self.traceparent: Optional[str] = carrier.get("traceparent")

    def start_command(self, name: str) -> None:
        self._command = self._tracer.start_span(
            name, context=self._context, attributes=self._ids
        )

    def end_command(
        self, status: Optional[str] = None, error: Optional[str] = None
    ) -> None:
        """Without a status the command did not get to its end"""
        from opentelemetry.trace import StatusCode

        span, self._command = self._command, None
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
