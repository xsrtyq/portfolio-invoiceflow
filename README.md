# InvoiceFlow Portfolio Edition

Review and export invoices with a queue for exceptions and a history of
decisions. This Portfolio Edition runs locally with a React UI, a FastAPI API,
PostgreSQL, and three synthetic PDF fixtures. The worker uses deterministic
fixture extraction and a mock spreadsheet adapter.

[Engineering case study](docs/case-study.md) · [API specification](project/contracts.md)

## Run locally

Install Docker with Compose and use PowerShell 7. The services bind to
loopback. From this directory, start a disposable demo workspace and create a
local operator.

```powershell
$env:COMPOSE_PROJECT_NAME = 'invoiceflow-demo-' + [guid]::NewGuid().ToString('N').Substring(0, 12)
$env:POSTGRES_PASSWORD = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
$env:INVOICEFLOW_READ_CURSOR_SIGNING_KEY = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
$demo = @('--env-file', '.env.example', '-p', $env:COMPOSE_PROJECT_NAME)
docker compose @demo up -d --build --wait --wait-timeout 150
$env:INVOICEFLOW_OPERATOR_PASSWORD = Read-Host 'Choose a disposable demo password' -MaskInput
docker compose @demo exec -T -e INVOICEFLOW_OPERATOR_PASSWORD api python -B -m app.cli.provision_operator --login-name demo
Remove-Item Env:INVOICEFLOW_OPERATOR_PASSWORD
```

Open [the local demo](http://127.0.0.1:5173) and sign in as `demo`. Start
with `safe.pdf` from the sample downloads on the upload form, then exercise the
other review states. Only the three unchanged sample PDFs can be processed.

| File | What to observe |
| --- | --- |
| `safe.pdf` | Automatic approval. Leave Sheets unconfigured until the approval is visible. |
| `uncertain.pdf` | Manual review. Set Subtotal to `85.00` and Tax to `0.00`, save the revision, then approve it. |
| `duplicate.pdf` | The earlier invoice triggers a possible duplicate. Confirm it in the review flow. |

After `safe.pdf` is approved, go to **Integrations**. Select `mock` mode,
enter `synthetic-book` and `synthetic-tab`, and map each of the ten
business columns to its displayed field name. Return to that invoice and
select **Synchronize**. The worker records a simulated committed timeout,
then confirms the mock write through reconciliation.

After reviewing the remaining PDFs, use the **CSV snapshots** panel on
**Integrations** to create and download a snapshot of approved invoices.
Use the same shell to remove the demo containers and volumes.

```powershell
docker compose @demo down --volumes
```

## Engineering checks

[CI](.github/workflows/ci.yml) checks the API projection, backend,
frontend and a clean synthetic Chromium demo. The PostgreSQL migration tests
reconstruct the relevant installed 0002 and 0003 states from small
[SQL fixtures](backend/tests/fixtures/migrations/). They exercise upgrading
existing data, rollback behavior and lock timeout recovery.
See [edition scope](docs/case-study.md#edition-scope) for the behavior
supported by the demo.

## License

InvoiceFlow Portfolio Edition is source-available for evaluation under the
[PolyForm Free Trial License 1.0.0](LICENSE). Production or commercial use
requires separate authorization. [Third-party notices](THIRD_PARTY_NOTICES.md)
document separately licensed components.
