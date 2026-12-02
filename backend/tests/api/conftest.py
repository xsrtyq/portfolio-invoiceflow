from secrets import token_urlsafe

import pytest


@pytest.fixture(autouse=True)
def synthetic_read_signing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolated API tests start the app without borrowing deployment secrets."""
    monkeypatch.setenv("INVOICEFLOW_READ_CURSOR_SIGNING_KEY", token_urlsafe(32))
