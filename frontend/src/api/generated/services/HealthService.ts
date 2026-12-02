/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { Health } from '../models/Health';
import type { CancelablePromise } from '../core/CancelablePromise';
import { OpenAPI } from '../core/OpenAPI';
import { request as __request } from '../core/request';
export class HealthService {
    /**
     * Return minimal non-sensitive readiness and degraded-state metadata
     * @returns Health API can serve safely; optional worker/integration state may be degraded
     * @throws ApiError
     */
    public static getHealth(): CancelablePromise<Health> {
        return __request({ ...OpenAPI, BASE: '' }, {
            method: 'GET',
            url: '/health',
            errors: {
                500: `An unexpected error occurred.`,
                503: `PostgreSQL/schema or required document storage is unavailable`,
            },
        });
    }
}
