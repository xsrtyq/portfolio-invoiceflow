/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { DeleteInvoiceRequest } from '../models/DeleteInvoiceRequest';
import type { DeletionStatus } from '../models/DeletionStatus';
import type { ExternalEffectProjectionState } from '../models/ExternalEffectProjectionState';
import type { HistoryPage } from '../models/HistoryPage';
import type { InvoiceDetail } from '../models/InvoiceDetail';
import type { InvoiceLifecycle } from '../models/InvoiceLifecycle';
import type { InvoicePage } from '../models/InvoicePage';
import type { ProcessingState } from '../models/ProcessingState';
import type { ReviewState } from '../models/ReviewState';
import type { UploadAccepted } from '../models/UploadAccepted';
import type { Uuid } from '../models/Uuid';
import type { CancelablePromise } from '../core/CancelablePromise';
import { OpenAPI } from '../core/OpenAPI';
import { request as __request } from '../core/request';
export class InvoicesService {
    /**
     * List invoices with independent state axes
     * @returns InvoicePage Stable keyset page ordered by updated_at desc then invoice_id desc
     * @throws ApiError
     */
    public static listInvoices({
        cursor,
        pageSize = 25,
        q,
        lifecycle,
        processingState,
        reviewState,
        externalEffectState,
    }: {
        /**
         * Opaque signed keyset cursor scoped to filters and ordering.
         */
        cursor?: string,
        pageSize?: number,
        q?: string,
        lifecycle?: InvoiceLifecycle,
        processingState?: ProcessingState,
        reviewState?: ReviewState,
        externalEffectState?: ExternalEffectProjectionState,
    }): CancelablePromise<InvoicePage> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/invoices',
            query: {
                'cursor': cursor,
                'page_size': pageSize,
                'q': q,
                'lifecycle': lifecycle,
                'processing_state': processingState,
                'review_state': reviewState,
                'external_effect_state': externalEffectState,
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
     * Validate and durably accept one invoice document
     * The worker processes only the three bundled synthetic PDF samples. Other preflight-valid uploads fail permanently with DEMO_SAMPLE_REQUIRED in the run record.
     * @returns UploadAccepted Invoice, retained asset, and initial processing intent committed durably
     * @throws ApiError
     */
    public static uploadInvoice({
        xCsrfToken,
        xIdempotencyKey,
        formData,
    }: {
        /**
         * Synchronizer token bound to the authenticated session.
         */
        xCsrfToken: string,
        /**
         * Authenticated business mutations bind workspace, actor, operation, and canonical non-secret request hash. Login and logout do not use this header or command receipts. Retained 30 days.
         */
        xIdempotencyKey: string,
        formData: {
            document: Blob;
        },
    }): CancelablePromise<UploadAccepted> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/invoices',
            headers: {
                'X-CSRF-Token': xCsrfToken,
                'X-Idempotency-Key': xIdempotencyKey,
            },
            formData: formData,
            mediaType: 'multipart/form-data',
            errors: {
                400: `Request syntax, cursor, filter, content, or precondition format is invalid.`,
                401: `Authentication is missing, invalid, or expired.`,
                403: `CSRF or same-origin protection failed.`,
                409: `Idempotency, state, configuration, or current durable work conflicts.`,
                413: `Configured byte/page/pixel bound exceeded.`,
                415: `Actual content is unsupported or mismatches its declaration.`,
                429: `Login or intake capacity limit reached.`,
                500: `An unexpected error occurred.`,
                503: `Required PostgreSQL or document-storage boundary is unavailable.`,
            },
        });
    }
    /**
     * Read current invoice detail and action eligibility
     * @returns InvoiceDetail Current resource
     * @throws ApiError
     */
    public static getInvoice({
        invoiceId,
    }: {
        invoiceId: Uuid,
    }): CancelablePromise<InvoiceDetail> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/invoices/{invoice_id}',
            path: {
                'invoice_id': invoiceId,
            },
            errors: {
                401: `Authentication is missing, invalid, or expired.`,
                404: `Resource is absent, deleted, or not visible in this workspace.`,
                500: `An unexpected error occurred.`,
                503: `PostgreSQL connection is unavailable.`,
            },
        });
    }
    /**
     * Begin or resume authenticated local deletion
     * @returns DeletionStatus Deletion intent accepted; completion is asynchronous
     * @throws ApiError
     */
    public static deleteInvoice({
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
        requestBody: DeleteInvoiceRequest,
    }): CancelablePromise<DeletionStatus> {
        return __request(OpenAPI, {
            method: 'DELETE',
            url: '/invoices/{invoice_id}',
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
                503: `Required PostgreSQL or document-storage boundary is unavailable.`,
            },
        });
    }
    /**
     * Stream the retained source without exposing its locator
     * @returns binary PDF, JPEG, or PNG source stream
     * @throws ApiError
     */
    public static getInvoiceDocument({
        invoiceId,
    }: {
        invoiceId: Uuid,
    }): CancelablePromise<Blob> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/invoices/{invoice_id}/document',
            path: {
                'invoice_id': invoiceId,
            },
            errors: {
                401: `Authentication is missing, invalid, or expired.`,
                404: `Resource is absent, deleted, or not visible in this workspace.`,
                500: `An unexpected error occurred.`,
                503: `Required PostgreSQL or document-storage boundary is unavailable.`,
            },
        });
    }
    /**
     * List immutable invoice history
     * @returns HistoryPage Chronological history page
     * @throws ApiError
     */
    public static listInvoiceHistory({
        invoiceId,
        cursor,
        pageSize = 25,
    }: {
        invoiceId: Uuid,
        /**
         * Opaque signed keyset cursor scoped to filters and ordering.
         */
        cursor?: string,
        pageSize?: number,
    }): CancelablePromise<HistoryPage> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/invoices/{invoice_id}/history',
            path: {
                'invoice_id': invoiceId,
            },
            query: {
                'cursor': cursor,
                'page_size': pageSize,
            },
            errors: {
                400: `Request syntax, cursor, filter, content, or precondition format is invalid.`,
                401: `Authentication is missing, invalid, or expired.`,
                404: `Resource is absent, deleted, or not visible in this workspace.`,
                500: `An unexpected error occurred.`,
                503: `PostgreSQL connection is unavailable.`,
            },
        });
    }
}
