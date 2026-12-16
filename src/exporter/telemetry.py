"""OpenTelemetry tracing to the Pi's Collector (/home/pi/rc/observability).

A no-op unless OTEL_EXPORTER_OTLP_ENDPOINT is set. Spans carry counts and timings
only; DATABASE_URL never contains the password (it comes from a Docker secret).
"""

import os

from opentelemetry import trace

tracer = trace.get_tracer("badi")


def setup(service: str) -> None:
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create(
        {"service.name": os.environ.get("OTEL_SERVICE_NAME") or service}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)


def mark(name: str, error: BaseException | None = None, **attributes) -> None:
    """A zero-length span for a moment worth seeing (connect, disconnect, stats)."""
    with tracer.start_as_current_span(name, record_exception=False,
                                      set_status_on_exception=False) as s:
        for key, value in attributes.items():
            s.set_attribute(key, value)
        if error is not None:
            s.record_exception(error)
            s.set_status(trace.Status(trace.StatusCode.ERROR, type(error).__name__))


def shutdown() -> None:
    flush = getattr(trace.get_tracer_provider(), "shutdown", None)
    if flush:
        flush()
