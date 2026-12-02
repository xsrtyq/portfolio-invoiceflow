/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { Timestamp } from './Timestamp';
import type { VerificationState } from './VerificationState';
export type Health = {
    status: 'ready' | 'degraded' | 'not_ready';
    checked_at: Timestamp;
    database: 'ready' | 'unavailable';
    schema: 'ready' | 'not_ready';
    document_store: 'ready' | 'unavailable';
    worker: 'ready' | 'stale' | 'unavailable';
    dispatcher: 'ready' | 'backlog_degraded';
    extraction_evidence_state: 'deterministic_demo' | 'credentialed_pending' | 'credentialed_verified' | 'failed';
    sheets_evidence_state: VerificationState;
};

