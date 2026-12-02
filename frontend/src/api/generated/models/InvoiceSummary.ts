/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { StateAxes } from './StateAxes';
import type { Timestamp } from './Timestamp';
import type { Uuid } from './Uuid';
export type InvoiceSummary = {
    invoice_id: Uuid;
    current_revision_id: Uuid | null;
    approved_revision_id: Uuid | null;
    display_identity: string;
    vendor_name?: string | null;
    invoice_number?: string | null;
    state_axes: StateAxes;
    /**
     * Server-derived projection from the frozen completed formula; not an independent state axis.
     */
    completed: boolean;
    created_at: Timestamp;
    updated_at: Timestamp;
};

