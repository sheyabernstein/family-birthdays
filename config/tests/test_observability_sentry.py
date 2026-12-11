import gzip
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import pytest
import sentry_sdk
from django.test import override_settings
from opentelemetry import trace as otel_trace
from opentelemetry.propagate import get_global_textmap, set_global_textmap
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.sdk.trace import Span as OTelSpan
from opentelemetry.sdk.trace import TracerProvider
from sentry_sdk import integrations as sentry_integrations
from sentry_sdk import scope as sentry_scope
from sentry_sdk.envelope import Envelope
from sentry_sdk.integrations import otlp as sentry_otlp
from sentry_sdk.integrations.otlp import OTLPIntegration
from sentry_sdk.transport import Transport
from sentry_sdk.utils import Dsn

import config.observability.sentry as sentry_module
from config.exceptions import FamilyBirthdaysError
from config.observability.sentry import _record_exception_and_capture, init_sentry


class _DomainError(FamilyBirthdaysError):
    pass


@patch("config.observability.sentry._original_record_exception")
@patch("config.observability.sentry.sentry_sdk.capture_exception")
def test_record_exception_and_capture_reports_a_genuine_bug(mock_capture, mock_original):
    span = MagicMock()
    exc = ValueError("boom")

    _record_exception_and_capture(span, exc)

    mock_capture.assert_called_once_with(exc)
    mock_original.assert_called_once_with(span, exc)


@patch("config.observability.sentry._original_record_exception")
@patch("config.observability.sentry.sentry_sdk.capture_exception")
def test_record_exception_and_capture_skips_a_familybirthdayserror(mock_capture, mock_original):
    span = MagicMock()
    exc = _DomainError("already handled")

    _record_exception_and_capture(span, exc)

    mock_capture.assert_not_called()
    mock_original.assert_called_once_with(span, exc)


@override_settings(SENTRY_ENABLED=False)
def test_init_sentry_is_a_no_op_when_disabled(monkeypatch):
    monkeypatch.setattr(sentry_module, "_initialized", False)
    with patch("config.observability.sentry.sentry_sdk.init") as mock_init:
        init_sentry()

    mock_init.assert_not_called()


@override_settings(
    SENTRY_ENABLED=True,
    SENTRY_DSN="https://example.invalid/1",
    SENTRY_ENVIRONMENT="test",
    SENTRY_TRACES_ENABLED=True,
)
def test_init_sentry_initializes_once_and_is_idempotent(monkeypatch):
    """Also patches OTelSpan (a stand-in class, not the real
    opentelemetry.sdk.trace.Span) - init_sentry() reassigns
    OTelSpan.record_exception as a side effect, and letting that hit the
    real SDK class would leak the patch into every other test in the
    suite that touches a real span afterward."""
    monkeypatch.setattr(sentry_module, "_initialized", False)
    monkeypatch.setattr(sentry_module, "OTelSpan", type("FakeSpan", (), {}))
    with (patch("config.observability.sentry.sentry_sdk.init") as mock_init,):
        init_sentry()
        init_sentry()

    mock_init.assert_called_once()
    integrations = mock_init.call_args.kwargs["integrations"]
    assert any(isinstance(i, OTLPIntegration) for i in integrations)
    assert "traces_sample_rate" not in mock_init.call_args.kwargs


@override_settings(
    SENTRY_ENABLED=True,
    SENTRY_DSN="https://example.invalid/1",
    SENTRY_ENVIRONMENT="test",
    SENTRY_TRACES_ENABLED=False,
)
def test_init_sentry_skips_otlp_export_when_traces_disabled(monkeypatch):
    """Exceptions still reach Sentry either way (a separate code path -
    see the record_exception tests above) - this only covers the trace
    export half turning off cleanly, not exception capture itself."""
    monkeypatch.setattr(sentry_module, "_initialized", False)
    monkeypatch.setattr(sentry_module, "OTelSpan", type("FakeSpan", (), {}))
    with (patch("config.observability.sentry.sentry_sdk.init") as mock_init,):
        init_sentry()

    integrations = mock_init.call_args.kwargs["integrations"]
    assert not any(isinstance(i, OTLPIntegration) for i in integrations)


# The tests above patch sentry_sdk.init away entirely; the ones below run the
# real init_sentry() against a real TracerProvider, so an SDK upgrade can't
# silently break event delivery, trace linking, or span export. Only the
# destinations are local: an in-memory Sentry transport, and (for export) a
# loopback HTTP server standing in for Sentry's OTLP endpoint.
class _MemoryTransport(Transport):
    def __init__(self, dsn: str) -> None:
        super().__init__()
        # A real transport derives this from the DSN.
        self.parsed_dsn = Dsn(dsn)
        self.events: list[dict] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        event = envelope.get_event()
        if event is not None:
            self.events.append(event)


class _Collector(ThreadingHTTPServer):
    """A loopback stand-in for Sentry's OTLP endpoint that records each POST."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _CollectorHandler)
        self.requests: list[tuple[str, dict[str, str], bytes]] = []

    @property
    def dsn(self) -> str:
        return f"http://key@127.0.0.1:{self.server_port}/1"


class _CollectorHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        self.server.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def restore_sentry_globals(monkeypatch):
    """Puts back everything init_sentry() leaves behind in the process.

    That's the Sentry client, its integration bookkeeping and event
    processors, the global propagator, and a patched OTel
    Span.record_exception - otherwise the patch would leak into every later
    test that records an exception on a real span.
    """
    saved_record_exception = OTelSpan.record_exception
    saved_textmap = get_global_textmap()
    saved_installed = set(sentry_integrations._installed_integrations)
    saved_processed = set(sentry_integrations._processed_integrations)
    saved_processors = list(sentry_scope.global_event_processors)

    monkeypatch.setattr(sentry_module, "_initialized", False)
    monkeypatch.setattr(sentry_otlp, "_sentry_patched_exception", False)
    yield

    OTelSpan.record_exception = saved_record_exception
    set_global_textmap(saved_textmap)
    sentry_sdk.get_global_scope().set_client(None)
    sentry_integrations._installed_integrations.intersection_update(saved_installed)
    sentry_integrations._processed_integrations.intersection_update(saved_processed)
    sentry_scope.global_event_processors[:] = saved_processors
    sentry_scope.remove_external_propagation_context()


def _init_sentry_for_real(monkeypatch, settings, *, dsn: str, transport: Transport) -> TracerProvider:
    settings.SENTRY_ENABLED = True
    settings.SENTRY_DSN = dsn
    settings.SENTRY_ENVIRONMENT = "test"
    settings.SENTRY_TRACES_ENABLED = True

    real_init = sentry_sdk.init
    provider = TracerProvider()
    monkeypatch.setattr(sentry_module.sentry_sdk, "init", lambda **kw: real_init(**kw, transport=transport))
    # Not the process-wide provider (it can only be set once per process).
    monkeypatch.setattr(otel_trace, "get_tracer_provider", lambda: provider)
    monkeypatch.setattr(sentry_otlp, "get_tracer_provider", lambda: provider)
    init_sentry()
    return provider


@pytest.fixture
def sentry_transport(restore_sentry_globals, monkeypatch, settings):
    """Runs init_sentry() for real; yields a real tracer and the transport it sends to."""
    dsn = "https://key@o0.ingest.sentry.io/0"
    # The OTLP exporter would otherwise try to reach the network.
    monkeypatch.setattr(sentry_otlp, "setup_otlp_traces_exporter", lambda *a, **kw: None)
    transport = _MemoryTransport(dsn)
    provider = _init_sentry_for_real(monkeypatch, settings, dsn=dsn, transport=transport)
    yield provider.get_tracer("test"), transport


@pytest.fixture
def sentry_collector(restore_sentry_globals, monkeypatch, settings):
    """Runs init_sentry() for real with its OTLP exporter left live, pointed at a loopback collector."""
    collector = _Collector()
    threading.Thread(target=collector.serve_forever, daemon=True).start()
    provider = _init_sentry_for_real(
        monkeypatch, settings, dsn=collector.dsn, transport=_MemoryTransport(collector.dsn)
    )
    yield provider, collector
    provider.shutdown()
    collector.shutdown()
    collector.server_close()


def test_init_sentry_delivers_a_recorded_exception_with_its_spans_trace_id(sentry_transport):
    tracer, transport = sentry_transport
    with tracer.start_as_current_span("work") as span:
        span.record_exception(ValueError("boom"))
        trace_id = format(span.get_span_context().trace_id, "032x")

    assert len(transport.events) == 1
    assert transport.events[0]["contexts"]["trace"]["trace_id"] == trace_id


def test_init_sentry_drops_a_familybirthdayserror_recorded_on_a_span(sentry_transport):
    tracer, transport = sentry_transport
    with tracer.start_as_current_span("work") as span:
        span.record_exception(_DomainError("already handled"))

    assert transport.events == []


def test_init_sentry_exports_a_finished_span_to_the_otlp_endpoint(sentry_collector):
    provider, collector = sentry_collector
    with provider.get_tracer("test").start_as_current_span("work") as span:
        trace_id = span.get_span_context().trace_id

    provider.force_flush()

    assert len(collector.requests) == 1
    path, headers, body = collector.requests[0]
    assert path == "/api/1/integration/otlp/v1/traces/"
    assert "sentry_key=key" in headers["x-sentry-auth"]
    request = ExportTraceServiceRequest.FromString(body)
    [exported] = [s for rs in request.resource_spans for ss in rs.scope_spans for s in ss.spans]
    assert exported.name == "work"
    assert exported.trace_id == trace_id.to_bytes(16, "big")
