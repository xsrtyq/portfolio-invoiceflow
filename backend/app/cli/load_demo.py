"""Load the fixed synthetic invoices through durable intake for a local demo."""
from __future__ import annotations

import argparse
from hashlib import sha256
from io import BytesIO
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid5

from typing import TYPE_CHECKING

from app.cli.demo_fixture_conversion import FIXTURE_DIGESTS

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine
    from app.application.intake import AcceptedInvoice, InvoiceIntakeService
    from app.security.sessions import SessionProjection


FIXTURE_ROOT = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "invoices"
DEMO_NAMESPACE = UUID("8f28bafa-7b09-5c4f-b447-7e5758a4ed49")
FIXTURES = (
    ("safe", "safe.pdf"),
    ("uncertain", "uncertain.pdf"),
    ("duplicate", "duplicate.pdf"),
)
EVIDENCE_MODES = {"conversion": "fixture_pdf_identity", "extraction": "deterministic_fake", "sheets": "mock"}


def load_demo_fixtures(
    intake: InvoiceIntakeService,
    session: SessionProjection,
    *,
    fixture_root: Path = FIXTURE_ROOT,
) -> list[tuple[str, AcceptedInvoice]]:
    """Submit only the three checked-in synthetic PDFs to the intake service."""
    documents = []
    for identity, filename in FIXTURES:
        data = (fixture_root / filename).read_bytes()
        if sha256(data).hexdigest() != FIXTURE_DIGESTS[identity]:
            raise ValueError("synthetic fixture digest mismatch")
        documents.append((identity, data))
    loaded = []
    for identity, data in documents:
        with BytesIO(data) as source:
            accepted = intake.accept(
                session=session,
                idempotency_key=str(uuid5(DEMO_NAMESPACE, identity)),
                source=source,
                declared_media_type="application/pdf",
            )
        loaded.append((identity, accepted))
    return loaded


def _demo_session(engine: Engine, workspace_slug: str) -> SessionProjection:
    import sqlalchemy as sa

    from app.persistence.models.core import operator_account, workspace
    from app.security.sessions import SessionProjection

    with engine.connect() as connection:
        operators = connection.execute(
            sa.select(operator_account.c.id, operator_account.c.login_name)
            .join(workspace, workspace.c.id == operator_account.c.workspace_id)
            .where(workspace.c.slug == workspace_slug, operator_account.c.active.is_(True))
            .order_by(operator_account.c.id)
            .limit(2)
        ).mappings().all()
    if len(operators) != 1:
        raise SystemExit("demo loading requires exactly one active local operator")
    now = datetime.now(UTC)
    return SessionProjection(
        operator_id=operators[0]["id"],
        display_name=operators[0]["login_name"],
        csrf_token="",
        idle_expires_at=now + timedelta(minutes=1),
        absolute_expires_at=now + timedelta(minutes=1),
    )


def main() -> None:
    import sqlalchemy as sa

    from app.application.intake import InvoiceIntakeService
    from app.core.config import load_settings
    from app.documents.limits import IntakeLimits, UploadAdmission
    from app.documents.local_volume import LocalVolume
    parser = argparse.ArgumentParser(description="Load only InvoiceFlow's fixed synthetic demo invoices.")
    parser.add_argument("--mode", required=True, choices=("demo",), help="explicitly select synthetic demo loading")
    parser.parse_args()

    settings = load_settings()
    engine = sa.create_engine(settings.database_url, pool_pre_ping=True, hide_parameters=True)
    try:
        session = _demo_session(engine, settings.auth_workspace_slug)
        intake = InvoiceIntakeService(
            engine,
            LocalVolume(settings.document_store_root),
            UploadAdmission(settings.concurrent_upload_limit),
            unclaimed_republish_seconds=settings.unclaimed_republish_seconds,
            limits=IntakeLimits(
                max_bytes=settings.upload_max_bytes, max_pdf_pages=settings.pdf_page_limit,
                max_raster_pixels=settings.raster_pixel_limit, max_raster_side=settings.raster_max_side,
                max_concurrent_streams=settings.concurrent_upload_limit,
            ),
            pending_intent_limit=settings.pending_intent_limit,
        )
        loaded = load_demo_fixtures(intake, session)
        print(json.dumps({
            "intended_demo_modes": EVIDENCE_MODES,
            "loaded": [
                {"fixture": identity, "invoice_id": str(invoice.invoice_id), "status": "accepted"}
                for identity, invoice in loaded
            ],
        }, sort_keys=True))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
