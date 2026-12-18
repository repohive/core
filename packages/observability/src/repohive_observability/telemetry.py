from __future__ import annotations

import logging
import os
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncEngine

import structlog
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor


def configure_logging(level: int = logging.INFO) -> None:
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.PrintLoggerFactory(),
    )


@contextmanager
def correlation(
    *, run_id: UUID | None = None, tenant_id: UUID | None = None, workflow_id: str | None = None
) -> Generator[None, None, None]:
    fields = {"run_id": run_id, "tenant_id": tenant_id, "workflow_id": workflow_id}
    with structlog.contextvars.bound_contextvars(
        **{k: str(v) for k, v in fields.items() if v is not None}
    ):
        yield


@dataclass
class Telemetry:
    tracer: trace.Tracer
    meter: metrics.Meter
    traces: TracerProvider | None = None
    metrics_provider: MeterProvider | None = None

    def instrument(self, *, app: FastAPI | None = None, engine: AsyncEngine | None = None) -> None:
        if self.traces is None:
            return
        if app is not None:
            from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

            FastAPIInstrumentor.instrument_app(
                app, tracer_provider=self.traces, meter_provider=self.metrics_provider
            )
        if engine is not None:
            from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

            SQLAlchemyInstrumentor().instrument(
                engine=engine.sync_engine,
                tracer_provider=self.traces,
                meter_provider=self.metrics_provider,
            )

    def shutdown(self) -> None:
        if self.traces:
            self.traces.shutdown()
        if self.metrics_provider:
            self.metrics_provider.shutdown()


def configure_telemetry(service: str, endpoint: str | None = None) -> Telemetry:
    url = endpoint or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not url:
        return Telemetry(
            trace.NoOpTracerProvider().get_tracer(service),
            metrics.NoOpMeterProvider().get_meter(service),
        )
    resource = Resource.create({"service.name": service})
    traces = TracerProvider(resource=resource)
    traces.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=url.rstrip("/") + "/v1/traces"))
    )
    meters = MeterProvider(
        resource=resource,
        metric_readers=[
            PeriodicExportingMetricReader(
                OTLPMetricExporter(endpoint=url.rstrip("/") + "/v1/metrics")
            )
        ],
    )
    trace.set_tracer_provider(traces)
    metrics.set_meter_provider(meters)
    return Telemetry(traces.get_tracer(service), meters.get_meter(service), traces, meters)
