/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { SheetsConfiguration } from '../models/SheetsConfiguration';
import type { SheetsVerification } from '../models/SheetsVerification';
import type { UpdateSheetsConfigurationRequest } from '../models/UpdateSheetsConfigurationRequest';
import type { VerifySheetsRequest } from '../models/VerifySheetsRequest';
import type { CancelablePromise } from '../core/CancelablePromise';
import { OpenAPI } from '../core/OpenAPI';
import { request as __request } from '../core/request';
export class IntegrationsService {
    /**
     * Read non-secret Sheets mapping and truthful verification evidence state
     * @returns SheetsConfiguration Configuration without credentials, including the legal not_configured first-start projection with nullable target/mapping/verification identity.
     * @throws ApiError
     */
    public static getSheetsConfiguration(): CancelablePromise<SheetsConfiguration> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/integrations/sheets',
            errors: {
                401: `Authentication is missing, invalid, or expired.`,
                500: `An unexpected error occurred.`,
                503: `Required PostgreSQL or document-storage boundary is unavailable.`,
            },
        });
    }
    /**
     * Version and save non-secret Sheets configuration
     * @returns SheetsConfiguration Saved configuration; save does not imply verification
     * @throws ApiError
     */
    public static updateSheetsConfiguration({
        xCsrfToken,
        xIdempotencyKey,
        requestBody,
    }: {
        /**
         * Synchronizer token bound to the authenticated session.
         */
        xCsrfToken: string,
        /**
         * Authenticated business mutations bind workspace, actor, operation, and canonical non-secret request hash. Login and logout do not use this header or command receipts. Retained 30 days.
         */
        xIdempotencyKey: string,
        requestBody: UpdateSheetsConfigurationRequest,
    }): CancelablePromise<SheetsConfiguration> {
        return __request(OpenAPI, {
            method: 'PUT',
            url: '/integrations/sheets',
            headers: {
                'X-CSRF-Token': xCsrfToken,
                'X-Idempotency-Key': xIdempotencyKey,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                400: `Request syntax, cursor, filter, content, or precondition format is invalid.`,
                401: `Authentication is missing, invalid, or expired.`,
                403: `CSRF or same-origin protection failed.`,
                409: `Idempotency, state, configuration, or current durable work conflicts.`,
                422: `Typed business input failed field validation.`,
                500: `An unexpected error occurred.`,
                503: `Required PostgreSQL or document-storage boundary is unavailable.`,
            },
        });
    }
    /**
     * Start asynchronous credentialed verification for the current live configuration
     * @returns SheetsVerification Credentialed verification intent accepted in pending state; poll getSheetsConfiguration until this verification_id is terminal.
     * @throws ApiError
     */
    public static verifySheetsConfiguration({
        xCsrfToken,
        xIdempotencyKey,
        requestBody,
    }: {
        /**
         * Synchronizer token bound to the authenticated session.
         */
        xCsrfToken: string,
        /**
         * Authenticated business mutations bind workspace, actor, operation, and canonical non-secret request hash. Login and logout do not use this header or command receipts. Retained 30 days.
         */
        xIdempotencyKey: string,
        requestBody: VerifySheetsRequest,
    }): CancelablePromise<SheetsVerification> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/integrations/sheets/verify',
            headers: {
                'X-CSRF-Token': xCsrfToken,
                'X-Idempotency-Key': xIdempotencyKey,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                400: `Request syntax, cursor, filter, content, or precondition format is invalid.`,
                401: `Authentication is missing, invalid, or expired.`,
                403: `CSRF or same-origin protection failed.`,
                409: `Idempotency, state, configuration, or current durable work conflicts.`,
                500: `An unexpected error occurred.`,
                503: `Required PostgreSQL or document-storage boundary is unavailable.`,
            },
        });
    }
}
