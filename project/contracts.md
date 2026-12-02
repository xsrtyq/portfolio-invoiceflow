# InvoiceFlow API contract

## 1. OpenAPI 3.0.3

```yaml
openapi: 3.0.3
info:
  title: InvoiceFlow Product API
  version: 1.0.0
  description: Same-origin FastAPI API. Field names are snake_case. Contract 1.0.0 is frozen; implementation is Human-authorized under the frozen task DAG.
servers:
  - url: /api/v1
tags:
  - {name: Session}
  - {name: Dashboard}
  - {name: Invoices}
  - {name: Review}
  - {name: Runs}
  - {name: CSV}
  - {name: Integrations}
  - {name: Health}
security:
  - cookieAuth: []
x-inherited-error-codes:
  cookie_authenticated:
    applies_when: The operation's effective security includes cookieAuth.
    codes: [SESSION_REQUIRED, SESSION_EXPIRED]
    rule: These authentication failures are inherited and MUST NOT be repeated in operation-specific x-error-codes.
  unexpected_before_response:
    applies_when: A Product API operation raises an unhandled exception before its response has started.
    codes: [INTERNAL_ERROR]
    rule: Every operation declares the shared 500 response and omits this inherited code from operation-specific x-error-codes. All operation-specific error codes must be listed by the operation.
x-business-command-replay:
  receipt_identity: [workspace_id, actor_id, operation, idempotency_key]
  rule: A same-hash replay never re-executes the command and preserves its original durable outcome identity and HTTP status; a different hash returns IDEMPOTENCY_CONFLICT.
  current_resource_response: Mutation operations returning InvoiceDetail reproject the current authoritative InvoiceDetail and current ETag at replay time. The receipt does not retain a serialized business-data response snapshot, so intervening authorized mutations may be visible without changing the original command outcome.
paths:
  /session/login:
    post:
      tags: [Session]
      operationId: login
      summary: Establish the local operator session
      security: []
      parameters:
        - $ref: '#/components/parameters/Origin'
      requestBody:
        required: true
        content:
          application/json:
            schema: {$ref: '#/components/schemas/LoginRequest'}
      responses:
        '200':
          description: Session established; the cookie is set and the CSRF token is returned only in the body.
          headers:
            Set-Cookie: {schema: {type: string}, description: HTTPS uses __Host-invoiceflow_session; explicit insecure loopback development uses invoiceflow_dev_session.}
          content:
            application/json: {schema: {$ref: '#/components/schemas/Session'}}
        '400':
          description: Origin is not allowed, or the JSON login request is absent, malformed or fails the input schema.
          content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '429': {$ref: '#/components/responses/TooManyRequests'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503':
          description: The login database connection is unavailable.
          content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
      x-error-codes: [INVALID_FIELD, INVALID_CREDENTIALS, ORIGIN_NOT_ALLOWED, LOGIN_RATE_LIMITED, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [validate_origin_and_rate_limit, verify_argon2id_hash, atomically_rotate_to_one_active_session]
        depends_on: [session_repository, login_attempt_repository]
        internal_calls: [none]
  /session:
    get:
      tags: [Session]
      operationId: getSession
      summary: Read the current session and synchronizer CSRF token
      responses:
        '200':
          description: Active session
          content:
            application/json: {schema: {$ref: '#/components/schemas/Session'}}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '500': {$ref: '#/components/responses/InternalServerError'}
      x-error-codes: []
      x-implementation:
        steps: [authenticate_cookie_digest, enforce_idle_and_absolute_expiry, return_session_projection]
        depends_on: [session_repository]
        internal_calls: [none]
    delete:
      tags: [Session]
      operationId: logout
      summary: Revoke the current session or clear an already inactive session cookie
      security: []
      parameters:
        - name: X-CSRF-Token
          in: header
          required: false
          schema: {type: string, minLength: 32, maxLength: 256}
          description: Required only when the presented cookie resolves to an active session.
      responses:
        '204': {description: Active session revoked, or absent/expired/revoked session cleared replay-safely}
        '403': {$ref: '#/components/responses/Forbidden'}
        '500': {$ref: '#/components/responses/InternalServerError'}
      x-error-codes: [CSRF_INVALID]
      x-implementation:
        steps: [resolve_optional_session, require_csrf_only_for_active_session, revoke_if_active_and_clear_cookie]
        depends_on: [session_repository, audit_repository]
        internal_calls: [none]
  /dashboard/summary:
    get:
      tags: [Dashboard]
      operationId: getDashboardSummary
      summary: Return stored-state workflow counts and recent activity
      responses:
        '200':
          description: Summary; unavailable sections are named rather than replaced with zero.
          content:
            application/json: {schema: {$ref: '#/components/schemas/DashboardSummary'}}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': {$ref: '#/components/responses/ServiceUnavailable'}
      x-error-codes: [DATABASE_UNAVAILABLE, PARTIAL_PROJECTION_UNAVAILABLE]
      x-implementation:
        steps: [authenticate, query_stored_projections, attach_evidence_labels_and_generated_at]
        depends_on: [invoice_repository, run_repository, effect_repository]
        internal_calls: [none]
  /invoices:
    get:
      tags: [Invoices]
      operationId: listInvoices
      summary: List invoices with independent state axes
      parameters:
        - $ref: '#/components/parameters/Cursor'
        - $ref: '#/components/parameters/PageSize'
        - {name: q, in: query, schema: {type: string, maxLength: 200}}
        - {name: lifecycle, in: query, schema: {$ref: '#/components/schemas/InvoiceLifecycle'}}
        - {name: processing_state, in: query, schema: {$ref: '#/components/schemas/ProcessingState'}}
        - {name: review_state, in: query, schema: {$ref: '#/components/schemas/ReviewState'}}
        - {name: external_effect_state, in: query, schema: {$ref: '#/components/schemas/ExternalEffectProjectionState'}}
      responses:
        '200':
          description: Stable keyset page ordered by updated_at desc then invoice_id desc
          content:
            application/json: {schema: {$ref: '#/components/schemas/InvoicePage'}}
        '400': {$ref: '#/components/responses/BadRequest'}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': {$ref: '#/components/responses/DatabaseReadUnavailable'}
      x-error-codes: [INVALID_CURSOR, INVALID_FILTER, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [authenticate, validate_and_decode_opaque_cursor, execute_stable_keyset_query, return_next_cursor]
        depends_on: [invoice_repository]
        internal_calls: [none]
    post:
      tags: [Invoices]
      operationId: uploadInvoice
      summary: Validate and durably accept one invoice document
      parameters:
        - $ref: '#/components/parameters/CsrfToken'
        - $ref: '#/components/parameters/IdempotencyKey'
      requestBody:
        required: true
        content:
          multipart/form-data:
            schema:
              type: object
              required: [document]
              properties:
                document: {type: string, format: binary}
      responses:
        '202':
          description: Invoice, retained asset, and initial processing intent committed durably
          headers:
            ETag: {$ref: '#/components/headers/ETag'}
          content:
            application/json: {schema: {$ref: '#/components/schemas/UploadAccepted'}}
        '400': {$ref: '#/components/responses/BadRequest'}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '403': {$ref: '#/components/responses/Forbidden'}
        '409': {$ref: '#/components/responses/Conflict'}
        '413': {$ref: '#/components/responses/PayloadTooLarge'}
        '415': {$ref: '#/components/responses/UnsupportedMedia'}
        '429': {$ref: '#/components/responses/TooManyRequests'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': {$ref: '#/components/responses/ServiceUnavailable'}
      x-error-codes: [CSRF_INVALID, IDEMPOTENCY_CONFLICT, INVALID_FIELD, UNSUPPORTED_MEDIA, CONTENT_TYPE_MISMATCH, ENCRYPTED_PDF, MALFORMED_DOCUMENT, FILE_LIMIT, PAGE_LIMIT, PIXEL_LIMIT, UPLOAD_CAPACITY, STORAGE_UNAVAILABLE, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [authenticate_and_validate_csrf, reserve_receipt, stream_and_preflight, finalize_immutable_asset, atomically_create_invoice_asset_intent_audit_receipt, publish_after_commit]
        depends_on: [command_receipt_repository, DocumentStore, document_preflight, invoice_repository, processing_dispatcher]
        internal_calls: [DocumentStore.put_finalized]
  /invoices/{invoice_id}:
    parameters:
      - $ref: '#/components/parameters/InvoiceId'
    get:
      tags: [Invoices]
      operationId: getInvoice
      summary: Read current invoice detail and action eligibility
      responses:
        '200':
          description: Current resource
          headers:
            ETag: {$ref: '#/components/headers/ETag'}
          content:
            application/json: {schema: {$ref: '#/components/schemas/InvoiceDetail'}}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '404': {$ref: '#/components/responses/NotFound'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': {$ref: '#/components/responses/DatabaseReadUnavailable'}
      x-error-codes: [INVOICE_NOT_FOUND, INVOICE_DELETED, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [authenticate, load_authoritative_aggregate, project_current_revision_findings_effects_and_eligibility, compute_etag]
        depends_on: [invoice_repository, revision_repository, finding_repository, effect_repository]
        internal_calls: [none]
    delete:
      tags: [Invoices]
      operationId: deleteInvoice
      summary: Begin or resume authenticated local deletion
      parameters:
        - $ref: '#/components/parameters/CsrfToken'
        - $ref: '#/components/parameters/IdempotencyKey'
        - $ref: '#/components/parameters/IfMatch'
      requestBody:
        required: true
        content:
          application/json: {schema: {$ref: '#/components/schemas/DeleteInvoiceRequest'}}
      responses:
        '202':
          description: Deletion intent accepted; completion is asynchronous
          headers:
            ETag: {$ref: '#/components/headers/ETag'}
          content:
            application/json: {schema: {$ref: '#/components/schemas/DeletionStatus'}}
        '400': {$ref: '#/components/responses/BadRequest'}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '403': {$ref: '#/components/responses/Forbidden'}
        '404': {$ref: '#/components/responses/NotFound'}
        '409': {$ref: '#/components/responses/Conflict'}
        '412': {$ref: '#/components/responses/PreconditionFailed'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': {$ref: '#/components/responses/ServiceUnavailable'}
      x-error-codes: [INVALID_FIELD, CSRF_INVALID, IDEMPOTENCY_CONFLICT, REVISION_CONFLICT, STATE_CONFLICT, ACTIVE_WORK, AMBIGUOUS_EXTERNAL_EFFECT, INVOICE_NOT_FOUND, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [validate_auth_csrf_key_etag_and_confirmation, block_active_work_or_unaccepted_ambiguity, atomically_mark_deletion_pending_invalidate_ready_and_record_all_containing_managed_csv_artifacts, delete_recorded_assets_idempotently_outside_transaction, verify_absence_clear_all_affected_membership_and_fenced_scrub_tombstone]
        depends_on: [invoice_repository, deletion_repository, csv_snapshot_repository, DocumentStore, command_receipt_repository]
        internal_calls: [DocumentStore.delete_managed_artifact, deletion_worker.scan_due]
  /invoices/{invoice_id}/document:
    get:
      tags: [Invoices]
      operationId: getInvoiceDocument
      summary: Stream the retained source without exposing its locator
      parameters:
        - $ref: '#/components/parameters/InvoiceId'
      responses:
        '200':
          description: PDF, JPEG, or PNG source stream
          headers:
            Cache-Control: {schema: {type: string}, description: private, no-store}
            X-Content-Type-Options: {schema: {type: string, enum: [nosniff]}}
            Content-Disposition: {schema: {type: string}}
          content:
            application/pdf: {schema: {type: string, format: binary}}
            image/jpeg: {schema: {type: string, format: binary}}
            image/png: {schema: {type: string, format: binary}}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '404': {$ref: '#/components/responses/NotFound'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': {$ref: '#/components/responses/DocumentReadUnavailable'}
      x-error-codes: [INVOICE_NOT_FOUND, DOCUMENT_NOT_RETAINED, STORAGE_UNAVAILABLE, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [authenticate, resolve_allowlisted_asset_id, verify_retention_state, stream_with_restrictive_headers]
        depends_on: [document_asset_repository, DocumentStore]
        internal_calls: [DocumentStore.open_read]
  /invoices/{invoice_id}/history:
    get:
      tags: [Invoices]
      operationId: listInvoiceHistory
      summary: List immutable invoice history
      parameters:
        - $ref: '#/components/parameters/InvoiceId'
        - $ref: '#/components/parameters/Cursor'
        - $ref: '#/components/parameters/PageSize'
      responses:
        '200':
          description: Chronological history page
          content:
            application/json: {schema: {$ref: '#/components/schemas/HistoryPage'}}
        '400': {$ref: '#/components/responses/BadRequest'}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '404': {$ref: '#/components/responses/NotFound'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': {$ref: '#/components/responses/DatabaseReadUnavailable'}
      x-error-codes: [INVALID_CURSOR, INVALID_FILTER, INVOICE_NOT_FOUND, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [authenticate, validate_cursor, query_append_only_events_and_revisions, redact_sensitive_diagnostics]
        depends_on: [audit_repository, revision_repository, run_repository, effect_repository]
        internal_calls: [none]
  /review-queue:
    get:
      tags: [Review]
      operationId: listReviewQueue
      summary: List server-authoritative review eligibility
      parameters:
        - $ref: '#/components/parameters/Cursor'
        - $ref: '#/components/parameters/PageSize'
        - {name: finding_type, in: query, schema: {type: string, maxLength: 64}}
        - {name: severity, in: query, schema: {$ref: '#/components/schemas/FindingSeverity'}}
      responses:
        '200':
          description: Stable review page
          content:
            application/json: {schema: {$ref: '#/components/schemas/ReviewQueuePage'}}
        '400': {$ref: '#/components/responses/BadRequest'}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': {$ref: '#/components/responses/DatabaseReadUnavailable'}
      x-error-codes: [INVALID_CURSOR, INVALID_FILTER, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [authenticate, evaluate_projection_from_current_revision_findings_and_policy, stable_keyset_query]
        depends_on: [review_projection_repository]
        internal_calls: [none]
  /invoices/{invoice_id}/revision:
    patch:
      tags: [Review]
      operationId: editInvoiceRevision
      summary: Append a human revision and recompute findings
      parameters:
        - $ref: '#/components/parameters/InvoiceId'
        - $ref: '#/components/parameters/CsrfToken'
        - $ref: '#/components/parameters/IdempotencyKey'
        - $ref: '#/components/parameters/IfMatch'
      requestBody:
        required: true
        content:
          application/json: {schema: {$ref: '#/components/schemas/EditRevisionRequest'}}
      responses:
        '200': {$ref: '#/components/responses/InvoiceMutation'}
        '400': {$ref: '#/components/responses/BadRequest'}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '403': {$ref: '#/components/responses/Forbidden'}
        '404': {$ref: '#/components/responses/NotFound'}
        '409': {$ref: '#/components/responses/Conflict'}
        '412': {$ref: '#/components/responses/PreconditionFailed'}
        '422': {$ref: '#/components/responses/ValidationError'}
        '500': {$ref: '#/components/responses/InternalServerError'}
      x-error-codes: [CSRF_INVALID, IDEMPOTENCY_CONFLICT, REVISION_CONFLICT, STATE_CONFLICT, INVALID_FIELD, INVOICE_NOT_FOUND]
      x-implementation:
        steps: [validate_headers_and_payload, lock_invoice_and_validate_etag, append_human_revision, recompute_findings_and_duplicate_evidence, cas_pointers_and_audit]
        depends_on: [invoice_repository, revision_repository, validation_domain, command_receipt_repository]
        internal_calls: [validation_domain.evaluate]
  /invoices/{invoice_id}/approve:
    post:
      tags: [Review]
      operationId: approveInvoice
      summary: Approve the current eligible revision
      parameters: &invoiceMutationHeaders
        - $ref: '#/components/parameters/InvoiceId'
        - $ref: '#/components/parameters/CsrfToken'
        - $ref: '#/components/parameters/IdempotencyKey'
        - $ref: '#/components/parameters/IfMatch'
      requestBody:
        required: true
        content:
          application/json: {schema: {$ref: '#/components/schemas/ApproveInvoiceRequest'}}
      responses: &invoiceMutationResponses
        '200': {$ref: '#/components/responses/InvoiceMutation'}
        '400': {$ref: '#/components/responses/BadRequest'}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '403': {$ref: '#/components/responses/Forbidden'}
        '404': {$ref: '#/components/responses/NotFound'}
        '409': {$ref: '#/components/responses/Conflict'}
        '412': {$ref: '#/components/responses/PreconditionFailed'}
        '422': {$ref: '#/components/responses/ValidationError'}
        '500': {$ref: '#/components/responses/InternalServerError'}
      x-error-codes: [CSRF_INVALID, IDEMPOTENCY_CONFLICT, REVISION_CONFLICT, STATE_CONFLICT, INVALID_FIELD, APPROVAL_BLOCKED, DUPLICATE_UNRESOLVED, INVOICE_NOT_FOUND]
      x-implementation:
        steps: [validate_headers, lock_and_validate_current_context, enforce_approval_invariants, append_decision_and_effect_intent, cas_approved_pointer_and_audit]
        depends_on: [approval_domain, invoice_repository, effect_repository, command_receipt_repository]
        internal_calls: [approval_domain.assert_eligible]
  /invoices/{invoice_id}/reject:
    post:
      tags: [Review]
      operationId: rejectInvoice
      summary: Reject with a required reason
      parameters: *invoiceMutationHeaders
      requestBody:
        required: true
        content:
          application/json: {schema: {$ref: '#/components/schemas/ReasonRequest'}}
      responses: &lifecycleMutationResponses
        '200': {$ref: '#/components/responses/InvoiceMutation'}
        '400': {$ref: '#/components/responses/BadRequest'}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '403': {$ref: '#/components/responses/Forbidden'}
        '404': {$ref: '#/components/responses/NotFound'}
        '409': {$ref: '#/components/responses/Conflict'}
        '412': {$ref: '#/components/responses/PreconditionFailed'}
        '422': {$ref: '#/components/responses/ValidationError'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': &lifecycleDatabaseUnavailable
          description: Required PostgreSQL boundary is unavailable.
          content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
      x-error-codes: [INVALID_FIELD, CSRF_INVALID, IDEMPOTENCY_CONFLICT, REVISION_CONFLICT, STATE_CONFLICT, REASON_REQUIRED, INVOICE_NOT_FOUND, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [validate_headers_and_reason, lock_and_validate_current_context, append_rejection, cancel_unclaimed_effects, cas_lifecycle_and_audit]
        depends_on: [invoice_repository, decision_repository, effect_repository, command_receipt_repository]
        internal_calls: [none]
  /invoices/{invoice_id}/duplicate-resolution:
    post:
      tags: [Review]
      operationId: resolveDuplicate
      summary: Confirm duplicate or mark distinct against current evidence
      parameters: *invoiceMutationHeaders
      requestBody:
        required: true
        content:
          application/json: {schema: {$ref: '#/components/schemas/DuplicateResolutionRequest'}}
      responses: *invoiceMutationResponses
      x-error-codes: [CSRF_INVALID, IDEMPOTENCY_CONFLICT, REVISION_CONFLICT, STATE_CONFLICT, INVALID_FIELD, DUPLICATE_FINDING_NOT_CURRENT, REASON_REQUIRED, INVOICE_NOT_FOUND]
      x-implementation:
        steps: [validate_headers_and_choice, lock_and_validate_revision_and_evidence_hash, append_bound_disposition, clear_approved_pointer_and_unclaimed_effects_only_when_confirmed, recompute_eligibility_and_audit]
        depends_on: [duplicate_domain, invoice_repository, finding_repository, command_receipt_repository]
        internal_calls: [duplicate_domain.bind_disposition]
  /invoices/{invoice_id}/reopen:
    post:
      tags: [Review]
      operationId: reopenInvoice
      summary: Reopen an eligible rejected invoice
      parameters: *invoiceMutationHeaders
      requestBody:
        required: true
        content:
          application/json: {schema: {$ref: '#/components/schemas/ReasonRequest'}}
      responses: *lifecycleMutationResponses
      x-error-codes: [INVALID_FIELD, CSRF_INVALID, IDEMPOTENCY_CONFLICT, REVISION_CONFLICT, STATE_CONFLICT, REOPEN_NOT_ALLOWED, INVOICE_NOT_FOUND, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [validate_headers, lock_and_validate_rejected_state, append_reopen_decision, restore_review_projection_without_erasing_history, cas_and_audit]
        depends_on: [invoice_repository, decision_repository, command_receipt_repository]
        internal_calls: [none]
  /invoices/{invoice_id}/reprocess:
    post:
      tags: [Review]
      operationId: reprocessInvoice
      summary: Create a new processing intent from the retained source
      parameters: *invoiceMutationHeaders
      requestBody:
        required: true
        content:
          application/json: {schema: {$ref: '#/components/schemas/ReprocessRequest'}}
      responses:
        '202': {$ref: '#/components/responses/RunAccepted'}
        '400': {$ref: '#/components/responses/BadRequest'}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '403': {$ref: '#/components/responses/Forbidden'}
        '404': {$ref: '#/components/responses/NotFound'}
        '409': {$ref: '#/components/responses/Conflict'}
        '412': {$ref: '#/components/responses/PreconditionFailed'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503':
          description: Required PostgreSQL boundary is unavailable.
          content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
      x-error-codes: [INVALID_FIELD, CSRF_INVALID, IDEMPOTENCY_CONFLICT, REVISION_CONFLICT, STATE_CONFLICT, SOURCE_NOT_RETAINED, REPROCESS_NOT_ALLOWED, INVOICE_NOT_FOUND, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [validate_headers, lock_and_validate_source_and_lifecycle, create_new_intent_and_run_without_changing_approved_revision, audit_and_commit, dispatch_after_commit]
        depends_on: [invoice_repository, processing_repository, command_receipt_repository, processing_dispatcher]
        internal_calls: [processing_dispatcher.publish_after_commit]
  /automation-runs:
    get:
      tags: [Runs]
      operationId: listAutomationRuns
      summary: List processing runs and external-effect attempts with explicit kinds
      parameters:
        - $ref: '#/components/parameters/Cursor'
        - $ref: '#/components/parameters/PageSize'
        - {name: kind, in: query, schema: {type: string, enum: [processing, external_effect]}}
        - {name: state, in: query, schema: {type: string, maxLength: 64}}
        - {name: invoice_id, in: query, schema: {$ref: '#/components/schemas/Uuid'}}
      responses:
        '200':
          description: Stable chronological page
          content:
            application/json: {schema: {$ref: '#/components/schemas/AutomationRunPage'}}
        '400': {$ref: '#/components/responses/BadRequest'}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': {$ref: '#/components/responses/DatabaseReadUnavailable'}
      x-error-codes: [INVALID_CURSOR, INVALID_FILTER, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [authenticate, validate_filters_and_cursor, union_typed_run_and_effect_projections, return_stable_page]
        depends_on: [run_repository, effect_repository]
        internal_calls: [none]
  /automation-runs/{run_id}:
    get:
      tags: [Runs]
      operationId: getAutomationRun
      summary: Read processing-run detail
      parameters:
        - $ref: '#/components/parameters/RunId'
      responses:
        '200':
          description: Run, attempts, recovery disposition, and eligible actions
          content:
            application/json: {schema: {$ref: '#/components/schemas/AutomationRun'}}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '404': {$ref: '#/components/responses/NotFound'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': {$ref: '#/components/responses/DatabaseReadUnavailable'}
      x-error-codes: [RUN_NOT_FOUND, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [authenticate, load_run_attempts_and_recovery_events, derive_eligibility_from_durable_state]
        depends_on: [run_repository, attempt_repository]
        internal_calls: [none]
  /invoices/{invoice_id}/runs/{run_id}/retry:
    post:
      tags: [Runs]
      operationId: retryProcessing
      summary: Schedule a safe retry for a stable retryable processing failure
      parameters:
        - $ref: '#/components/parameters/InvoiceId'
        - $ref: '#/components/parameters/RunId'
        - $ref: '#/components/parameters/CsrfToken'
        - $ref: '#/components/parameters/IdempotencyKey'
        - $ref: '#/components/parameters/IfMatch'
      requestBody:
        required: true
        content:
          application/json: {schema: {$ref: '#/components/schemas/RetryRequest'}}
      responses:
        '202': {$ref: '#/components/responses/RunAccepted'}
        '400': {$ref: '#/components/responses/BadRequest'}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '403': {$ref: '#/components/responses/Forbidden'}
        '404': {$ref: '#/components/responses/NotFound'}
        '409': {$ref: '#/components/responses/Conflict'}
        '412': {$ref: '#/components/responses/PreconditionFailed'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': *lifecycleDatabaseUnavailable
      x-error-codes: [INVALID_FIELD, CSRF_INVALID, IDEMPOTENCY_CONFLICT, REVISION_CONFLICT, STATE_CONFLICT, RUN_NOT_FOUND, RETRY_NOT_ALLOWED, RETRY_BUDGET_EXHAUSTED, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [validate_headers_and_run_ownership, lock_invoice_and_run, validate_retained_source_and_due_retry, reserve_existing_generation_and_audit, dispatch_after_commit]
        depends_on: [invoice_repository, processing_repository, command_receipt_repository, processing_dispatcher]
        internal_calls: [processing_dispatcher.publish_after_commit]
  /invoices/{invoice_id}/effects/{effect_id}/retry:
    post:
      tags: [Runs]
      operationId: retryExternalEffect
      summary: Retry only a definite retryable external-effect failure
      parameters:
        - $ref: '#/components/parameters/InvoiceId'
        - $ref: '#/components/parameters/EffectId'
        - $ref: '#/components/parameters/CsrfToken'
        - $ref: '#/components/parameters/IdempotencyKey'
        - $ref: '#/components/parameters/IfMatch'
      requestBody:
        required: true
        content:
          application/json: {schema: {$ref: '#/components/schemas/RetryRequest'}}
      responses:
        '202':
          description: Definite retry scheduled
          headers:
            ETag: {$ref: '#/components/headers/ETag'}
          content:
            application/json: {schema: {$ref: '#/components/schemas/ExternalEffect'}}
        '400': {$ref: '#/components/responses/BadRequest'}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '403': {$ref: '#/components/responses/Forbidden'}
        '404': {$ref: '#/components/responses/NotFound'}
        '409': {$ref: '#/components/responses/Conflict'}
        '412': {$ref: '#/components/responses/PreconditionFailed'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': *lifecycleDatabaseUnavailable
      x-error-codes: [INVALID_FIELD, CSRF_INVALID, IDEMPOTENCY_CONFLICT, REVISION_CONFLICT, STATE_CONFLICT, EFFECT_NOT_FOUND, RETRY_NOT_ALLOWED, AMBIGUOUS_EXTERNAL_EFFECT, RETRY_BUDGET_EXHAUSTED, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [validate_headers_and_effect_ownership, lock_invoice_configuration_authority_destination_and_effect_in_normative_order, require_current_enabled_bound_configuration_and_definite_retryable_state, reject_when_another_same_row_effect_is_claimed_ambiguous_reconciling_or_conflict, schedule_fenced_attempt_and_audit]
        depends_on: [invoice_repository, effect_repository, command_receipt_repository]
        internal_calls: [effect_dispatcher.publish_after_commit]
  /invoices/{invoice_id}/effects/{effect_id}:
    get:
      tags: [Runs]
      operationId: getExternalEffect
      summary: Read one external effect, its attempts, and recovery eligibility
      parameters:
        - $ref: '#/components/parameters/InvoiceId'
        - $ref: '#/components/parameters/EffectId'
      responses:
        '200':
          description: External-effect detail
          content:
            application/json: {schema: {$ref: '#/components/schemas/ExternalEffect'}}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '404': {$ref: '#/components/responses/NotFound'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': {$ref: '#/components/responses/DatabaseReadUnavailable'}
      x-error-codes: [INVOICE_NOT_FOUND, EFFECT_NOT_FOUND, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [authenticate, validate_effect_invoice_ownership, load_effect_attempts_and_reconciliation_state, derive_server_action_eligibility]
        depends_on: [invoice_repository, effect_repository]
        internal_calls: [none]
  /invoices/{invoice_id}/synchronize:
    post:
      tags: [Runs]
      operationId: synchronizeInvoice
      summary: Create or return the deterministic Sheets effect for the active invoice's current approved pointer
      parameters:
        - $ref: '#/components/parameters/InvoiceId'
        - $ref: '#/components/parameters/CsrfToken'
        - $ref: '#/components/parameters/IdempotencyKey'
        - $ref: '#/components/parameters/IfMatch'
      requestBody:
        required: true
        content:
          application/json: {schema: {$ref: '#/components/schemas/SynchronizeInvoiceRequest'}}
      responses:
        '202':
          description: Deterministic effect intent durably exists; network work occurs after commit
          headers:
            ETag: {$ref: '#/components/headers/ETag'}
          content:
            application/json: {schema: {$ref: '#/components/schemas/ExternalEffect'}}
        '400': {$ref: '#/components/responses/BadRequest'}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '403': {$ref: '#/components/responses/Forbidden'}
        '404': {$ref: '#/components/responses/NotFound'}
        '409': {$ref: '#/components/responses/Conflict'}
        '412': {$ref: '#/components/responses/PreconditionFailed'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': *lifecycleDatabaseUnavailable
      x-error-codes: [INVALID_FIELD, CSRF_INVALID, IDEMPOTENCY_CONFLICT, REVISION_CONFLICT, STATE_CONFLICT, INVOICE_NOT_FOUND, REVISION_NOT_APPROVED, CONFIGURATION_NOT_READY, AMBIGUOUS_EXTERNAL_EFFECT, REMOTE_CONFLICT, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [validate_headers_and_active_current_approved_pointer, lock_invoice_configuration_authority_and_destination_in_normative_order, require_current_enabled_configuration, persist_or_return_configuration_bound_deterministic_effect_intent_even_when_another_same_row_effect_is_remote_risk_bearing, commit_before_dispatch_without_grant]
        depends_on: [invoice_repository, effect_repository, integration_configuration_repository, command_receipt_repository]
        internal_calls: [effect_dispatcher.publish_after_commit]
  /invoices/{invoice_id}/effects/{effect_id}/reconcile:
    post:
      tags: [Runs]
      operationId: reconcileExternalEffect
      summary: Schedule typed read-only recovery for an ambiguous result or a Human-requested conflict recheck
      parameters:
        - $ref: '#/components/parameters/InvoiceId'
        - $ref: '#/components/parameters/EffectId'
        - $ref: '#/components/parameters/CsrfToken'
        - $ref: '#/components/parameters/IdempotencyKey'
        - $ref: '#/components/parameters/IfMatch'
      requestBody:
        required: true
        content:
          application/json: {schema: {$ref: '#/components/schemas/ReconcileRequest'}}
      responses:
        '202':
          description: Typed read-only reconciliation intent durably scheduled or shared
          headers:
            ETag: {$ref: '#/components/headers/ETag'}
          content:
            application/json: {schema: {$ref: '#/components/schemas/ExternalEffect'}}
        '400': {$ref: '#/components/responses/BadRequest'}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '403': {$ref: '#/components/responses/Forbidden'}
        '404': {$ref: '#/components/responses/NotFound'}
        '409': {$ref: '#/components/responses/Conflict'}
        '412': {$ref: '#/components/responses/PreconditionFailed'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': *lifecycleDatabaseUnavailable
      x-error-codes: [INVALID_FIELD, CSRF_INVALID, IDEMPOTENCY_CONFLICT, REVISION_CONFLICT, STATE_CONFLICT, EFFECT_NOT_FOUND, RECONCILIATION_NOT_ALLOWED, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [validate_headers_and_effect_ownership, lock_effect_and_validate_intent_against_ambiguous_or_conflict_state, share_or_create_typed_reconciliation_identity, schedule_read_only_lookup_and_audit]
        depends_on: [invoice_repository, effect_repository, command_receipt_repository, GoogleSheetsAdapter]
        internal_calls: [effect_reconciler.schedule_read_only]
  /csv-snapshots:
    post:
      tags: [CSV]
      operationId: createCsvSnapshot
      summary: Create a consistent current-approved-revision CSV snapshot
      parameters:
        - $ref: '#/components/parameters/CsrfToken'
        - $ref: '#/components/parameters/IdempotencyKey'
      requestBody:
        required: true
        content:
          application/json: {schema: {$ref: '#/components/schemas/CreateCsvSnapshotRequest'}}
      responses:
        '202':
          description: Snapshot identity and generation state
          content:
            application/json: {schema: {$ref: '#/components/schemas/CsvSnapshot'}}
        '400': {$ref: '#/components/responses/BadRequest'}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '403': {$ref: '#/components/responses/Forbidden'}
        '409': {$ref: '#/components/responses/Conflict'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': {$ref: '#/components/responses/ServiceUnavailable'}
      x-error-codes: [CSRF_INVALID, IDEMPOTENCY_CONFLICT, INVALID_FIELD, INVALID_FILTER, DATABASE_UNAVAILABLE, STORAGE_UNAVAILABLE]
      x-implementation:
        steps: [validate_auth_csrf_and_key, freeze_eligible_identity_membership_and_metadata_in_repeatable_read_write_transaction, render_and_finalize_from_membership]
        depends_on: [invoice_repository, csv_snapshot_repository, DocumentStore, command_receipt_repository]
        internal_calls: [csv_renderer.render_exact_contract, DocumentStore.put_artifact]
  /csv-snapshots/{csv_snapshot_id}:
    get:
      tags: [CSV]
      operationId: getCsvSnapshot
      summary: Read CSV snapshot generation/download state
      parameters:
        - $ref: '#/components/parameters/CsvSnapshotId'
      responses:
        '200':
          description: Snapshot state
          content:
            application/json: {schema: {$ref: '#/components/schemas/CsvSnapshot'}}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '404': {$ref: '#/components/responses/NotFound'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': {$ref: '#/components/responses/ServiceUnavailable'}
      x-error-codes: [CSV_SNAPSHOT_NOT_FOUND, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [authenticate, load_snapshot_without_business_row_copy, derive_expiry_and_download_eligibility]
        depends_on: [csv_snapshot_repository]
        internal_calls: [none]
  /csv-snapshots/{csv_snapshot_id}/download:
    get:
      tags: [CSV]
      operationId: downloadCsvSnapshot
      summary: Stream a ready unexpired CSV artifact
      parameters:
        - $ref: '#/components/parameters/CsvSnapshotId'
      responses:
        '200':
          description: UTF-8 BOM, RFC 4180, CRLF CSV artifact
          headers:
            Cache-Control: {schema: {type: string}, description: private, no-store}
            Content-Disposition: {schema: {type: string}}
            Digest: {schema: {type: string}, description: SHA-256 artifact digest}
          content:
            text/csv: {schema: {type: string, format: binary}}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '404': {$ref: '#/components/responses/NotFound'}
        '409': {$ref: '#/components/responses/Conflict'}
        '410': {$ref: '#/components/responses/Gone'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': {$ref: '#/components/responses/ServiceUnavailable'}
      x-error-codes: [CSV_SNAPSHOT_NOT_FOUND, CSV_NOT_READY, EXPORT_FAILED, ARTIFACT_EXPIRED, DATABASE_UNAVAILABLE, STORAGE_UNAVAILABLE]
      x-implementation:
        steps: [authenticate, validate_ready_unexpired_and_not_invalidated, open_protected_artifact, stream_without_mutating_business_state]
        depends_on: [csv_snapshot_repository, DocumentStore]
        internal_calls: [DocumentStore.open_read]
  /integrations/sheets:
    get:
      tags: [Integrations]
      operationId: getSheetsConfiguration
      summary: Read non-secret Sheets mapping and truthful verification evidence state
      responses:
        '200':
          description: Configuration without credentials, including the legal not_configured first-start projection with nullable target/mapping/verification identity.
          headers:
            X-Sheets-Superseded-Remote-Risk:
              description: Older configuration versions still have unresolved remote-write risk.
              schema: {type: string, enum: ['true', 'false']}
          content:
            application/json: {schema: {$ref: '#/components/schemas/SheetsConfiguration'}}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': {$ref: '#/components/responses/ServiceUnavailable'}
      x-error-codes: [DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [authenticate, load_current_versioned_non_secret_configuration, attach_persisted_evidence_label]
        depends_on: [integration_configuration_repository]
        internal_calls: [none]
    put:
      tags: [Integrations]
      operationId: updateSheetsConfiguration
      summary: Version and save non-secret Sheets configuration
      parameters:
        - $ref: '#/components/parameters/CsrfToken'
        - $ref: '#/components/parameters/IdempotencyKey'
      requestBody:
        required: true
        content:
          application/json: {schema: {$ref: '#/components/schemas/UpdateSheetsConfigurationRequest'}}
      responses:
        '200':
          description: Saved configuration; save does not imply verification
          headers:
            X-Sheets-Superseded-Remote-Risk:
              description: Older configuration versions had unresolved remote-write risk at save time. Replay retains that observation.
              schema: {type: string, enum: ['true', 'false']}
          content:
            application/json: {schema: {$ref: '#/components/schemas/SheetsConfiguration'}}
        '400': {$ref: '#/components/responses/BadRequest'}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '403': {$ref: '#/components/responses/Forbidden'}
        '409': {$ref: '#/components/responses/Conflict'}
        '422': {$ref: '#/components/responses/ValidationError'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': {$ref: '#/components/responses/ServiceUnavailable'}
      x-error-codes: [INVALID_FIELD, CSRF_INVALID, IDEMPOTENCY_CONFLICT, INVALID_MAPPING, SECRET_FIELD_FORBIDDEN, CONFIGURATION_CONFLICT, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [validate_auth_csrf_key_base_version_and_non_secret_schema, lock_configuration_authority_and_cas_current_version, append_configuration_version, cancel_superseded_unclaimed_intended_or_retry_wait_effects, preserve_claimed_uncertain_and_completed_history, set_truthful_pending_or_mock_label, audit_and_commit]
        depends_on: [integration_configuration_repository, effect_repository, command_receipt_repository, audit_repository]
        internal_calls: [mapping_validator.validate]
  /integrations/sheets/verify:
    post:
      tags: [Integrations]
      operationId: verifySheetsConfiguration
      summary: Start asynchronous credentialed verification for the current live configuration
      parameters:
        - $ref: '#/components/parameters/CsrfToken'
        - $ref: '#/components/parameters/IdempotencyKey'
      requestBody:
        required: true
        content:
          application/json: {schema: {$ref: '#/components/schemas/VerifySheetsRequest'}}
      responses:
        '202':
          description: Credentialed verification intent accepted in pending state; poll getSheetsConfiguration until this verification_id is terminal.
          content:
            application/json: {schema: {$ref: '#/components/schemas/SheetsVerification'}}
        '400': {$ref: '#/components/responses/BadRequest'}
        '401': {$ref: '#/components/responses/Unauthorized'}
        '403': {$ref: '#/components/responses/Forbidden'}
        '409': {$ref: '#/components/responses/Conflict'}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503': {$ref: '#/components/responses/ServiceUnavailable'}
      x-error-codes: [CSRF_INVALID, IDEMPOTENCY_CONFLICT, INVALID_FIELD, CONFIGURATION_NOT_READY, CONFIGURATION_CONFLICT, VERIFICATION_IN_PROGRESS, DATABASE_UNAVAILABLE]
      x-implementation:
        steps: [validate_auth_csrf_key_configuration_version_and_no_active_verification, persist_pending_credentialed_verification_intent, publish_after_commit, run_adapter_checks_in_worker, persist_safe_result_and_failure_category, project_verified_only_with_installed_deterministic_fault_evidence]
        depends_on: [integration_configuration_repository, verification_repository, GoogleSheetsAdapter, command_receipt_repository]
        internal_calls: [verification_dispatcher.publish_after_commit]
  /health:
    get:
      tags: [Health]
      operationId: getHealth
      summary: Return minimal non-sensitive readiness and degraded-state metadata
      servers:
        - url: /
      security: []
      responses:
        '200':
          description: API can serve safely; optional worker/integration state may be degraded
          content:
            application/json: {schema: {$ref: '#/components/schemas/Health'}}
        '500': {$ref: '#/components/responses/InternalServerError'}
        '503':
          description: PostgreSQL/schema or required document storage is unavailable
          content:
            application/json: {schema: {$ref: '#/components/schemas/Health'}}
      x-error-codes: [DATABASE_UNAVAILABLE, SCHEMA_NOT_READY, STORAGE_UNAVAILABLE]
      x-implementation:
        steps: [check_database_schema_and_required_storage, read_worker_heartbeat_and_backlog, read_persisted_integration_evidence_without_live_probe, return_safe_status]
        depends_on: [health_repository, DocumentStore]
        internal_calls: [DocumentStore.health]

components:
  securitySchemes:
    cookieAuth:
      type: apiKey
      in: cookie
      name: __Host-invoiceflow_session
      description: HTTPS cookie name. Explicit insecure loopback development uses invoiceflow_dev_session instead; both carry an opaque 256-bit token whose SHA-256 digest alone is persisted.
  parameters:
    Origin:
      name: Origin
      in: header
      required: true
      schema: {type: string, format: uri}
      description: Must exactly match the configured same-origin allowlist.
    CsrfToken:
      name: X-CSRF-Token
      in: header
      required: true
      schema: {type: string, minLength: 32, maxLength: 256}
      description: Synchronizer token bound to the authenticated session.
    IdempotencyKey:
      name: X-Idempotency-Key
      in: header
      required: true
      schema: {type: string, format: uuid}
      description: Authenticated business mutations bind workspace, actor, operation, and canonical non-secret request hash. Login and logout do not use this header or command receipts. Retained 30 days.
    IfMatch:
      name: If-Match
      in: header
      required: true
      schema: {type: string, minLength: 3, maxLength: 256}
      description: Opaque strong ETag from the latest invoice read; wildcard is forbidden.
    Cursor:
      name: cursor
      in: query
      schema: {type: string, maxLength: 1024}
      description: Opaque signed keyset cursor scoped to filters and ordering.
    PageSize:
      name: page_size
      in: query
      schema: {type: integer, minimum: 1, maximum: 100, default: 25}
    InvoiceId: {name: invoice_id, in: path, required: true, schema: {$ref: '#/components/schemas/Uuid'}}
    RunId: {name: run_id, in: path, required: true, schema: {$ref: '#/components/schemas/Uuid'}}
    EffectId: {name: effect_id, in: path, required: true, schema: {$ref: '#/components/schemas/Sha256Hex'}}
    CsvSnapshotId: {name: csv_snapshot_id, in: path, required: true, schema: {$ref: '#/components/schemas/Uuid'}}
  headers:
    ETag:
      schema: {type: string}
      description: Strong opaque validator binding invoice identity/state_version/current revision/duplicate evidence/review/lifecycle/deletion state.
    RetryAfter:
      schema: {type: integer, minimum: 1}
      description: Seconds until a safe retry may be attempted.
  responses:
    BadRequest:
      description: Request syntax, cursor, filter, content, or precondition format is invalid.
      content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
    Unauthorized:
      description: Authentication is missing, invalid, or expired.
      content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
    Forbidden:
      description: CSRF or same-origin protection failed.
      content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
    NotFound:
      description: Resource is absent, deleted, or not visible in this workspace.
      content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
    Conflict:
      description: Idempotency, state, configuration, or current durable work conflicts.
      headers:
        ETag: {$ref: '#/components/headers/ETag'}
      content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
    PreconditionFailed:
      description: If-Match does not match the current invoice context.
      headers:
        ETag: {$ref: '#/components/headers/ETag'}
      content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
    ValidationError:
      description: Typed business input failed field validation.
      content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
    PayloadTooLarge:
      description: Configured byte/page/pixel bound exceeded.
      content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
    UnsupportedMedia:
      description: Actual content is unsupported or mismatches its declaration.
      content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
    TooManyRequests:
      description: Login or intake capacity limit reached.
      headers:
        Retry-After: {$ref: '#/components/headers/RetryAfter'}
      content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
    Gone:
      description: Protected artifact expired and cannot be downloaded.
      content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
    DatabaseReadUnavailable:
      description: PostgreSQL connection is unavailable.
      content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
    DocumentReadUnavailable:
      description: Required PostgreSQL or document-storage boundary is unavailable.
      content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
    ServiceUnavailable:
      description: Required PostgreSQL or document-storage boundary is unavailable.
      headers:
        Retry-After: {$ref: '#/components/headers/RetryAfter'}
      content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
    InternalServerError:
      description: An unexpected error occurred.
      headers:
        X-Request-ID:
          description: Opaque server-generated request ID matching the Error body and the server diagnostic event.
          required: true
          schema: {type: string, format: uuid}
      content: {application/json: {schema: {$ref: '#/components/schemas/Error'}}}
    InvoiceMutation:
      description: Durable current invoice state after mutation
      headers:
        ETag: {$ref: '#/components/headers/ETag'}
      content:
        application/json: {schema: {$ref: '#/components/schemas/InvoiceDetail'}}
    RunAccepted:
      description: Durable processing intent/run accepted; queue publication may follow after commit
      headers:
        ETag: {$ref: '#/components/headers/ETag'}
      content:
        application/json: {schema: {$ref: '#/components/schemas/AutomationRun'}}
  schemas:
    Uuid: {type: string, format: uuid}
    Sha256Hex: {type: string, pattern: '^[a-f0-9]{64}$', minLength: 64, maxLength: 64}
    Timestamp: {type: string, format: date-time, description: UTC RFC 3339}
    Date: {type: string, format: date, description: ISO YYYY-MM-DD}
    DecimalMoney:
      type: string
      pattern: '^-?(0|[1-9][0-9]*)(\.[0-9]+)?$'
      description: Typed decimal string; scale is validated against the versioned ISO-4217 metadata snapshot.
    RetryDisposition:
      type: string
      enum: [none, retry_after, reload_current, operator_action, reconcile_only, reauthenticate]
    FieldError:
      type: object
      additionalProperties: false
      required: [field, code, message]
      properties:
        field: {type: string}
        code: {type: string}
        message: {type: string}
    ErrorCode:
      type: string
      enum:
        - ACTIVE_WORK
        - AMBIGUOUS_EXTERNAL_EFFECT
        - APPROVAL_BLOCKED
        - ARTIFACT_EXPIRED
        - AUTHENTICATION
        - AMBIGUOUS
        - CONFIGURATION_CONFLICT
        - CONFIGURATION_NOT_READY
        - CONTENT_TYPE_MISMATCH
        - CONTENT_REJECTED
        - CONVERSION_FAILED
        - CONVERSION_RESOURCE_LIMIT
        - CONVERSION_TIMEOUT
        - CSRF_INVALID
        - CSV_NOT_READY
        - CSV_SNAPSHOT_NOT_FOUND
        - DATABASE_UNAVAILABLE
        - DELETION_FAILED
        - DOCUMENT_NOT_RETAINED
        - DUPLICATE_FINDING_NOT_CURRENT
        - DUPLICATE_UNRESOLVED
        - EFFECT_NOT_FOUND
        - ENCRYPTED_PDF
        - EXPORT_FAILED
        - FILE_LIMIT
        - IDEMPOTENCY_CONFLICT
        - INTERNAL_ERROR
        - INVALID_CREDENTIALS
        - INVALID_CURSOR
        - INVALID_FIELD
        - INVALID_FILTER
        - INVALID_MAPPING
        - INVALID_SCHEMA
        - INVOICE_DELETED
        - INVOICE_NOT_FOUND
        - LOGIN_RATE_LIMITED
        - MALFORMED_DOCUMENT
        - MAPPING
        - ORIGIN_NOT_ALLOWED
        - PAGE_LIMIT
        - PARTIAL_PROJECTION_UNAVAILABLE
        - PERMISSION
        - PIXEL_LIMIT
        - PROVIDER_UNAVAILABLE
        - RATE_LIMIT
        - REASON_REQUIRED
        - RECONCILIATION_NOT_ALLOWED
        - REMOTE_CONFLICT
        - REOPEN_NOT_ALLOWED
        - REPROCESS_NOT_ALLOWED
        - RETRY_BUDGET_EXHAUSTED
        - RETRY_NOT_ALLOWED
        - REVISION_CONFLICT
        - REVISION_NOT_APPROVED
        - RUN_NOT_FOUND
        - SCHEMA_NOT_READY
        - SECRET_FIELD_FORBIDDEN
        - SESSION_EXPIRED
        - SESSION_REQUIRED
        - SOURCE_NOT_RETAINED
        - STATE_CONFLICT
        - STORAGE_UNAVAILABLE
        - TIMEOUT
        - TRANSIENT
        - UNSUPPORTED_MEDIA
        - UNKNOWN_PROVIDER_OUTCOME
        - UPLOAD_CAPACITY
        - VERIFICATION_IN_PROGRESS
        - WORKER_INTERRUPTED
    Error:
      type: object
      additionalProperties: false
      required: [code, message, request_id, field_errors, retry, current_etag]
      properties:
        code: {$ref: '#/components/schemas/ErrorCode'}
        message: {type: string, description: Safe operator-facing message}
        request_id: {$ref: '#/components/schemas/Uuid'}
        field_errors:
          type: array
          items: {$ref: '#/components/schemas/FieldError'}
        retry: {$ref: '#/components/schemas/RetryInfo'}
        current_etag: {type: string, nullable: true}
    RetryInfo:
      type: object
      additionalProperties: false
      required: [disposition, retry_after_seconds]
      properties:
        disposition: {$ref: '#/components/schemas/RetryDisposition'}
        retry_after_seconds: {type: integer, minimum: 0, nullable: true}
    LoginRequest:
      type: object
      additionalProperties: false
      required: [operator_identifier, password]
      properties:
        operator_identifier: {type: string, minLength: 1, maxLength: 200}
        password: {type: string, minLength: 1, maxLength: 1024, writeOnly: true}
    Session:
      type: object
      additionalProperties: false
      required: [operator, csrf_token, idle_expires_at, absolute_expires_at]
      properties:
        operator: {$ref: '#/components/schemas/Operator'}
        csrf_token: {type: string, minLength: 32, readOnly: true}
        idle_expires_at: {$ref: '#/components/schemas/Timestamp'}
        absolute_expires_at: {$ref: '#/components/schemas/Timestamp'}
    Operator:
      type: object
      additionalProperties: false
      required: [operator_id, display_name]
      properties:
        operator_id: {$ref: '#/components/schemas/Uuid'}
        display_name: {type: string}
    VerificationState:
      type: string
      enum: [not_configured, not_applicable, mock_demo, live_verification_pending, verified, failed]
    InvoiceLifecycle:
      type: string
      enum: [active, rejected, deletion_pending, deleted]
    ProcessingState:
      type: string
      enum: [pending, claimed, retry_wait, succeeded, failed_permanent, stale, cancelled]
    ReviewState:
      type: string
      enum: [not_ready, review_required, approved_auto, approved_manual, rejected, duplicate_confirmed]
    ExternalEffectState:
      type: string
      enum: [intended, claimed, retry_wait, succeeded, failed_permanent, ambiguous, reconciling, conflict, cancelled]
      description: Persisted Google Sheets effect state; CSV never uses this schema.
    ExternalEffectProjectionState:
      type: string
      enum: [not_required, required_not_created, intended, claimed, retry_wait, succeeded, failed_permanent, ambiguous, reconciling, conflict, cancelled]
      description: Aggregate state for the active current-approved context, except that a same-logical-row claimed/ambiguous/reconciling/conflict effect from an older revision retains remote-risk precedence until resolved. Other historical effects remain history; not_required and required_not_created never imply an ExternalEffect row.
    FindingSeverity:
      type: string
      enum: [info, warning, error]
    StateAxes:
      type: object
      additionalProperties: false
      required: [lifecycle, processing_state, review_state, external_effect_state]
      properties:
        lifecycle: {$ref: '#/components/schemas/InvoiceLifecycle'}
        processing_state: {$ref: '#/components/schemas/ProcessingState'}
        review_state: {$ref: '#/components/schemas/ReviewState'}
        external_effect_state: {$ref: '#/components/schemas/ExternalEffectProjectionState'}
    InvoiceFields:
      type: object
      additionalProperties: false
      description: Strict business fields for human edit commands and approval-capable revisions; core fields are non-null.
      required: [vendor_name, invoice_number, invoice_date, currency, total]
      properties:
        vendor_name: {type: string, minLength: 1, maxLength: 500}
        invoice_number: {type: string, minLength: 1, maxLength: 200}
        invoice_date: {$ref: '#/components/schemas/Date'}
        due_date: {allOf: [{$ref: '#/components/schemas/Date'}], nullable: true}
        currency: {type: string, pattern: '^[A-Z]{3}$'}
        subtotal: {allOf: [{$ref: '#/components/schemas/DecimalMoney'}], nullable: true}
        tax: {allOf: [{$ref: '#/components/schemas/DecimalMoney'}], nullable: true}
        total: {$ref: '#/components/schemas/DecimalMoney'}
    CandidateInvoiceFields:
      type: object
      additionalProperties: false
      description: Read-only revision projection. Core keys are present but nullable so a legitimate incomplete machine candidate remains visible; null means missing data and is never a fabricated business value. Optional fields may be omitted or null.
      required: [vendor_name, invoice_number, invoice_date, currency, total]
      properties:
        vendor_name: {type: string, minLength: 1, maxLength: 500, nullable: true}
        invoice_number: {type: string, minLength: 1, maxLength: 200, nullable: true}
        invoice_date: {allOf: [{$ref: '#/components/schemas/Date'}], nullable: true}
        due_date: {allOf: [{$ref: '#/components/schemas/Date'}], nullable: true}
        currency: {type: string, pattern: '^[A-Z]{3}$', nullable: true}
        subtotal: {allOf: [{$ref: '#/components/schemas/DecimalMoney'}], nullable: true}
        tax: {allOf: [{$ref: '#/components/schemas/DecimalMoney'}], nullable: true}
        total: {allOf: [{$ref: '#/components/schemas/DecimalMoney'}], nullable: true}
    Revision:
      type: object
      additionalProperties: false
      required: [revision_id, invoice_id, run_id, origin, fields, created_at, is_current]
      properties:
        revision_id: {$ref: '#/components/schemas/Uuid'}
        invoice_id: {$ref: '#/components/schemas/Uuid'}
        run_id: {allOf: [{$ref: '#/components/schemas/Uuid'}], nullable: true}
        origin: {type: string, enum: [machine, human]}
        fields: {$ref: '#/components/schemas/CandidateInvoiceFields'}
        created_at: {$ref: '#/components/schemas/Timestamp'}
        is_current: {type: boolean}
        supersedes_revision_id: {allOf: [{$ref: '#/components/schemas/Uuid'}], nullable: true}
    Evidence:
      type: object
      additionalProperties: false
      required: [evidence_id, revision_id, field_name, evidence_kind, payload, parser_warnings]
      properties:
        evidence_id: {$ref: '#/components/schemas/Uuid'}
        revision_id: {$ref: '#/components/schemas/Uuid'}
        field_name: {type: string}
        evidence_kind: {type: string, enum: [source_region, extracted_text, provider_signal, missing]}
        payload: {type: object, additionalProperties: true, nullable: true, description: Versioned safe evidence only; never interpreted as business truth.}
        parser_warnings: {type: array, items: {type: string}}
    Finding:
      type: object
      additionalProperties: false
      required: [finding_id, revision_id, finding_type, severity, blocking, disposition, evidence_hash, message]
      properties:
        finding_id: {$ref: '#/components/schemas/Uuid'}
        revision_id: {$ref: '#/components/schemas/Uuid'}
        finding_type: {type: string}
        severity: {$ref: '#/components/schemas/FindingSeverity'}
        blocking: {type: boolean}
        disposition: {type: string, enum: [unresolved, accepted, corrected, duplicate_confirmed, marked_distinct, not_applicable]}
        evidence_hash: {type: string, pattern: '^[a-f0-9]{64}$'}
        message: {type: string}
        evidence_ids: {type: array, items: {$ref: '#/components/schemas/Uuid'}}
    ActionEligibility:
      type: object
      additionalProperties: false
      required: [edit, approve, reject, resolve_duplicate, reopen, reprocess, synchronize, retry_processing, delete]
      properties:
        edit: {$ref: '#/components/schemas/Eligibility'}
        approve: {$ref: '#/components/schemas/Eligibility'}
        reject: {$ref: '#/components/schemas/Eligibility'}
        resolve_duplicate: {$ref: '#/components/schemas/Eligibility'}
        reopen: {$ref: '#/components/schemas/Eligibility'}
        reprocess: {$ref: '#/components/schemas/Eligibility'}
        synchronize: {allOf: [{$ref: '#/components/schemas/Eligibility'}], description: May allow creation of a missing current-approved intent while an older same-row effect is remote-risk-bearing; allowance never implies worker claim or network-call eligibility.}
        retry_processing: {$ref: '#/components/schemas/Eligibility'}
        delete: {$ref: '#/components/schemas/Eligibility'}
    Eligibility:
      type: object
      additionalProperties: false
      required: [allowed, reason_code]
      properties:
        allowed: {type: boolean}
        reason_code: {type: string, nullable: true}
    InvoiceSummary:
      type: object
      required: [invoice_id, current_revision_id, approved_revision_id, display_identity, state_axes, completed, created_at, updated_at]
      properties:
        invoice_id: {$ref: '#/components/schemas/Uuid'}
        current_revision_id: {allOf: [{$ref: '#/components/schemas/Uuid'}], nullable: true}
        approved_revision_id: {allOf: [{$ref: '#/components/schemas/Uuid'}], nullable: true}
        display_identity: {type: string}
        vendor_name: {type: string, nullable: true}
        invoice_number: {type: string, nullable: true}
        state_axes: {$ref: '#/components/schemas/StateAxes'}
        completed: {type: boolean, description: Server-derived projection from the frozen completed formula; not an independent state axis.}
        created_at: {$ref: '#/components/schemas/Timestamp'}
        updated_at: {$ref: '#/components/schemas/Timestamp'}
    InvoiceDetail:
      allOf:
        - $ref: '#/components/schemas/InvoiceSummary'
        - type: object
          required: [state_version, current_revision, findings, evidence, runs, external_effects, action_eligibility]
          properties:
            state_version: {type: integer, minimum: 0}
            current_revision: {allOf: [{$ref: '#/components/schemas/Revision'}], nullable: true}
            findings: {type: array, items: {$ref: '#/components/schemas/Finding'}}
            evidence: {type: array, items: {$ref: '#/components/schemas/Evidence'}}
            runs: {type: array, items: {$ref: '#/components/schemas/AutomationRun'}}
            external_effects: {type: array, items: {$ref: '#/components/schemas/ExternalEffect'}}
            action_eligibility: {$ref: '#/components/schemas/ActionEligibility'}
    PageMeta:
      type: object
      additionalProperties: false
      required: [next_cursor, page_size]
      properties:
        next_cursor: {type: string, nullable: true}
        page_size: {type: integer}
    InvoicePage:
      type: object
      additionalProperties: false
      required: [items, page]
      properties:
        items: {type: array, items: {$ref: '#/components/schemas/InvoiceSummary'}}
        page: {$ref: '#/components/schemas/PageMeta'}
    UploadAccepted:
      type: object
      additionalProperties: false
      required: [invoice_id, processing_intent_id, run_id, processing_state]
      properties:
        invoice_id: {$ref: '#/components/schemas/Uuid'}
        processing_intent_id: {$ref: '#/components/schemas/Uuid'}
        run_id: {$ref: '#/components/schemas/Uuid'}
        processing_state: {$ref: '#/components/schemas/ProcessingState'}
    DashboardSummary:
      type: object
      additionalProperties: false
      required: [generated_at, counts, unavailable_sections, recent_activity, extraction_evidence_state, sheets_evidence_state]
      properties:
        generated_at: {$ref: '#/components/schemas/Timestamp'}
        counts: {$ref: '#/components/schemas/DashboardCounts'}
        unavailable_sections: {type: array, items: {type: string}}
        recent_activity: {type: array, items: {$ref: '#/components/schemas/HistoryItem'}}
        extraction_evidence_state: {type: string, enum: [deterministic_demo, credentialed_pending, credentialed_verified, failed]}
        sheets_evidence_state: {$ref: '#/components/schemas/VerificationState'}
    DashboardCounts:
      type: object
      additionalProperties: false
      required: [review_required, processing_or_recoverable, approved, external_action_required]
      properties:
        review_required: {type: integer, minimum: 0, nullable: true}
        processing_or_recoverable: {type: integer, minimum: 0, nullable: true}
        approved: {type: integer, minimum: 0, nullable: true}
        external_action_required: {type: integer, minimum: 0, nullable: true}
    HistoryItem:
      type: object
      additionalProperties: false
      required: [event_id, occurred_at, actor_origin, action, result]
      properties:
        event_id: {$ref: '#/components/schemas/Uuid'}
        occurred_at: {$ref: '#/components/schemas/Timestamp'}
        actor_origin: {type: string, enum: [operator, system]}
        action: {type: string}
        result: {type: string}
        invoice_id: {allOf: [{$ref: '#/components/schemas/Uuid'}], nullable: true}
        run_id: {allOf: [{$ref: '#/components/schemas/Uuid'}], nullable: true}
        effect_id: {allOf: [{$ref: '#/components/schemas/Sha256Hex'}], nullable: true}
        reason: {type: string, nullable: true}
    HistoryPage:
      type: object
      additionalProperties: false
      required: [items, page]
      properties:
        items: {type: array, items: {$ref: '#/components/schemas/HistoryItem'}}
        page: {$ref: '#/components/schemas/PageMeta'}
    ReviewQueueItem:
      allOf:
        - $ref: '#/components/schemas/InvoiceSummary'
        - type: object
          required: [blocking_findings, duplicate_state, review_age_seconds]
          properties:
            blocking_findings: {type: array, items: {$ref: '#/components/schemas/Finding'}}
            duplicate_state: {type: string, enum: [none, unresolved, confirmed, marked_distinct]}
            review_age_seconds: {type: integer, minimum: 0}
    ReviewQueuePage:
      type: object
      additionalProperties: false
      required: [items, page]
      properties:
        items: {type: array, items: {$ref: '#/components/schemas/ReviewQueueItem'}}
        page: {$ref: '#/components/schemas/PageMeta'}
    EditRevisionRequest:
      type: object
      additionalProperties: false
      required: [base_revision_id, fields]
      properties:
        base_revision_id: {$ref: '#/components/schemas/Uuid'}
        fields: {$ref: '#/components/schemas/InvoiceFields'}
        edit_reason: {type: string, maxLength: 1000, nullable: true}
    ApproveInvoiceRequest:
      type: object
      additionalProperties: false
      required: [revision_id]
      properties:
        revision_id: {$ref: '#/components/schemas/Uuid'}
        decision_note: {type: string, maxLength: 1000, nullable: true}
    ReasonRequest:
      type: object
      additionalProperties: false
      required: [reason]
      properties:
        reason: {type: string, minLength: 1, maxLength: 1000}
    DuplicateResolutionRequest:
      type: object
      additionalProperties: false
      required: [revision_id, finding_id, duplicate_evidence_hash, resolution]
      properties:
        revision_id: {$ref: '#/components/schemas/Uuid'}
        finding_id: {$ref: '#/components/schemas/Uuid'}
        duplicate_evidence_hash: {type: string, pattern: '^[a-f0-9]{64}$'}
        resolution: {type: string, enum: [confirm_duplicate, mark_distinct]}
        reason: {type: string, minLength: 1, maxLength: 1000, nullable: true, description: Required for mark_distinct.}
    ReprocessRequest:
      type: object
      additionalProperties: false
      required: [reason]
      properties:
        reason: {type: string, minLength: 1, maxLength: 1000}
        mode: {type: string, enum: [configured], default: configured}
    RetryRequest:
      type: object
      additionalProperties: false
      required: [reason]
      properties:
        reason: {type: string, minLength: 1, maxLength: 1000}
    SynchronizeInvoiceRequest:
      type: object
      additionalProperties: false
      required: [approved_revision_id]
      properties:
        approved_revision_id: {$ref: '#/components/schemas/Uuid'}
    ReconcileRequest:
      type: object
      additionalProperties: false
      required: [intent, reason]
      properties:
        intent: {type: string, enum: [ambiguous_reconcile, conflict_recheck]}
        reason: {type: string, minLength: 1, maxLength: 1000}
    DeleteInvoiceRequest:
      type: object
      additionalProperties: false
      required: [confirmation, reason_code, accept_local_only_if_remote_unknown]
      properties:
        confirmation: {type: string, enum: [delete_local_invoice_content]}
        reason_code: {type: string, minLength: 1, maxLength: 64}
        accept_local_only_if_remote_unknown: {type: boolean, default: false}
    DeletionStatus:
      type: object
      additionalProperties: false
      required: [deletion_request_id, invoice_id, state, remote_state_unknown]
      properties:
        deletion_request_id: {$ref: '#/components/schemas/Uuid'}
        invoice_id: {$ref: '#/components/schemas/Uuid'}
        state: {type: string, enum: [deletion_pending, deletion_failed, deleted]}
        remote_state_unknown: {type: boolean}
        failure_code: {type: string, nullable: true}
    Attempt:
      type: object
      additionalProperties: false
      required: [attempt_id, attempt_no, state, started_at, retry_disposition]
      properties:
        attempt_id: {$ref: '#/components/schemas/Uuid'}
        attempt_no: {type: integer, minimum: 1}
        state: {type: string}
        started_at: {$ref: '#/components/schemas/Timestamp'}
        ended_at: {allOf: [{$ref: '#/components/schemas/Timestamp'}], nullable: true}
        failure_category: {type: string, nullable: true}
        retry_disposition: {$ref: '#/components/schemas/RetryDisposition'}
        recovery_event: {type: string, nullable: true}
    AutomationRun:
      type: object
      additionalProperties: false
      required: [run_id, invoice_id, processing_intent_id, state, attempts, created_at, retry_eligible]
      properties:
        run_id: {$ref: '#/components/schemas/Uuid'}
        invoice_id: {$ref: '#/components/schemas/Uuid'}
        processing_intent_id: {$ref: '#/components/schemas/Uuid'}
        state: {$ref: '#/components/schemas/ProcessingState'}
        attempts: {type: array, items: {$ref: '#/components/schemas/Attempt'}}
        created_at: {$ref: '#/components/schemas/Timestamp'}
        ended_at: {allOf: [{$ref: '#/components/schemas/Timestamp'}], nullable: true}
        retry_eligible: {$ref: '#/components/schemas/Eligibility'}
    AutomationRunItem:
      type: object
      additionalProperties: false
      x-identity-by-kind: {processing: Uuid, external_effect: Sha256Hex}
      required: [item_id, kind, invoice_id, state, occurred_at, retry_disposition]
      properties:
        item_id:
          oneOf:
            - $ref: '#/components/schemas/Uuid'
            - $ref: '#/components/schemas/Sha256Hex'
          description: UUID when kind=processing; the complete 64-character Sheets effect identity when kind=external_effect. The value is never truncated or coerced between forms.
        kind: {type: string, enum: [processing, external_effect]}
        invoice_id: {$ref: '#/components/schemas/Uuid'}
        state: {type: string}
        occurred_at: {$ref: '#/components/schemas/Timestamp'}
        phase: {type: string}
        attempt_no: {type: integer, minimum: 0}
        failure_category: {type: string, nullable: true}
        retry_disposition: {$ref: '#/components/schemas/RetryDisposition'}
    AutomationRunPage:
      type: object
      additionalProperties: false
      required: [items, page]
      properties:
        items: {type: array, items: {$ref: '#/components/schemas/AutomationRunItem'}}
        page: {$ref: '#/components/schemas/PageMeta'}
    ExternalEffect:
      type: object
      additionalProperties: false
      required: [effect_id, effect_kind, invoice_id, revision_id, configuration_id, configuration_version, configuration_status, state, payload_hash, mapping_version, attempts, retry_eligible, reconcile_eligible, conflict_recheck_eligible, active_reconciliation_intent]
      properties:
        effect_id: {$ref: '#/components/schemas/Sha256Hex'}
        effect_kind: {type: string, enum: [google_sheets], description: P0 ExternalEffect represents Google Sheets only; CSV uses CsvSnapshot.}
        invoice_id: {$ref: '#/components/schemas/Uuid'}
        revision_id: {$ref: '#/components/schemas/Uuid'}
        configuration_id: {$ref: '#/components/schemas/Uuid'}
        configuration_version: {type: integer, minimum: 1}
        configuration_status: {type: string, enum: [current_enabled, current_disabled, superseded], description: Current relation of the effect's immutable bound version to workspace configuration authority; it does not rewrite effect history.}
        state: {$ref: '#/components/schemas/ExternalEffectState'}
        payload_hash: {type: string, pattern: '^[a-f0-9]{64}$'}
        mapping_version: {type: integer, minimum: 1, description: Immutable mapping version within the bound configuration.}
        attempts: {type: array, items: {$ref: '#/components/schemas/Attempt'}}
        retry_eligible: {allOf: [{$ref: '#/components/schemas/Eligibility'}], description: Sole action authority for retryExternalEffect on this effect; false while another same-logical-row effect is claimed, ambiguous, reconciling, or conflict.}
        reconcile_eligible: {allOf: [{$ref: '#/components/schemas/Eligibility'}], description: True only while state is ambiguous and a read-only reconciliation can be scheduled; false for conflict.}
        conflict_recheck_eligible: {allOf: [{$ref: '#/components/schemas/Eligibility'}], description: Sole action authority for a Human-triggered read-only conflict recheck on this effect; false for ordinary automatic reconciliation.}
        active_reconciliation_intent: {type: string, enum: [ambiguous_reconcile, conflict_recheck], nullable: true, description: The typed active recovery intent, or null when none is active.}
        last_failure_category: {type: string, nullable: true}
    CreateCsvSnapshotRequest:
      type: object
      additionalProperties: false
      required: [scope]
      properties:
        scope: {type: string, enum: [all_current_approved]}
    CsvSnapshot:
      type: object
      additionalProperties: false
      required: [csv_snapshot_id, state, selection_at, row_count, expires_at]
      properties:
        csv_snapshot_id: {$ref: '#/components/schemas/Uuid'}
        state: {type: string, enum: [generating, ready, failed, expired, invalidated], description: Non-ready states are never downloadable but do not by themselves prove physical artifact deletion; retained membership/artifact identity drives idempotent cleanup.}
        selection_at: {$ref: '#/components/schemas/Timestamp'}
        row_count: {type: integer, minimum: 0}
        artifact_sha256: {type: string, pattern: '^[a-f0-9]{64}$', nullable: true}
        expires_at: {$ref: '#/components/schemas/Timestamp'}
        failure_code: {type: string, nullable: true}
    SheetsMode:
      type: string
      enum: [not_configured, disabled, mock, live]
      description: not_configured is the server-projected first-start state and is not accepted by UpdateSheetsConfigurationRequest.
    SheetsColumnMapping:
      type: object
      additionalProperties: false
      required: [invoice_id, vendor_name, invoice_number, invoice_date, due_date, currency, subtotal, tax, total, approved_at]
      properties:
        invoice_id: {type: string, minLength: 1, maxLength: 200}
        vendor_name: {type: string, minLength: 1, maxLength: 200}
        invoice_number: {type: string, minLength: 1, maxLength: 200}
        invoice_date: {type: string, minLength: 1, maxLength: 200}
        due_date: {type: string, minLength: 1, maxLength: 200}
        currency: {type: string, minLength: 1, maxLength: 200}
        subtotal: {type: string, minLength: 1, maxLength: 200}
        tax: {type: string, minLength: 1, maxLength: 200}
        total: {type: string, minLength: 1, maxLength: 200}
        approved_at: {type: string, minLength: 1, maxLength: 200}
    SheetsConfiguration:
      type: object
      additionalProperties: false
      required: [configuration_id, version, mode, enabled, target, column_mapping, verification]
      properties:
        configuration_id: {allOf: [{$ref: '#/components/schemas/Uuid'}], nullable: true, description: Null only for the not_configured first-start projection.}
        version: {type: integer, minimum: 0, description: Zero only for the not_configured first-start projection.}
        mode: {$ref: '#/components/schemas/SheetsMode'}
        enabled: {type: boolean, description: False for not_configured/disabled; true for enabled mock/live configurations.}
        target: {allOf: [{$ref: '#/components/schemas/SheetsTarget'}], nullable: true, description: Null is valid only while not_configured/disabled.}
        column_mapping: {allOf: [{$ref: '#/components/schemas/SheetsColumnMapping'}], nullable: true, description: Null is valid only while not_configured/disabled.}
        verification: {$ref: '#/components/schemas/SheetsVerification'}
    SheetsTarget:
      type: object
      additionalProperties: false
      required: [spreadsheet_id, worksheet_id]
      properties:
        spreadsheet_id: {type: string, minLength: 1, maxLength: 512, description: Non-secret identifier displayed in safe form.}
        worksheet_id: {type: string, minLength: 1, maxLength: 512}
    UpdateSheetsConfigurationRequest:
      type: object
      additionalProperties: false
      required: [base_version, mode, enabled, target, column_mapping]
      properties:
        base_version: {type: integer, minimum: 0}
        mode: {type: string, enum: [disabled, mock, live], description: not_configured is server-projected and cannot be submitted.}
        enabled: {type: boolean, description: Must be false for disabled and true for mock/live.}
        target: {allOf: [{$ref: '#/components/schemas/SheetsTarget'}], nullable: true, description: May be null for disabled; required for mock/live.}
        column_mapping: {allOf: [{$ref: '#/components/schemas/SheetsColumnMapping'}], nullable: true, description: May be null for disabled; required for mock/live.}
    VerifySheetsRequest:
      type: object
      additionalProperties: false
      required: [configuration_version]
      properties:
        configuration_version: {type: integer, minimum: 1}
    SheetsVerification:
      type: object
      additionalProperties: false
      description: Runtime verification is asynchronous and credentialed. State is verified only when its credentialed checks and the read-only deterministic CI/test evidence required by the PRD have both passed; the Product API cannot trigger the fault suite.
      required: [verification_id, state, evidence_scopes_completed, credentialed_checks, deterministic_fault_checks]
      properties:
        verification_id: {allOf: [{$ref: '#/components/schemas/Uuid'}], nullable: true, description: Null for not_configured/not_applicable and until a verification intent exists.}
        state: {$ref: '#/components/schemas/VerificationState'}
        evidence_scopes_completed:
          type: array
          items: {type: string, enum: [mock_contract, credentialed_sandbox, deterministic_fault_evidence]}
          uniqueItems: true
        credentialed_checks:
          type: array
          items: {type: string, enum: [authentication, permissions, mapping, create, update, read, write, reconciliation_read]}
          uniqueItems: true
        deterministic_fault_checks:
          type: array
          description: Read-only evidence installed from CI/test results; never work requested by verifySheetsConfiguration.
          items: {type: string, enum: [quota_or_rate_limit, timeout, transient_failure, ambiguous_response, remote_conflict, safe_reconciliation]}
          uniqueItems: true
        verified_at: {allOf: [{$ref: '#/components/schemas/Timestamp'}], nullable: true}
        failure_category:
          type: string
          nullable: true
          enum: [AUTHENTICATION, PERMISSION, MAPPING, TRANSIENT, REMOTE_CONFLICT, AMBIGUOUS]
          description: Worker-produced terminal category; never a synchronous execution error after POST verification intent acceptance.
        request_id: {allOf: [{$ref: '#/components/schemas/Uuid'}], nullable: true}
    Health:
      type: object
      additionalProperties: false
      required: [status, checked_at, database, schema, document_store, worker, dispatcher, extraction_evidence_state, sheets_evidence_state]
      properties:
        status: {type: string, enum: [ready, degraded, not_ready]}
        checked_at: {$ref: '#/components/schemas/Timestamp'}
        database: {type: string, enum: [ready, unavailable]}
        schema: {type: string, enum: [ready, not_ready]}
        document_store: {type: string, enum: [ready, unavailable]}
        worker: {type: string, enum: [ready, stale, unavailable]}
        dispatcher: {type: string, enum: [ready, backlog_degraded]}
        extraction_evidence_state: {type: string, enum: [deterministic_demo, credentialed_pending, credentialed_verified, failed]}
        sheets_evidence_state: {$ref: '#/components/schemas/VerificationState'}

x-data-contracts:
  revision_identity:
    identity: revision_id
    rules:
      - Every machine candidate and human edit is append-only.
      - invoice_id and optional run_id are immutable ownership references.
      - Exactly one current business revision is selected by the invoice pointer; chronology alone is not authority.
      - A new revision never silently changes approved_revision_id.
      - A read projection maps an absent or uncertain core candidate value to explicit null; it never invents an empty string, zero, date, currency, money value, or other sentinel.
      - Human edit commands must satisfy strict InvoiceFields before a new human revision is appended.
      - A revision with any null required business value cannot become approved or authorize CSV/Sheets output.
  evidence_identity:
    identity: evidence_id
    owner: revision_id
    rules:
      - field_name and evidence_kind identify what actually exists; missing evidence remains missing.
      - Provider-native signals and source regions are preserved as versioned payloads but are not business truth.
      - No universal confidence value may be synthesized.
  finding_identity:
    identity: finding_id
    owner: revision_id
    duplicate_binding: [revision_id, duplicate_evidence_hash]
    rules:
      - Blocking findings require an accepted disposition before approval.
      - Duplicate candidates use NFKC, trim, internal-whitespace collapse, Unicode case-fold of vendor_name plus invoice_number; punctuation is retained and fuzzy matching is forbidden.
      - Date, currency, and total are evidence only and cannot suppress the duplicate finding.
  effect_identity:
    logical_sheets_row: [integration_configuration_id, spreadsheet_id, worksheet_id, invoice_id]
    sheets_effect_id: sha256(destination_identity, approved_revision_id, mapping_version), serialized as 64 lowercase hexadecimal characters
    rules:
      - The complete SHA-256 value is the database primary key, Product API effect_id, audit reference, and remote _invoiceflow_effect_id; no surrogate effect UUID exists.
      - Payload-hash mismatch under one effect identity is conflict.
      - A later approved revision updates the known logical Sheets row rather than appending another invoice row.
      - ExternalEffect is Google Sheets-only in P0; `not_required` and `required_not_created` are row-absent aggregate projections.
      - Every effect binds an immutable configuration ID/version, destination, mapping version, and payload hash. Only the current enabled configuration creates or claims unclaimed work.
      - The destination row coordinates every revision effect for one logical row. `claimed`, `ambiguous`, `reconciling`, and `conflict` fence every other claim; approval and a later deterministic intent may commit, but at most one effect has a frozen write grant and no second network call starts until the fence reaches a definite safe terminal state.
      - Disabling or superseding configuration cancels old unclaimed intended/retry_wait effects. A claim that wins the shared serialization point remains one truthful frozen call grant; its possible outcome cannot be hidden by a disabled projection.
      - Conflict recovery is Human-triggered and read-only. Only an exact technical identity/payload match marks success and releases the fence; mismatch, missing, or unknown evidence remains conflict.
  csv_snapshot_identity:
    identity: csv_snapshot_id
    membership: [csv_snapshot_id, invoice_id, approved_revision_id]
    rules:
      - CSV and Sheets identities never share replay, foreign-key, or uniqueness constraints.
      - Deleting any member invalidates a ready snapshot and removes every still-present containing managed artifact, including artifacts retained after expired, failed, or invalidated state; content-free snapshot metadata may remain.
      - Artifact identity and all snapshot membership remain discoverable until physical absence is confirmed. Only then may deletion clear all membership for each affected snapshot.
  csv_serialization:
    header: invoice_id,vendor_name,invoice_number,invoice_date,due_date,currency,subtotal,tax,total,approved_at
    selection: One row per active invoice using its non-null current approved pointer in one PostgreSQL REPEATABLE READ selection; the revision must belong to the invoice, have a matching accepted decision and no unresolved blocking finding, while rejected/deletion-pending/deleted/unapproved/non-pointer revisions are excluded. A newer unapproved candidate does not suppress the approved pointer.
    ordering: approved_at ascending, then invoice_id ascending.
    encoding: UTF-8 with BOM
    record_format: RFC 4180 quoting with CRLF
    dates: ISO YYYY-MM-DD
    timestamps: UTC RFC 3339
    decimals: Dot separator, no grouping, currency minor-unit scale from a versioned ISO-4217 metadata snapshot.
    absent_optional: Empty field
    spreadsheet_safety: After Unicode normalization, prefix text beginning with '=', '+', '-', '@', tab, or carriage return with one apostrophe; typed numeric/date fields are never rendered from source strings.
```
