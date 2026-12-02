/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { LoginRequest } from '../models/LoginRequest';
import type { Session } from '../models/Session';
import type { CancelablePromise } from '../core/CancelablePromise';
import { OpenAPI } from '../core/OpenAPI';
import { request as __request } from '../core/request';
export class SessionService {
    /**
     * Establish the local operator session
     * @returns Session Session established; the cookie is set and the CSRF token is returned only in the body.
     * @throws ApiError
     */
    public static login({
        origin,
        requestBody,
    }: {
        /**
         * Must exactly match the configured same-origin allowlist.
         */
        origin: string,
        requestBody: LoginRequest,
    }): CancelablePromise<Session> {
        return __request(OpenAPI, {
            method: 'POST',
            url: '/session/login',
            headers: {
                'Origin': origin,
            },
            body: requestBody,
            mediaType: 'application/json',
            errors: {
                400: `Origin is not allowed, or the JSON login request is absent, malformed or fails the input schema.`,
                401: `Authentication is missing, invalid, or expired.`,
                429: `Login or intake capacity limit reached.`,
                500: `An unexpected error occurred.`,
                503: `The login database connection is unavailable.`,
            },
        });
    }
    /**
     * Read the current session and synchronizer CSRF token
     * @returns Session Active session
     * @throws ApiError
     */
    public static getSession(): CancelablePromise<Session> {
        return __request(OpenAPI, {
            method: 'GET',
            url: '/session',
            errors: {
                401: `Authentication is missing, invalid, or expired.`,
                500: `An unexpected error occurred.`,
            },
        });
    }
    /**
     * Revoke the current session or clear an already inactive session cookie
     * @returns void
     * @throws ApiError
     */
    public static logout({
        xCsrfToken,
    }: {
        /**
         * Required only when the presented cookie resolves to an active session.
         */
        xCsrfToken?: string,
    }): CancelablePromise<void> {
        return __request(OpenAPI, {
            method: 'DELETE',
            url: '/session',
            headers: {
                'X-CSRF-Token': xCsrfToken,
            },
            errors: {
                403: `CSRF or same-origin protection failed.`,
                500: `An unexpected error occurred.`,
            },
        });
    }
}
