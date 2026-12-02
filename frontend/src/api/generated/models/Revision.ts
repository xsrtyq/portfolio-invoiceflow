/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { CandidateInvoiceFields } from './CandidateInvoiceFields';
import type { Timestamp } from './Timestamp';
import type { Uuid } from './Uuid';
export type Revision = {
    revision_id: Uuid;
    invoice_id: Uuid;
    run_id: Uuid | null;
    origin: 'machine' | 'human';
    fields: CandidateInvoiceFields;
    created_at: Timestamp;
    is_current: boolean;
    supersedes_revision_id?: Uuid | null;
};

