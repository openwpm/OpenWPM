"""OpenTelemetry spans for a local collector.

OpenTelemetry is imported lazily, as it is installed only where somebody wants
traces.
"""

import logging
import os
import queue
import threading
from pathlib import Path
from typing import Any, Sequence

from ..errors import ConfigError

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

    def close(self) -> None:
        """Waits at most CLOSE_TIMEOUT for the spans not sent yet"""
        self._exporter.shutdown()
