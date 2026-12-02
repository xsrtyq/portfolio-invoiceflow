/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { Finding } from './Finding';
import type { InvoiceSummary } from './InvoiceSummary';
export type ReviewQueueItem = (InvoiceSummary & {
    blocking_findings: Array<Finding>;
    duplicate_state: 'none' | 'unresolved' | 'confirmed' | 'marked_distinct';
    review_age_seconds: number;
});

