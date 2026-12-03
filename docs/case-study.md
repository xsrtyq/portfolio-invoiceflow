# InvoiceFlow engineering case study

## The invoice workflow

Invoice review involves more than extracting fields. An operator needs to see
what requires a decision, review the source PDF, correct values and export
only approved revisions. The Portfolio Edition makes each of those steps
reproducible with three synthetic invoices.

1. Upload `safe.pdf` to see automatic approval. Its deterministic evidence
   satisfies the approval rules.
2. Upload `uncertain.pdf` to see the review workspace. Correct the subtotal
   and tax, save a new revision and approve that revision.
3. Upload `duplicate.pdf` to see the possible duplicate and record an
   explicit decision. Export approved invoices through the CSV panel.

The [demo instructions](../README.md#run-locally) describe the fields, setup
and cleanup. The [browser workflow test](../frontend/e2e/demo-workflows.spec.ts)
exercises the same path and verifies the resulting application state.

![The rendered synthetic invoice alongside its blocking findings and revision controls](review-workspace.png)

## Keeping approvals and effects traceable

PostgreSQL records the current invoice, its revisions, decisions, queued work
and audit events. A stale review command is rejected when another revision
has become current. The invoice detail links its processing and synchronization
history so an operator can inspect the result.

The demo spreadsheet adapter intentionally simulates a write that commits
before a timeout reaches the worker. InvoiceFlow records the ambiguous
attempt, checks the expected row through its reconciliation path and confirms
the effect without a second write. The browser test verifies the successful
effect and the single ambiguous attempt.

## Edition scope

Fixture conversion recognizes the exact bytes of the checked-in synthetic
PDFs. Deterministic extraction supplies the evaluation data. The CSV path
runs locally and the spreadsheet path uses the mock adapter.
Credentialed extraction and spreadsheet access, general conversion
process supervision, and durable processing checkpoints are reserved for
the private edition. Processing retries begin with the retained source PDF.

The CI workflow starts its own PostgreSQL and application services.
Migration fixtures reconstruct the older schema states used in public
compatibility tests. Start the Portfolio Edition with a fresh database.
The migration suite covers historical public-compatible schema states.
A local Compose run demonstrates the workflows described here using
synthetic data.
