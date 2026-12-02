/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { DashboardSummary } from '../models/DashboardSummary';
import type { CancelablePromise } from '../core/CancelablePromise';
import { OpenAPI } from '../core/OpenAPI';
import { request as __request } from '../core/request';
export class DashboardService {
    /**
     * Return stored-state workflow counts and recent activity
     * @returns DashboardSummary Summary; unavailable sections are named rather than replaced with zero.
     * @throws ApiError
     */
    public static getDashboardSummary(): CancelablePromise<DashboardSummary> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/dashboard/summary',
            errors: {
                401: `Authentication is missing, invalid, or expired.`,
                500: `An unexpected error occurred.`,
                503: `Required PostgreSQL or document-storage boundary is unavailable.`,
            },
        });
    }
}
