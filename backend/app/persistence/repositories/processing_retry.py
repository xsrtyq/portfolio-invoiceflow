"""Read the current queue generation before manually waking a scheduled retry."""

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.engine import Connection, RowMapping

from app.persistence.clock import database_now


NOT_ALLOWED = "RETRY_NOT_ALLOWED"
EXHAUSTED = "RETRY_BUDGET_EXHAUSTED"


def retained_retry_due_at(connection: Connection, run: RowMapping) -> datetime | None:
    """A scheduled retry needs a current attempt, its failure event and retained input."""
    if run["state"] != "retry_wait" or run["current_attempt_no"] not in (1, 2):
        return None
    return connection.scalar(sa.text("""
        SELECT run.next_attempt_at
        FROM processing_run AS run
        JOIN processing_attempt AS attempt ON attempt.processing_run_id = run.id
          AND attempt.attempt_no = run.current_attempt_no
        JOIN invoice ON invoice.id = run.invoice_id
        JOIN document_asset AS asset ON asset.invoice_id = invoice.id
        WHERE run.id = :run_id AND run.state = 'retry_wait'
          AND run.current_attempt_no = :attempt_no AND attempt.state = 'retry_wait'
          AND invoice.lifecycle = 'active' AND asset.retention_state = 'retained'
          AND EXISTS (
              SELECT 1 FROM audit_event AS event
              WHERE event.run_id = run.id AND event.invoice_id = invoice.id
                AND event.workspace_id = invoice.workspace_id AND event.actor_origin = 'system'
                AND event.action = 'processing.failure' AND event.result = 'retry_wait'
                AND event.safe_detail->>'attempt_id' = CAST(attempt.id AS text)
                AND event.safe_detail->'retryable' = 'true'::jsonb
          )
    """), {"run_id": run["id"], "attempt_no": run["current_attempt_no"]})


def processing_retry_block_reason(
    connection: Connection,
    run: RowMapping,
    *,
    due_at: datetime | None,
) -> str | None:
    if run["state"] == "failed_permanent":
        exhausted = connection.scalar(sa.text("""
            SELECT EXISTS (
                SELECT 1 FROM processing_run AS run
                JOIN processing_attempt AS attempt ON attempt.processing_run_id = run.id
                JOIN invoice ON invoice.id = run.invoice_id
                JOIN audit_event AS event ON event.run_id = run.id
                  AND event.invoice_id = run.invoice_id AND event.workspace_id = invoice.workspace_id
                WHERE run.id = :run_id AND attempt.attempt_no = :attempt_no
                  AND event.actor_origin = 'system' AND event.action IN ('processing.failure', 'processing.recovered')
                  AND event.safe_detail->>'attempt_id' = CAST(attempt.id AS text)
                  AND event.safe_detail->>'reason' = 'RETRY_BUDGET_EXHAUSTED'
            )
        """), {"run_id": run["id"], "attempt_no": run["current_attempt_no"]})
        return EXHAUSTED if exhausted else NOT_ALLOWED
    if due_at is None or database_now(connection) < due_at:
        return NOT_ALLOWED
    publication = connection.execute(sa.text("""
        SELECT state, reserved_attempt_no FROM queue_publication
        WHERE processing_intent_id = :intent_id
        ORDER BY publication_sequence DESC LIMIT 1
    """), {"intent_id": run["processing_intent_id"]}).mappings().one_or_none()
    if (publication is not None and publication["reserved_attempt_no"] == run["current_attempt_no"]
            and publication["state"] in {"reserved", "published"}):
        return NOT_ALLOWED
    return None
