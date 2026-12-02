/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { Uuid } from './Uuid';
export type DeletionStatus = {
    deletion_request_id: Uuid;
    invoice_id: Uuid;
    state: 'deletion_pending' | 'deletion_failed' | 'deleted';
    remote_state_unknown: boolean;
    failure_code?: string | null;
};

