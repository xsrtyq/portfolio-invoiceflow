/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { Attempt } from './Attempt';
import type { Eligibility } from './Eligibility';
import type { ProcessingState } from './ProcessingState';
import type { Timestamp } from './Timestamp';
import type { Uuid } from './Uuid';
export type AutomationRun = {
    run_id: Uuid;
    invoice_id: Uuid;
    processing_intent_id: Uuid;
    state: ProcessingState;
    attempts: Array<Attempt>;
    created_at: Timestamp;
    ended_at?: Timestamp | null;
    retry_eligible: Eligibility;
};

