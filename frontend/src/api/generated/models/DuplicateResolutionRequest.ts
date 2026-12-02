/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { Uuid } from './Uuid';
export type DuplicateResolutionRequest = {
    revision_id: Uuid;
    finding_id: Uuid;
    duplicate_evidence_hash: string;
    resolution: 'confirm_duplicate' | 'mark_distinct';
    /**
     * Required for mark_distinct.
     */
    reason?: string | null;
};

