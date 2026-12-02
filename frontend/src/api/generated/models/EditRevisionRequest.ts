/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { InvoiceFields } from './InvoiceFields';
import type { Uuid } from './Uuid';
export type EditRevisionRequest = {
    base_revision_id: Uuid;
    fields: InvoiceFields;
    edit_reason?: string | null;
};

