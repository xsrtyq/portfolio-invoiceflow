"""Durable invoice intake orchestration.

The filesystem is finalized before the short acceptance transaction. A failed
transaction can therefore leave only an unreferenced final UUID asset; the
DocumentStore orphan cleaner is the sole authority that may remove it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import BinaryIO
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from app.documents.limits import DEFAULT_INTAKE_LIMITS, IntakeLimits, UploadAdmission
from app.documents.preflight import PreflightResult, stream_to_temporary
from app.documents.store import DocumentStore
from app.domain.etag import InvoiceEtagContext, invoice_etag
from app.persistence.models.core import document_asset, invoice, operator_account, workspace
from app.persistence.models.processing import processing_intent, processing_run
from app.persistence.repositories.audit import append_audit_event
from app.persistence.repositories.commands import (
    CommandIdentity,
    CommandReceiptState,
    CommandReceiptRepository,
    ReceiptHashMismatch,
    ReceiptReservationOutcome,
    read_after_reconnect,
)
from app.persistence.repositories.upload_acceptance import lock_upload_acceptance
from app.persistence.uow import UnitOfWork
from app.security.sessions import SessionProjection
from app.workers.dispatcher import ProcessingDelivery, dispatch_due


class IntakeError(RuntimeError):
    """A safe intake failure that can be mapped at the HTTP boundary."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class AcceptedInvoice:
    invoice_id: UUID
    processing_intent_id: UUID
    run_id: UUID
    etag: str


class InvoiceIntakeService:
    """Accept one uploaded document without spanning I/O with a DB transaction."""

    def __init__(
        self,
        engine: Engine,
        store: DocumentStore,
        admission: UploadAdmission,
        *,
        unclaimed_republish_seconds: int,
        delivery: ProcessingDelivery | None = None,
        limits: IntakeLimits = DEFAULT_INTAKE_LIMITS,
        pending_intent_limit: int = 1_000,
        unit_of_work_factory: Callable[[Engine], UnitOfWork] = UnitOfWork,
    ) -> None:
        if pending_intent_limit < 1:
            raise ValueError("pending_intent_limit must be positive")
        if unclaimed_republish_seconds < 1:
            # Rejected here: the best-effort post-commit publish would swallow
            # the scan's own rejection and silently stop publishing.
            raise ValueError("unclaimed_republish_seconds must be positive")
        self._engine = engine
        self._store = store
        self._admission = admission
        self.limits = limits
        self._delivery = delivery
        self._unclaimed_republish_seconds = unclaimed_republish_seconds
        self._pending_intent_limit = pending_intent_limit
        self._unit_of_work_factory = unit_of_work_factory

    def accept(
        self,
        *,
        session: SessionProjection,
        idempotency_key: str,
        source: BinaryIO,
        declared_media_type: str | None,
    ) -> AcceptedInvoice:
        with self.admit_upload() as accept:
            return accept(
                session=session, idempotency_key=idempotency_key,
                source=source, declared_media_type=declared_media_type,
            )

    @contextmanager
    def admit_upload(self) -> Iterator[Callable[..., AcceptedInvoice]]:
        """Hold one slot from the first request byte through intake completion."""
        self._admission.acquire()
        try:
            yield self._accept_admitted
        finally:
            self._admission.release()

    def _accept_admitted(
        self, *, session: SessionProjection, idempotency_key: str,
        source: BinaryIO, declared_media_type: str | None,
    ) -> AcceptedInvoice:
        """Stream, finalize, commit one accepted identity, then optionally publish."""
        # One opaque key lets both names share the same cross-process protection.
        asset_id = uuid4()
        with self._store.protect_upload(asset_id):
            accepted = self._stage_and_commit(
                session=session, idempotency_key=idempotency_key, source=source,
                declared_media_type=declared_media_type, asset_id=asset_id,
            )
        self._publish_after_commit()
        return accepted

    def _stage_and_commit(
        self, *, session: SessionProjection, idempotency_key: str, source: BinaryIO,
        declared_media_type: str | None, asset_id: UUID,
    ) -> AcceptedInvoice:
        try:
            preflight = stream_to_temporary(
                source,
                self._store.temporary_path(asset_id),
                declared_media_type=declared_media_type,
                limits=self.limits,
            )
        except OSError as error:
            raise IntakeError("STORAGE_UNAVAILABLE") from error
        try:
            replay = self._precheck_before_finalize(
                session=session,
                idempotency_key=idempotency_key,
                preflight=preflight,
            )
            if replay is not None:
                _discard_temporary(preflight)
                return replay
            self._store.finalize(preflight, asset_id)
            return self._commit_acceptance(
                session=session,
                idempotency_key=idempotency_key,
                preflight=preflight,
                asset_id=asset_id,
            )
        except Exception:
            _discard_temporary(preflight)
            raise

    def _precheck_before_finalize(
        self,
        *,
        session: SessionProjection,
        idempotency_key: str,
        preflight: PreflightResult,
    ) -> AcceptedInvoice | None:
        """Avoid deterministic final orphans; the commit transaction rechecks all authority."""
        try:
            with self._engine.connect() as connection:
                workspace_id = connection.execute(
                    sa.select(operator_account.c.workspace_id).where(
                        operator_account.c.id == session.operator_id,
                        operator_account.c.active.is_(True),
                    )
                ).scalar_one_or_none()
                if workspace_id is None:
                    raise IntakeError("SESSION_EXPIRED")
                identity = _command_identity(
                    workspace_id=workspace_id,
                    actor_id=session.operator_id,
                    idempotency_key=idempotency_key,
                    preflight=preflight,
                )
                receipt = CommandReceiptRepository(connection).read(identity)
                if receipt is not None:
                    if (
                        receipt.state is CommandReceiptState.COMPLETED
                        and receipt.response_status == 202
                    ):
                        return self._accepted_from_invoice_id(
                            receipt.response_identity,
                            connection=connection,
                        )
                    raise IntakeError("DATABASE_UNAVAILABLE")
                pending_count = connection.execute(
                    sa.select(sa.func.count())
                    .select_from(processing_run)
                    .join(invoice, invoice.c.id == processing_run.c.invoice_id)
                    .where(
                        invoice.c.workspace_id == workspace_id,
                        processing_run.c.state.in_(("pending", "claimed", "retry_wait")),
                    )
                ).scalar_one()
                if pending_count >= self._pending_intent_limit:
                    raise IntakeError("UPLOAD_CAPACITY")
                return None
        except ReceiptHashMismatch as error:
            raise IntakeError("IDEMPOTENCY_CONFLICT") from error
        except IntakeError:
            raise
        except Exception as error:
            raise IntakeError("DATABASE_UNAVAILABLE") from error

    def _commit_acceptance(
        self,
        *,
        session: SessionProjection,
        idempotency_key: str,
        preflight: PreflightResult,
        asset_id: UUID,
    ) -> AcceptedInvoice:
        identity: CommandIdentity | None = None
        try:
            with self._unit_of_work_factory(self._engine) as uow:
                connection = uow.connection
                workspace_id = connection.execute(
                    sa.select(operator_account.c.workspace_id).where(
                        operator_account.c.id == session.operator_id,
                        operator_account.c.active.is_(True),
                    )
                ).scalar_one_or_none()
                if workspace_id is None:
                    raise IntakeError("SESSION_EXPIRED")
                identity = _command_identity(
                    workspace_id=workspace_id,
                    actor_id=session.operator_id,
                    idempotency_key=idempotency_key,
                    preflight=preflight,
                )
                # PostgreSQL may still be resolving COMMIT after process exit
                # has released the volume lock.
                lock_upload_acceptance(connection, asset_id)
                receipts = CommandReceiptRepository(connection)
                reservation = receipts.reserve(identity)
                if not reservation.permits_business_mutation:
                    accepted = self._replay_accepted(
                        connection, reservation.outcome, reservation.receipt.response_identity
                    )
                    uow.commit()
                    return accepted
                connection.execute(
                    sa.select(workspace.c.id)
                    .where(workspace.c.id == workspace_id)
                    .with_for_update()
                ).scalar_one()
                pending_count = connection.execute(
                    sa.select(sa.func.count())
                    .select_from(processing_run)
                    .join(invoice, invoice.c.id == processing_run.c.invoice_id)
                    .where(
                        invoice.c.workspace_id == workspace_id,
                        processing_run.c.state.in_(("pending", "claimed", "retry_wait")),
                    )
                ).scalar_one()
                if pending_count >= self._pending_intent_limit:
                    raise IntakeError("UPLOAD_CAPACITY")

                invoice_id = uuid4()
                intent_id = uuid4()
                run_id = uuid4()
                connection.execute(
                    sa.insert(invoice).values(
                        id=invoice_id,
                        workspace_id=workspace_id,
                        lifecycle="active",
                        review_state="not_ready",
                        state_version=0,
                    )
                )
                connection.execute(
                    sa.insert(document_asset).values(
                        id=asset_id,
                        invoice_id=invoice_id,
                        media_type=preflight.media_type,
                        byte_size=preflight.byte_size,
                        sha256=preflight.sha256,
                        storage_key=asset_id,
                        retention_state="retained",
                        validation_metadata=_validation_metadata(preflight),
                    )
                )
                connection.execute(
                    sa.insert(processing_intent).values(
                        id=intent_id,
                        invoice_id=invoice_id,
                        intent_kind="initial",
                    )
                )
                connection.execute(
                    sa.insert(processing_run).values(
                        id=run_id,
                        invoice_id=invoice_id,
                        processing_intent_id=intent_id,
                        state="pending",
                    )
                )
                append_audit_event(
                    connection,
                    event_id=uuid4(),
                    workspace_id=workspace_id,
                    invoice_id=invoice_id,
                    actor_id=session.operator_id,
                    actor_origin="operator",
                    action="invoice.upload_accepted",
                    result="accepted",
                    run_id=run_id,
                    safe_detail={"media_type": preflight.media_type, "byte_size": preflight.byte_size},
                )
                receipts.complete(
                    identity,
                    response_identity=str(invoice_id),
                    response_status=202,
                )
                accepted = _accepted(invoice_id, intent_id, run_id)
                uow.commit()
                return accepted
        except ReceiptHashMismatch as error:
            raise IntakeError("IDEMPOTENCY_CONFLICT") from error
        except IntakeError:
            raise
        except Exception as error:
            if identity is not None:
                try:
                    receipt = read_after_reconnect(self._engine, identity)
                    if receipt is not None and receipt.response_status == 202:
                        return self._accepted_from_invoice_id(receipt.response_identity)
                except Exception:
                    pass
            raise IntakeError("DATABASE_UNAVAILABLE") from error

    def _replay_accepted(
        self,
        connection: sa.Connection,
        outcome: ReceiptReservationOutcome,
        response_identity: str | None,
    ) -> AcceptedInvoice:
        if outcome is ReceiptReservationOutcome.REPLAY_COMPLETED:
            return self._accepted_from_invoice_id(response_identity, connection=connection)
        raise IntakeError("DATABASE_UNAVAILABLE")

    def _accepted_from_invoice_id(
        self,
        response_identity: str | None,
        *,
        connection: sa.Connection | None = None,
    ) -> AcceptedInvoice:
        try:
            invoice_id = UUID(str(response_identity))
        except (TypeError, ValueError):
            raise IntakeError("DATABASE_UNAVAILABLE") from None
        if connection is None:
            with self._engine.connect() as read_connection:
                return self._accepted_from_invoice_id(str(invoice_id), connection=read_connection)
        row = connection.execute(
            sa.select(
                invoice.c.id,
                invoice.c.state_version,
                invoice.c.current_revision_id,
                invoice.c.lifecycle,
                invoice.c.review_state,
                processing_intent.c.id.label("intent_id"),
                processing_run.c.id.label("run_id"),
            )
            .join(processing_intent, processing_intent.c.invoice_id == invoice.c.id)
            .join(processing_run, processing_run.c.processing_intent_id == processing_intent.c.id)
            .where(
                invoice.c.id == invoice_id,
                processing_intent.c.intent_kind == "initial",
            )
        ).mappings().one_or_none()
        if row is None:
            raise IntakeError("DATABASE_UNAVAILABLE")
        return _accepted(row["id"], row["intent_id"], row["run_id"], row)

    def _publish_after_commit(self) -> None:
        if self._delivery is None:
            return
        try:
            dispatch_due(
                self._engine,
                self._delivery,
                unclaimed_republish_seconds=self._unclaimed_republish_seconds,
            )
        except Exception:
            # Dispatcher recovery remains authoritative when Huey fails or an
            # acknowledgement is ambiguous. The accepted command stays 202.
            return


def _request_hash(preflight: PreflightResult) -> str:
    payload = json.dumps(
        {"media_type": preflight.media_type, "sha256": preflight.sha256},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _command_identity(
    *,
    workspace_id: UUID,
    actor_id: UUID,
    idempotency_key: str,
    preflight: PreflightResult,
) -> CommandIdentity:
    return CommandIdentity(
        workspace_id=workspace_id,
        actor_id=actor_id,
        operation="uploadInvoice",
        idempotency_key=idempotency_key,
        request_hash=_request_hash(preflight),
    )


def _discard_temporary(preflight: PreflightResult) -> None:
    try:
        preflight.temporary_path.unlink(missing_ok=True)
    except OSError as error:
        raise IntakeError("STORAGE_UNAVAILABLE") from error


def _validation_metadata(preflight: PreflightResult) -> dict[str, int | None]:
    return {
        "page_count": preflight.page_count,
        "width": preflight.width,
        "height": preflight.height,
    }


def _accepted(
    invoice_id: UUID,
    intent_id: UUID,
    run_id: UUID,
    row: sa.RowMapping | None = None,
) -> AcceptedInvoice:
    context = InvoiceEtagContext(
        invoice_id=str(invoice_id),
        state_version=int(row["state_version"]) if row is not None else 0,
        current_revision_id=(
            str(row["current_revision_id"])
            if row is not None and row["current_revision_id"]
            else None
        ),
        duplicate_evidence_hash=None,
        review_state=str(row["review_state"]) if row is not None else "not_ready",
        lifecycle=str(row["lifecycle"]) if row is not None else "active",
        deletion_state="retained",
    )
    return AcceptedInvoice(
        invoice_id=invoice_id,
        processing_intent_id=intent_id,
        run_id=run_id,
        etag=invoice_etag(context),
    )
