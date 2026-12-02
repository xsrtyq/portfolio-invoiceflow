/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { CreateCsvSnapshotRequest } from '../models/CreateCsvSnapshotRequest';
import type { CsvSnapshot } from '../models/CsvSnapshot';
import type { Uuid } from '../models/Uuid';
import type { CancelablePromise } from '../core/CancelablePromise';
import { OpenAPI } from '../core/OpenAPI';
import { request as __request } from '../core/request';
export class CsvService {
    /**
     * Create a consistent current-approved-revision CSV snapshot
     * @returns CsvSnapshot Snapshot identity and generation state
     * @throws ApiError
     */
    public static createCsvSnapshot({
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
        requestBody: CreateCsvSnapshotRequest,
    }): CancelablePromise<CsvSnapshot> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/csv-snapshots',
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
    /**
     * Read CSV snapshot generation/download state
     * @returns CsvSnapshot Snapshot state
     * @throws ApiError
     */
    public static getCsvSnapshot({
        csvSnapshotId,
    }: {
        csvSnapshotId: Uuid,
    }): CancelablePromise<CsvSnapshot> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/csv-snapshots/{csv_snapshot_id}',
            path: {
                'csv_snapshot_id': csvSnapshotId,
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
     * Stream a ready unexpired CSV artifact
     * @returns binary UTF-8 BOM, RFC 4180, CRLF CSV artifact
     * @throws ApiError
     */
    public static downloadCsvSnapshot({
        csvSnapshotId,
    }: {
        csvSnapshotId: Uuid,
    }): CancelablePromise<Blob> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/csv-snapshots/{csv_snapshot_id}/download',
            path: {
                'csv_snapshot_id': csvSnapshotId,
            },
            errors: {
                401: `Authentication is missing, invalid, or expired.`,
                404: `Resource is absent, deleted, or not visible in this workspace.`,
                409: `Idempotency, state, configuration, or current durable work conflicts.`,
                410: `Protected artifact expired and cannot be downloaded.`,
                500: `An unexpected error occurred.`,
                503: `Required PostgreSQL or document-storage boundary is unavailable.`,
            },
        });
    }
}
