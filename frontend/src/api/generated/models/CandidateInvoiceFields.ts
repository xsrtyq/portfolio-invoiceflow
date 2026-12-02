/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { Date } from './Date';
import type { DecimalMoney } from './DecimalMoney';
/**
 * Read-only revision projection. Core keys are present but nullable so a legitimate incomplete machine candidate remains visible; null means missing data and is never a fabricated business value. Optional fields may be omitted or null.
 */
export type CandidateInvoiceFields = {
    vendor_name: string | null;
    invoice_number: string | null;
    invoice_date: Date | null;
    due_date?: Date | null;
    currency: string | null;
    subtotal?: DecimalMoney | null;
    tax?: DecimalMoney | null;
    total: DecimalMoney | null;
};

