"""PostgreSQL acceptance tests for T09 repositories and transaction fencing."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import os
from pathlib import Path
import subprocess
import sys
from threading import Barrier, Event
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from app.persistence.repositories.audit import append_audit_event
from app.persistence.repositories.commands import (
    CommandIdentity,
    CommandReceiptRepository,
    ReceiptHashMismatch,
    ReceiptOperationRejected,
    ReceiptReservationOutcome,
    read_after_reconnect,
)
from app.persistence.repositories.invoices import (
    InvoiceCasOutcome,
    cas_update_invoice,
)
from app.persistence.repositories.revisions import append_human_revision
from app.persistence.uow import UnitOfWork, UnitOfWorkStateError
from isolated_postgres import require_test_database_url, sqlalchemy_url


BACKEND_ROOT = Path(__file__).resolve().parents[2]
DATABASE_URL = require_test_database_url()
SQLALCHEMY_URL = sqlalchemy_url(DATABASE_URL)


def _run_alembic(*arguments: str) -> None:
    environment = os.environ.copy()
    environment["DATABASE_URL"] = DATABASE_URL
    subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(BACKEND_ROOT / "alembic.ini"),
            *arguments,
        ],
        cwd=BACKEND_ROOT,
        env=environment,
        check=True,
        timeout=60,
    )


@pytest.fixture(scope="session", autouse=True)
def migrated_database() -> None:
    _run_alembic("upgrade", "head")


@pytest.fixture(scope="session")
def engine(migrated_database: None) -> Engine:
    database_engine = sa.create_engine(SQLALCHEMY_URL, pool_pre_ping=True)
    yield database_engine
    database_engine.dispose()


@pytest.fixture(autouse=True)
def clean_authority(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql(
            """
            TRUNCATE command_receipt, audit_event, extraction_revision,
                     invoice, operator_account, workspace CASCADE
            """
        )


def _seed_authority(engine: Engine) -> dict[str, UUID]:
    identities = {
        "workspace": uuid4(),
        "operator": uuid4(),
        "invoice": uuid4(),
    }
    with engine.begin() as connection:
        connection.execute(
            sa.text("INSERT INTO workspace (id, slug) VALUES (:id, :slug)"),
            {
                "id": identities["workspace"],
                "slug": f"t09-{identities['workspace']}",
            },
        )
        connection.execute(
            sa.text(
                """
                INSERT INTO operator_account
                    (id, workspace_id, login_name, password_hash)
                VALUES (:id, :workspace_id, :login_name, 'test-hash')
                """
            ),
            {
                "id": identities["operator"],
                "workspace_id": identities["workspace"],
                "login_name": f"{identities['operator']}@example.invalid",
            },
        )
        connection.execute(
            sa.text(
                "INSERT INTO invoice (id, workspace_id) VALUES (:id, :workspace_id)"
            ),
            {
                "id": identities["invoice"],
                "workspace_id": identities["workspace"],
            },
        )
    return identities


def _identity(
    authority: dict[str, UUID],
    *,
    key: str = "command-key",
    request_hash: str = "a" * 64,
) -> CommandIdentity:
    return CommandIdentity(
        workspace_id=authority["workspace"],
        actor_id=authority["operator"],
        operation="updateInvoice",
        idempotency_key=key,
        request_hash=request_hash,
    )


def test_receipt_replays_terminal_outcome_and_rejects_hash_reuse(
    engine: Engine,
) -> None:
    authority = _seed_authority(engine)
    identity = _identity(authority)

    with UnitOfWork(engine) as uow:
        repository = CommandReceiptRepository(uow.connection)
        reservation = repository.reserve(identity)
        assert reservation.outcome is ReceiptReservationOutcome.RESERVED
        completed = repository.complete(
            identity,
            response_identity=str(authority["invoice"]),
            response_status=200,
        )
        uow.commit()

    with UnitOfWork(engine) as uow:
        replay = CommandReceiptRepository(uow.connection).reserve(identity)
        assert replay.outcome is ReceiptReservationOutcome.REPLAY_COMPLETED
        assert replay.receipt.id == completed.id
        assert replay.receipt.response_identity == str(authority["invoice"])
        assert replay.receipt.response_status == 200
        uow.commit()

    mismatched = _identity(authority, request_hash="b" * 64)
    with pytest.raises(ReceiptHashMismatch):
        with UnitOfWork(engine) as uow:
            CommandReceiptRepository(uow.connection).reserve(mismatched)

    persisted = read_after_reconnect(engine, identity)
    assert persisted is not None
    assert persisted.id == completed.id
    assert persisted.request_hash == "a" * 64


def test_session_lifecycle_operations_never_enter_command_receipts(
    engine: Engine,
) -> None:
    authority = _seed_authority(engine)
    for operation in ("login", "logout", "LOGIN"):
        identity = CommandIdentity(
            workspace_id=authority["workspace"],
            actor_id=authority["operator"],
            operation=operation,
            idempotency_key="session-key",
            request_hash="a" * 64,
        )
        with pytest.raises(ReceiptOperationRejected):
            with UnitOfWork(engine) as uow:
                CommandReceiptRepository(uow.connection).reserve(identity)


def test_concurrent_receipt_reservation_has_one_mutation_winner(
    engine: Engine,
) -> None:
    authority = _seed_authority(engine)
    identity = _identity(authority)
    winner_reserved = Event()
    loser_started = Event()
    release_winner = Event()

    def winner() -> ReceiptReservationOutcome:
        with UnitOfWork(engine) as uow:
            outcome = CommandReceiptRepository(uow.connection).reserve(identity).outcome
            winner_reserved.set()
            assert release_winner.wait(timeout=10)
            uow.commit()
            return outcome

    def loser() -> ReceiptReservationOutcome:
        assert winner_reserved.wait(timeout=10)
        loser_started.set()
        with UnitOfWork(engine) as uow:
            outcome = CommandReceiptRepository(uow.connection).reserve(identity).outcome
            uow.commit()
            return outcome

    with ThreadPoolExecutor(max_workers=2) as executor:
        winner_future = executor.submit(winner)
        assert winner_reserved.wait(timeout=10)
        loser_future = executor.submit(loser)
        assert loser_started.wait(timeout=10)
        release_winner.set()
        outcomes = {winner_future.result(timeout=10), loser_future.result(timeout=10)}

    assert outcomes == {
        ReceiptReservationOutcome.RESERVED,
        ReceiptReservationOutcome.REPLAY_RESERVED,
    }


class _CommitAckLost(RuntimeError):
    pass


class _AckLossUnitOfWork(UnitOfWork):
    def commit(self) -> None:
        super().commit()
        raise _CommitAckLost("simulated response loss after PostgreSQL commit")


def test_commit_ack_loss_recovers_from_receipt_after_reconnect(
    engine: Engine,
) -> None:
    authority = _seed_authority(engine)
    identity = _identity(authority)

    with pytest.raises(_CommitAckLost):
        with _AckLossUnitOfWork(engine) as uow:
            repository = CommandReceiptRepository(uow.connection)
            repository.reserve(identity)
            repository.complete(
                identity,
                response_identity=str(authority["invoice"]),
                response_status=200,
            )
            uow.commit()

    recovered = read_after_reconnect(engine, identity)
    assert recovered is not None
    assert recovered.response_identity == str(authority["invoice"])
    assert recovered.response_status == 200


def test_revision_pointer_audit_and_receipt_commit_atomically(
    engine: Engine,
) -> None:
    authority = _seed_authority(engine)
    identity = _identity(authority)
    revision_id = uuid4()
    audit_id = uuid4()

    with UnitOfWork(engine) as uow:
        receipts = CommandReceiptRepository(uow.connection)
        assert receipts.reserve(identity).permits_business_mutation
        revision = append_human_revision(
            uow.connection,
            workspace_id=authority["workspace"],
            invoice_id=authority["invoice"],
            revision_id=revision_id,
            fields={"vendor_name": "Example Vendor"},
        )
        assert revision is not None
        assert revision["revision_sequence"] == 1
        updated = cas_update_invoice(
            uow.connection,
            workspace_id=authority["workspace"],
            invoice_id=authority["invoice"],
            expected_state_version=0,
            changes={
                "current_revision_id": revision_id,
                "review_state": "review_required",
            },
        )
        assert updated.outcome is InvoiceCasOutcome.APPLIED
        append_audit_event(
            uow.connection,
            event_id=audit_id,
            workspace_id=authority["workspace"],
            invoice_id=authority["invoice"],
            actor_id=authority["operator"],
            actor_origin="operator",
            action="invoice.revision_appended",
            result="accepted",
            safe_detail={"revision_origin": "human"},
        )
        receipts.complete(
            identity,
            response_identity=str(revision_id),
            response_status=200,
        )
        uow.commit()

    with engine.connect() as connection:
        invoice_row = connection.execute(
            sa.text(
                """
                SELECT state_version, current_revision_id, review_state
                FROM invoice WHERE id = :invoice_id
                """
            ),
            {"invoice_id": authority["invoice"]},
        ).mappings().one()
        assert invoice_row == {
            "state_version": 1,
            "current_revision_id": revision_id,
            "review_state": "review_required",
        }
        assert connection.execute(
            sa.text("SELECT count(*) FROM audit_event WHERE id = :id"),
            {"id": audit_id},
        ).scalar_one() == 1


def test_failure_before_commit_rolls_back_receipt_revision_pointer_and_audit(
    engine: Engine,
) -> None:
    authority = _seed_authority(engine)
    identity = _identity(authority)
    revision_id = uuid4()
    audit_id = uuid4()

    with pytest.raises(RuntimeError, match="injected"):
        with UnitOfWork(engine) as uow:
            receipts = CommandReceiptRepository(uow.connection)
            receipts.reserve(identity)
            append_human_revision(
                uow.connection,
                workspace_id=authority["workspace"],
                invoice_id=authority["invoice"],
                revision_id=revision_id,
                fields={"vendor_name": "Rollback Vendor"},
            )
            result = cas_update_invoice(
                uow.connection,
                workspace_id=authority["workspace"],
                invoice_id=authority["invoice"],
                expected_state_version=0,
                changes={"current_revision_id": revision_id},
            )
            assert result.applied
            append_audit_event(
                uow.connection,
                event_id=audit_id,
                workspace_id=authority["workspace"],
                invoice_id=authority["invoice"],
                actor_id=authority["operator"],
                actor_origin="operator",
                action="invoice.revision_appended",
                result="accepted",
            )
            receipts.complete(
                identity,
                response_identity=str(revision_id),
                response_status=200,
            )
            raise RuntimeError("injected before commit")

    assert read_after_reconnect(engine, identity) is None
    with engine.connect() as connection:
        invoice_row = connection.execute(
            sa.text(
                """
                SELECT state_version, current_revision_id
                FROM invoice WHERE id = :invoice_id
                """
            ),
            {"invoice_id": authority["invoice"]},
        ).one()
        assert invoice_row == (0, None)
        assert connection.execute(
            sa.text("SELECT count(*) FROM extraction_revision WHERE id = :id"),
            {"id": revision_id},
        ).scalar_one() == 0
        assert connection.execute(
            sa.text("SELECT count(*) FROM audit_event WHERE id = :id"),
            {"id": audit_id},
        ).scalar_one() == 0


def test_two_same_version_writers_have_exactly_one_cas_winner(
    engine: Engine,
) -> None:
    authority = _seed_authority(engine)
    ready = Barrier(2)

    def write(review_state: str) -> tuple[InvoiceCasOutcome, int]:
        with UnitOfWork(engine) as uow:
            ready.wait(timeout=10)
            result = cas_update_invoice(
                uow.connection,
                workspace_id=authority["workspace"],
                invoice_id=authority["invoice"],
                expected_state_version=0,
                changes={"review_state": review_state},
            )
            observed_version = int(result.invoice["state_version"]) if result.invoice else -1
            uow.commit()
            return result.outcome, observed_version

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(write, "review_required"),
            executor.submit(write, "rejected"),
        ]
        results = [future.result(timeout=10) for future in futures]

    assert [outcome for outcome, _ in results].count(InvoiceCasOutcome.APPLIED) == 1
    assert [outcome for outcome, _ in results].count(InvoiceCasOutcome.STALE) == 1
    assert {version for _, version in results} == {1}
    with engine.connect() as connection:
        assert connection.execute(
            sa.text("SELECT state_version FROM invoice WHERE id = :id"),
            {"id": authority["invoice"]},
        ).scalar_one() == 1


def test_cas_returns_not_found_or_current_stale_before_pointer_validation(
    engine: Engine,
) -> None:
    authority = _seed_authority(engine)
    missing_invoice = uuid4()

    with UnitOfWork(engine) as uow:
        missing = cas_update_invoice(
            uow.connection,
            workspace_id=authority["workspace"],
            invoice_id=missing_invoice,
            expected_state_version=0,
            changes={"current_revision_id": uuid4()},
        )
        assert missing.outcome is InvoiceCasOutcome.NOT_FOUND
        applied = cas_update_invoice(
            uow.connection,
            workspace_id=authority["workspace"],
            invoice_id=authority["invoice"],
            expected_state_version=0,
            changes={"review_state": "review_required"},
        )
        assert applied.outcome is InvoiceCasOutcome.APPLIED
        uow.commit()

    with UnitOfWork(engine) as uow:
        stale = cas_update_invoice(
            uow.connection,
            workspace_id=authority["workspace"],
            invoice_id=authority["invoice"],
            expected_state_version=0,
            changes={"current_revision_id": uuid4()},
        )
        assert stale.outcome is InvoiceCasOutcome.STALE
        assert stale.invoice is not None
        assert stale.invoice["state_version"] == 1
        uow.commit()


def test_concurrent_revision_appends_are_monotonic_under_invoice_lock(
    engine: Engine,
) -> None:
    authority = _seed_authority(engine)
    ready = Barrier(2)

    def append(revision_id: UUID) -> int:
        with UnitOfWork(engine) as uow:
            ready.wait(timeout=10)
            row = append_human_revision(
                uow.connection,
                workspace_id=authority["workspace"],
                invoice_id=authority["invoice"],
                revision_id=revision_id,
                fields={"invoice_number": str(revision_id)},
            )
            assert row is not None
            sequence = int(row["revision_sequence"])
            uow.commit()
            return sequence

    with ThreadPoolExecutor(max_workers=2) as executor:
        sequences = sorted(
            future.result(timeout=10)
            for future in (
                executor.submit(append, uuid4()),
                executor.submit(append, uuid4()),
            )
        )

    assert sequences == [1, 2]


def test_unit_of_work_cannot_open_implicit_work_after_commit(
    engine: Engine,
) -> None:
    _seed_authority(engine)
    with UnitOfWork(engine) as uow:
        uow.connection.execute(sa.text("SELECT 1"))
        with pytest.raises(UnitOfWorkStateError):
            uow.read_after_reconnect(lambda connection: connection.execute(sa.text("SELECT 1")))
        uow.commit()
        with pytest.raises(UnitOfWorkStateError):
            _ = uow.connection
        assert uow.read_after_reconnect(
            lambda connection: connection.execute(sa.text("SELECT 1")).scalar_one()
        ) == 1
