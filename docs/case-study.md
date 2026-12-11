# How InvoiceFlow keeps an invoice decision traceable

The person reviewing an invoice needs to know which version they are looking
at, what requires attention, and whether an approved result actually reached
its destination.

[Watch the synthetic walkthrough (1m 54s)](https://xsrtyq.github.io/portfolio-invoiceflow/) ·
[Download the original WebM](https://raw.githubusercontent.com/xsrtyq/portfolio-invoiceflow/5b8bb72d7e81c8e812a185886c11d6355be68a23/docs/demo.webm) ·
[Reproduce it with Compose](../README.md#run-locally).

## An older review must never approve a newer revision

**Constraint.** A review can sit open while another tab saves a correction.
The apparent scope of the approval is the revision the person reviewed.

**Behavior.** Saving creates a new revision. Approval carries the revision
ID and the version returned by the server. An approval from the older view
receives `412 REVISION_CONFLICT` and leaves the invoice unapproved. The
reviewer reloads the current findings before deciding again. This adds one
explicit recheck when changes collide.

**Evidence.** The browser workflow saves a revision, submits the previous
review version, checks that no revision was approved, and then approves the
current one through the UI.
[Workflow test](../frontend/e2e/demo-workflows.spec.ts) ·
[Review commands](../backend/app/application/review_commands.py)

## A write can succeed even when its response times out

**Constraint.** A timeout leaves the write outcome uncertain. Another write
could touch the same row before the first result is known.

**Behavior.** The mock Sheets adapter commits the update and simulates a lost
response. The worker records an ambiguous attempt and reads back the matching
invoice, revision, effect and payload identity. The confirmed effect becomes
successful without a second write attempt. If the row cannot be confirmed or
its identity conflicts, the result stays unresolved or conflicting for
follow-up. Read-back introduces another operation and depends on access to
the destination.

**Evidence.** The combined browser workflow checks the successful effect and
its single ambiguous write attempt. The fault tests cover mismatches and
reconciliation eligibility using isolated inputs.
[Workflow test](../frontend/e2e/demo-workflows.spec.ts) ·
[Reconciliation](../backend/app/integrations/sheets/reconcile.py) ·
[Fault tests](../backend/tests/integration/test_sheets_fault_matrix.py)

## The approved result has a history

**Constraint.** An export can be trusted only if it is possible to tell
which revision was approved and how it reached that state.

**Behavior.** The invoice detail links revision edits, approval, processing
and synchronization history. The CSV snapshot selects approved revisions
and freezes the export membership and bytes. Revisions and a persisted
snapshot add storage and lifecycle work in exchange for a result an operator
can inspect after a decision.

**Evidence.** The synthetic walkthrough shows the original, manual correction,
approval history and CSV download. The snapshot tests check exact export
bytes, workspace scope and replay.
[Watch the walkthrough (1m 54s)](https://xsrtyq.github.io/portfolio-invoiceflow/) ·
[Download the original WebM](https://raw.githubusercontent.com/xsrtyq/portfolio-invoiceflow/5b8bb72d7e81c8e812a185886c11d6355be68a23/docs/demo.webm) ·
[CSV snapshot tests](../backend/tests/integration/test_csv_snapshot.py)

![Approved invoice, source document and recorded approval](review-approved.png)

## Edition scope

The three included PDFs exercise automatic approval, operator review and
duplicate detection. The converter accepts only those exact PDFs and the
extractor supplies deterministic sample fields. Sheets effects are simulated
locally. These choices let the decision and recovery paths be reproduced
without provider credentials.
The walkthrough uses one deliberately inconsistent synthetic invoice and
a prescribed correction for the exercise.

The public CI starts its own PostgreSQL and Compose services. Start the demo
with a fresh database. [Migration fixtures](../backend/tests/fixtures/migrations/)
cover supported historical demo schema states.
