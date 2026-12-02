/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { ApproveInvoiceRequest } from '../models/ApproveInvoiceRequest';
import type { AutomationRun } from '../models/AutomationRun';
import type { DuplicateResolutionRequest } from '../models/DuplicateResolutionRequest';
import type { EditRevisionRequest } from '../models/EditRevisionRequest';
import type { FindingSeverity } from '../models/FindingSeverity';
import type { InvoiceDetail } from '../models/InvoiceDetail';
import type { ReasonRequest } from '../models/ReasonRequest';
import type { ReprocessRequest } from '../models/ReprocessRequest';
import type { ReviewQueuePage } from '../models/ReviewQueuePage';
import type { Uuid } from '../models/Uuid';
import type { CancelablePromise } from '../core/CancelablePromise';
import { OpenAPI } from '../core/OpenAPI';
import { request as __request } from '../core/request';
export class ReviewService {
    /**
     * List server-authoritative review eligibility
     * @returns ReviewQueuePage Stable review page
     * @throws ApiError
     */
    public static listReviewQueue({
        cursor,
        pageSize = 25,
        findingType,
        severity,
    }: {
        /**
         * Opaque signed keyset cursor scoped to filters and ordering.
         */
        cursor?: string,
        pageSize?: number,
        findingType?: string,
        severity?: FindingSeverity,
    }): CancelablePromise<ReviewQueuePage> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/review-queue',
            query: {
                'cursor': cursor,
                'page_size': pageSize,
                'finding_type': findingType,
                'severity': severity,
            },
            errors: {
                400: `Request syntax, cursor, filter, content, or precondition format is invalid.`,
                401: `Authentication is missing, invalid, or expired.`,
                500: `An unexpected error occurred.`,
                503: `PostgreSQL connection is unavailable.`,
            },
        });
    }
    /**
     * Append a human revision and recompute findings
     * @returns InvoiceDetail Durable current invoice state after mutation
     * @throws ApiError
     */
    public static editInvoiceRevision({
        invoiceId,
        xCsrfToken,
        xIdempotencyKey,
        ifMatch,
        requestBody,
    }: {
        invoiceId: Uuid,
        /**
         * Synchronizer token bound to the authenticated session.
         */
        xCsrfToken: string,
        /**
         * Authenticated business mutations bind workspace, actor, operation, and canonical non-secret request hash. Login and logout do not use this header or command receipts. Retained 30 days.
         */
        xIdempotencyKey: string,
        /**
         * Opaque strong ETag from the latest invoice read; wildcard is forbidden.
         */
        ifMatch: string,
        requestBody: EditRevisionRequest,
    }): CancelablePromise<InvoiceDetail> {
        return __request(OpenAPI, {
            method: 'PATCH',
            url: '/invoices/{invoice_id}/revision',
            path: {
                'invoice_id': invoiceId,
            },
            headers: {
                'X-CSRF-Token': xCsrfToken,
                'X-Idempotency-Key': xIdempotencyKey,
                'If-Match': ifMatch,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                400: `Request syntax, cursor, filter, content, or precondition format is invalid.`,
                401: `Authentication is missing, invalid, or expired.`,
                403: `CSRF or same-origin protection failed.`,
                404: `Resource is absent, deleted, or not visible in this workspace.`,
                409: `Idempotency, state, configuration, or current durable work conflicts.`,
                412: `If-Match does not match the current invoice context.`,
                422: `Typed business input failed field validation.`,
                500: `An unexpected error occurred.`,
            },
        });
    }
    /**
     * Approve the current eligible revision
     * @returns InvoiceDetail Durable current invoice state after mutation
     * @throws ApiError
     */
    public static approveInvoice({
        invoiceId,
        xCsrfToken,
        xIdempotencyKey,
        ifMatch,
        requestBody,
    }: {
        invoiceId: Uuid,
        /**
         * Synchronizer token bound to the authenticated session.
         */
        xCsrfToken: string,
        /**
         * Authenticated business mutations bind workspace, actor, operation, and canonical non-secret request hash. Login and logout do not use this header or command receipts. Retained 30 days.
         */
        xIdempotencyKey: string,
        /**
         * Opaque strong ETag from the latest invoice read; wildcard is forbidden.
         */
        ifMatch: string,
        requestBody: ApproveInvoiceRequest,
    }): CancelablePromise<InvoiceDetail> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/invoices/{invoice_id}/approve',
            path: {
                'invoice_id': invoiceId,
            },
            headers: {
                'X-CSRF-Token': xCsrfToken,
                'X-Idempotency-Key': xIdempotencyKey,
                'If-Match': ifMatch,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                400: `Request syntax, cursor, filter, content, or precondition format is invalid.`,
                401: `Authentication is missing, invalid, or expired.`,
                403: `CSRF or same-origin protection failed.`,
                404: `Resource is absent, deleted, or not visible in this workspace.`,
                409: `Idempotency, state, configuration, or current durable work conflicts.`,
                412: `If-Match does not match the current invoice context.`,
                422: `Typed business input failed field validation.`,
                500: `An unexpected error occurred.`,
            },
        });
    }
    /**
     * Reject with a required reason
     * @returns InvoiceDetail Durable current invoice state after mutation
     * @throws ApiError
     */
    public static rejectInvoice({
        invoiceId,
        xCsrfToken,
        xIdempotencyKey,
        ifMatch,
        requestBody,
    }: {
        invoiceId: Uuid,
        /**
         * Synchronizer token bound to the authenticated session.
         */
        xCsrfToken: string,
        /**
         * Authenticated business mutations bind workspace, actor, operation, and canonical non-secret request hash. Login and logout do not use this header or command receipts. Retained 30 days.
         */
        xIdempotencyKey: string,
        /**
         * Opaque strong ETag from the latest invoice read; wildcard is forbidden.
         */
        ifMatch: string,
        requestBody: ReasonRequest,
    }): CancelablePromise<InvoiceDetail> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/invoices/{invoice_id}/reject',
            path: {
                'invoice_id': invoiceId,
            },
            headers: {
                'X-CSRF-Token': xCsrfToken,
                'X-Idempotency-Key': xIdempotencyKey,
                'If-Match': ifMatch,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                400: `Request syntax, cursor, filter, content, or precondition format is invalid.`,
                401: `Authentication is missing, invalid, or expired.`,
                403: `CSRF or same-origin protection failed.`,
                404: `Resource is absent, deleted, or not visible in this workspace.`,
                409: `Idempotency, state, configuration, or current durable work conflicts.`,
                412: `If-Match does not match the current invoice context.`,
                422: `Typed business input failed field validation.`,
                500: `An unexpected error occurred.`,
                503: `Required PostgreSQL boundary is unavailable.`,
            },
        });
    }
    /**
     * Confirm duplicate or mark distinct against current evidence
     * @returns InvoiceDetail Durable current invoice state after mutation
     * @throws ApiError
     */
    public static resolveDuplicate({
        invoiceId,
        xCsrfToken,
        xIdempotencyKey,
        ifMatch,
        requestBody,
    }: {
        invoiceId: Uuid,
        /**
         * Synchronizer token bound to the authenticated session.
         */
        xCsrfToken: string,
        /**
         * Authenticated business mutations bind workspace, actor, operation, and canonical non-secret request hash. Login and logout do not use this header or command receipts. Retained 30 days.
         */
        xIdempotencyKey: string,
        /**
         * Opaque strong ETag from the latest invoice read; wildcard is forbidden.
         */
        ifMatch: string,
        requestBody: DuplicateResolutionRequest,
    }): CancelablePromise<InvoiceDetail> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/invoices/{invoice_id}/duplicate-resolution',
            path: {
                'invoice_id': invoiceId,
            },
            headers: {
                'X-CSRF-Token': xCsrfToken,
                'X-Idempotency-Key': xIdempotencyKey,
                'If-Match': ifMatch,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                400: `Request syntax, cursor, filter, content, or precondition format is invalid.`,
                401: `Authentication is missing, invalid, or expired.`,
                403: `CSRF or same-origin protection failed.`,
                404: `Resource is absent, deleted, or not visible in this workspace.`,
                409: `Idempotency, state, configuration, or current durable work conflicts.`,
                412: `If-Match does not match the current invoice context.`,
                422: `Typed business input failed field validation.`,
                500: `An unexpected error occurred.`,
            },
        });
    }
    /**
     * Reopen an eligible rejected invoice
     * @returns InvoiceDetail Durable current invoice state after mutation
     * @throws ApiError
     */
    public static reopenInvoice({
        invoiceId,
        xCsrfToken,
        xIdempotencyKey,
        ifMatch,
        requestBody,
    }: {
        invoiceId: Uuid,
        /**
         * Synchronizer token bound to the authenticated session.
         */
        xCsrfToken: string,
        /**
         * Authenticated business mutations bind workspace, actor, operation, and canonical non-secret request hash. Login and logout do not use this header or command receipts. Retained 30 days.
         */
        xIdempotencyKey: string,
        /**
         * Opaque strong ETag from the latest invoice read; wildcard is forbidden.
         */
        ifMatch: string,
        requestBody: ReasonRequest,
    }): CancelablePromise<InvoiceDetail> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/invoices/{invoice_id}/reopen',
            path: {
                'invoice_id': invoiceId,
            },
            headers: {
                'X-CSRF-Token': xCsrfToken,
                'X-Idempotency-Key': xIdempotencyKey,
                'If-Match': ifMatch,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                400: `Request syntax, cursor, filter, content, or precondition format is invalid.`,
                401: `Authentication is missing, invalid, or expired.`,
                403: `CSRF or same-origin protection failed.`,
                404: `Resource is absent, deleted, or not visible in this workspace.`,
                409: `Idempotency, state, configuration, or current durable work conflicts.`,
                412: `If-Match does not match the current invoice context.`,
                422: `Typed business input failed field validation.`,
                500: `An unexpected error occurred.`,
                503: `Required PostgreSQL boundary is unavailable.`,
            },
        });
    }
    /**
     * Create a new processing intent from the retained source
     * @returns AutomationRun Durable processing intent/run accepted; queue publication may follow after commit
     * @throws ApiError
     */
    public static reprocessInvoice({
        invoiceId,
        xCsrfToken,
        xIdempotencyKey,
        ifMatch,
        requestBody,
    }: {
        invoiceId: Uuid,
        /**
         * Synchronizer token bound to the authenticated session.
         */
        xCsrfToken: string,
        /**
         * Authenticated business mutations bind workspace, actor, operation, and canonical non-secret request hash. Login and logout do not use this header or command receipts. Retained 30 days.
         */
        xIdempotencyKey: string,
        /**
         * Opaque strong ETag from the latest invoice read; wildcard is forbidden.
         */
        ifMatch: string,
        requestBody: ReprocessRequest,
    }): CancelablePromise<AutomationRun> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/invoices/{invoice_id}/reprocess',
            path: {
                'invoice_id': invoiceId,
            },
            headers: {
                'X-CSRF-Token': xCsrfToken,
                'X-Idempotency-Key': xIdempotencyKey,
                'If-Match': ifMatch,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                400: `Request syntax, cursor, filter, content, or precondition format is invalid.`,
                401: `Authentication is missing, invalid, or expired.`,
                403: `CSRF or same-origin protection failed.`,
                404: `Resource is absent, deleted, or not visible in this workspace.`,
                409: `Idempotency, state, configuration, or current durable work conflicts.`,
                412: `If-Match does not match the current invoice context.`,
                500: `An unexpected error occurred.`,
                503: `Required PostgreSQL boundary is unavailable.`,
            },
        });
    }
}
