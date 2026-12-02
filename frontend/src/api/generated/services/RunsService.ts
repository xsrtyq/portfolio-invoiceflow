/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { AutomationRun } from '../models/AutomationRun';
import type { AutomationRunPage } from '../models/AutomationRunPage';
import type { ExternalEffect } from '../models/ExternalEffect';
import type { ReconcileRequest } from '../models/ReconcileRequest';
import type { RetryRequest } from '../models/RetryRequest';
import type { Sha256Hex } from '../models/Sha256Hex';
import type { SynchronizeInvoiceRequest } from '../models/SynchronizeInvoiceRequest';
import type { Uuid } from '../models/Uuid';
import type { CancelablePromise } from '../core/CancelablePromise';
import { OpenAPI } from '../core/OpenAPI';
import { request as __request } from '../core/request';
export class RunsService {
    /**
     * List processing runs and external-effect attempts with explicit kinds
     * @returns AutomationRunPage Stable chronological page
     * @throws ApiError
     */
    public static listAutomationRuns({
        cursor,
        pageSize = 25,
        kind,
        state,
        invoiceId,
    }: {
        /**
         * Opaque signed keyset cursor scoped to filters and ordering.
         */
        cursor?: string,
        pageSize?: number,
        kind?: 'processing' | 'external_effect',
        state?: string,
        invoiceId?: Uuid,
    }): CancelablePromise<AutomationRunPage> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/automation-runs',
            query: {
                'cursor': cursor,
                'page_size': pageSize,
                'kind': kind,
                'state': state,
                'invoice_id': invoiceId,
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
     * Read processing-run detail
     * @returns AutomationRun Run, attempts, recovery disposition, and eligible actions
     * @throws ApiError
     */
    public static getAutomationRun({
        runId,
    }: {
        runId: Uuid,
    }): CancelablePromise<AutomationRun> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/automation-runs/{run_id}',
            path: {
                'run_id': runId,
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
     * Schedule a safe retry for a stable retryable processing failure
     * @returns AutomationRun Durable processing intent/run accepted; queue publication may follow after commit
     * @throws ApiError
     */
    public static retryProcessing({
        invoiceId,
        runId,
        xCsrfToken,
        xIdempotencyKey,
        ifMatch,
        requestBody,
    }: {
        invoiceId: Uuid,
        runId: Uuid,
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
        requestBody: RetryRequest,
    }): CancelablePromise<AutomationRun> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/invoices/{invoice_id}/runs/{run_id}/retry',
            path: {
                'invoice_id': invoiceId,
                'run_id': runId,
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
    /**
     * Retry only a definite retryable external-effect failure
     * @returns ExternalEffect Definite retry scheduled
     * @throws ApiError
     */
    public static retryExternalEffect({
        invoiceId,
        effectId,
        xCsrfToken,
        xIdempotencyKey,
        ifMatch,
        requestBody,
    }: {
        invoiceId: Uuid,
        effectId: Sha256Hex,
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
        requestBody: RetryRequest,
    }): CancelablePromise<ExternalEffect> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/invoices/{invoice_id}/effects/{effect_id}/retry',
            path: {
                'invoice_id': invoiceId,
                'effect_id': effectId,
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
    /**
     * Read one external effect, its attempts, and recovery eligibility
     * @returns ExternalEffect External-effect detail
     * @throws ApiError
     */
    public static getExternalEffect({
        invoiceId,
        effectId,
    }: {
        invoiceId: Uuid,
        effectId: Sha256Hex,
    }): CancelablePromise<ExternalEffect> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/invoices/{invoice_id}/effects/{effect_id}',
            path: {
                'invoice_id': invoiceId,
                'effect_id': effectId,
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
     * Create or return the deterministic Sheets effect for the active invoice's current approved pointer
     * @returns ExternalEffect Deterministic effect intent durably exists; network work occurs after commit
     * @throws ApiError
     */
    public static synchronizeInvoice({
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
        requestBody: SynchronizeInvoiceRequest,
    }): CancelablePromise<ExternalEffect> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/invoices/{invoice_id}/synchronize',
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
    /**
     * Schedule typed read-only recovery for an ambiguous result or a Human-requested conflict recheck
     * @returns ExternalEffect Typed read-only reconciliation intent durably scheduled or shared
     * @throws ApiError
     */
    public static reconcileExternalEffect({
        invoiceId,
        effectId,
        xCsrfToken,
        xIdempotencyKey,
        ifMatch,
        requestBody,
    }: {
        invoiceId: Uuid,
        effectId: Sha256Hex,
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
        requestBody: ReconcileRequest,
    }): CancelablePromise<ExternalEffect> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/invoices/{invoice_id}/effects/{effect_id}/reconcile',
            path: {
                'invoice_id': invoiceId,
                'effect_id': effectId,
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
