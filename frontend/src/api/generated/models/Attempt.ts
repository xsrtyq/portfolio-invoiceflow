/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { RetryDisposition } from './RetryDisposition';
import type { Timestamp } from './Timestamp';
import type { Uuid } from './Uuid';
export type Attempt = {
    attempt_id: Uuid;
    attempt_no: number;
    state: string;
    started_at: Timestamp;
    ended_at?: Timestamp | null;
    failure_category?: string | null;
    retry_disposition: RetryDisposition;
    recovery_event?: string | null;
};

