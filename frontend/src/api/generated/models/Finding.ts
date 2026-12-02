/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { FindingSeverity } from './FindingSeverity';
import type { Uuid } from './Uuid';
export type Finding = {
    finding_id: Uuid;
    revision_id: Uuid;
    finding_type: string;
    severity: FindingSeverity;
    blocking: boolean;
    disposition: 'unresolved' | 'accepted' | 'corrected' | 'duplicate_confirmed' | 'marked_distinct' | 'not_applicable';
    evidence_hash: string;
    message: string;
    evidence_ids?: Array<Uuid>;
};

