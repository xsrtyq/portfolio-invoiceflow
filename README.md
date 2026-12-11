# InvoiceFlow

**Auditable invoice review and automation for finance and operations teams.**

When an invoice needs a decision, open the original alongside the extracted
fields, see why approval is blocked, and record the correction. Export
approved revisions to CSV and follow how each result was reached.

**[Watch the demo (1m 54s)](https://xsrtyq.github.io/portfolio-invoiceflow/)** · [Download the original WebM](https://raw.githubusercontent.com/xsrtyq/portfolio-invoiceflow/5b8bb72d7e81c8e812a185886c11d6355be68a23/docs/demo.webm) · [Run locally](#run-locally) · [Read the case study](docs/case-study.md)

![InvoiceFlow review workspace with the rendered synthetic PDF, approval blocker and editable fields](docs/review-workspace.png)

**Receive a PDF → review exceptions → approve a revision → export approved data.**
If a simulated spreadsheet write times out after committing, InvoiceFlow
checks the result before deciding whether another write is safe.

The **Portfolio Edition** runs locally with three fixed synthetic PDFs,
deterministic extraction and simulated Sheets synchronization.

## Run locally

Install Docker with Compose and use PowerShell 7. The services bind to
loopback. From this directory, start a disposable demo workspace and create a
local operator. If a default host port is occupied, set
`FRONTEND_HOST_PORT`, `API_HOST_PORT` or `POSTGRES_HOST_PORT` before starting
and use the selected frontend port in your browser.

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

Open [the local demo](http://127.0.0.1:5173) and sign in as `demo`. Download a PDF
from the upload form, upload it unchanged, then use its receipt to track
processing. An invoice that needs a decision appears in **Review Queue**.

| Sample | What to do |
| --- | --- |
| `safe.pdf` | Watch automatic approval. For an isolated approval demo, leave Sheets unconfigured. |
| `uncertain.pdf` | Open the original PDF beside the review fields. The sample deliberately contains inconsistent amounts. For this synthetic exercise, enter Subtotal `85.00` and Tax `0.00`, save the revision, and approve it. |
| `duplicate.pdf` | Upload after `safe.pdf` to see a possible duplicate. Review the match and record a decision. |

To see recovery, open **Integrations → Edit Sheets configuration**, select
**Mock**, choose **Fill sample settings**, then **Save configuration**. For an
already approved invoice, open its details and choose **Synchronize** if the
button is available. The worker simulates a write that completed before its
response timed out. Open the recorded effect to see how it reconciled.

Use **Integrations → CSV snapshots → Create CSV snapshot** and download the
ready CSV. Only approved revisions are included.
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
