"""PostgreSQL audit link validation across local content erasure."""

from uuid import uuid4

import pytest
import sqlalchemy as sa

from api.review_fixtures import migrated_engine, seed_review_invoice
from app.persistence.models.processing import processing_intent, processing_run
from app.persistence.repositories.audit import append_audit_event


def test_new_audit_links_are_checked_and_historical_links_survive_erasure():
    with migrated_engine() as engine:
        actor_id, invoice_id, _, workspace_id, _ = seed_review_invoice(engine)
        intent_id, run_id, history_id = uuid4(), uuid4(), uuid4()
        common = {
            "workspace_id": workspace_id,
            "invoice_id": invoice_id,
            "actor_id": actor_id,
            "actor_origin": "operator",
            "action": "synthetic.audit_recorded",
            "result": "accepted",
        }
        with engine.begin() as connection:
            connection.execute(sa.insert(processing_intent).values(
                id=intent_id, invoice_id=invoice_id, intent_kind="initial",
            ))
            connection.execute(sa.insert(processing_run).values(
                id=run_id, invoice_id=invoice_id, processing_intent_id=intent_id,
            ))
            append_audit_event(connection, event_id=history_id, run_id=run_id, **common)
            for unknown_link, constraint in (
                ({"run_id": uuid4()}, "fk_audit_event_run"),
                ({"effect_id": "0" * 64}, "fk_audit_event_effect"),
            ):
                with pytest.raises(sa.exc.IntegrityError) as invalid:
                    with connection.begin_nested():
                        append_audit_event(connection, event_id=uuid4(), **common, **unknown_link)
                assert invalid.value.orig.diag.constraint_name == constraint

            connection.execute(sa.delete(processing_run).where(processing_run.c.id == run_id))

        with engine.begin() as connection:
            assert connection.scalar(sa.select(processing_run.c.id).where(processing_run.c.id == run_id)) is None
            assert connection.scalar(sa.text("SELECT run_id FROM audit_event WHERE id=:id"), {"id": history_id}) == run_id
            with pytest.raises(sa.exc.IntegrityError) as immutable:
                with connection.begin_nested():
                    connection.execute(sa.text("UPDATE audit_event SET run_id=NULL WHERE id=:id"), {"id": history_id})
            assert immutable.value.orig.diag.constraint_name == "ck_audit_event_retention"

            with pytest.raises(sa.exc.IntegrityError) as cannot_reuse_erased_reference:
                with connection.begin_nested():
                    append_audit_event(connection, event_id=uuid4(), run_id=run_id, **common)
            assert cannot_reuse_erased_reference.value.orig.diag.constraint_name == "fk_audit_event_run"
