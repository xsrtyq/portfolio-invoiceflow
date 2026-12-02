/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { ProcessingState } from './ProcessingState';
import type { Uuid } from './Uuid';
export type UploadAccepted = {
    invoice_id: Uuid;
    processing_intent_id: Uuid;
    run_id: Uuid;
    processing_state: ProcessingState;
};

