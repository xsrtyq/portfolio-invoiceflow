/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { ActionEligibility } from './ActionEligibility';
import type { AutomationRun } from './AutomationRun';
import type { Evidence } from './Evidence';
import type { ExternalEffect } from './ExternalEffect';
import type { Finding } from './Finding';
import type { InvoiceSummary } from './InvoiceSummary';
import type { Revision } from './Revision';
export type InvoiceDetail = (InvoiceSummary & {
    state_version: number;
    current_revision: Revision | null;
    findings: Array<Finding>;
    evidence: Array<Evidence>;
    runs: Array<AutomationRun>;
    external_effects: Array<ExternalEffect>;
    action_eligibility: ActionEligibility;
});

