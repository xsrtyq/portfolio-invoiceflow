/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { Date } from './Date';
import type { DecimalMoney } from './DecimalMoney';
/**
 * Strict business fields for human edit commands and approval-capable revisions; core fields are non-null.
 */
export type InvoiceFields = {
    vendor_name: string;
    invoice_number: string;
    invoice_date: Date;
    due_date?: Date | null;
    currency: string;
    subtotal?: DecimalMoney | null;
    tax?: DecimalMoney | null;
    total: DecimalMoney;
};

