"""Pure /health projection over injected runtime and persisted evidence."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class RuntimeEvidence(BaseModel):
    """Evidence supplied by runtime/persistence adapters; this model performs no probes."""
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)
    database: Literal["ready", "unavailable"] = "unavailable"
    schema_state: Literal["ready", "not_ready"] = Field(
        default="not_ready", alias="schema", serialization_alias="schema"
    )
    document_store: Literal["ready", "unavailable"] = "unavailable"
    worker: Literal["ready", "stale", "unavailable"] = "unavailable"
    dispatcher: Literal["ready", "backlog_degraded"] = "backlog_degraded"
    extraction_evidence_state: Literal["deterministic_demo", "credentialed_pending", "credentialed_verified", "failed"] = "credentialed_pending"
    sheets_evidence_state: Literal["not_configured", "not_applicable", "mock_demo", "live_verification_pending", "verified", "failed"] = "live_verification_pending"


class HealthResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)
    status: Literal["ready", "degraded", "not_ready"]
    checked_at: datetime
    database: Literal["ready", "unavailable"]
    schema_state: Literal["ready", "not_ready"] = Field(
        alias="schema", serialization_alias="schema"
    )
    document_store: Literal["ready", "unavailable"]
    worker: Literal["ready", "stale", "unavailable"]
    dispatcher: Literal["ready", "backlog_degraded"]
    extraction_evidence_state: Literal["deterministic_demo", "credentialed_pending", "credentialed_verified", "failed"]
    sheets_evidence_state: Literal["not_configured", "not_applicable", "mock_demo", "live_verification_pending", "verified", "failed"]


class HealthService:
    """Derive status from supplied evidence without touching any external boundary."""
    def project(self, evidence: RuntimeEvidence) -> HealthResponse:
        if (
            evidence.database == "unavailable"
            or evidence.schema_state == "not_ready"
            or evidence.document_store == "unavailable"
        ):
            status = "not_ready"
        elif evidence.worker != "ready" or evidence.dispatcher != "ready":
            status = "degraded"
        else:
            status = "ready"
        return HealthResponse(
            status=status,
            checked_at=datetime.now(UTC),
            database=evidence.database,
            schema_state=evidence.schema_state,
            document_store=evidence.document_store,
            worker=evidence.worker,
            dispatcher=evidence.dispatcher,
            extraction_evidence_state=evidence.extraction_evidence_state,
            sheets_evidence_state=evidence.sheets_evidence_state,
        )
