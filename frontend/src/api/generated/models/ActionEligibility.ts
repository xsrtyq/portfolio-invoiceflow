/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { Eligibility } from './Eligibility';
export type ActionEligibility = {
    edit: Eligibility;
    approve: Eligibility;
    reject: Eligibility;
    resolve_duplicate: Eligibility;
    reopen: Eligibility;
    reprocess: Eligibility;
    /**
     * May allow creation of a missing current-approved intent while an older same-row effect is remote-risk-bearing; allowance never implies worker claim or network-call eligibility.
     */
    synchronize: Eligibility;
    retry_processing: Eligibility;
    delete: Eligibility;
};

