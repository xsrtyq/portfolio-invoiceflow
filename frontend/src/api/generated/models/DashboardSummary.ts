/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { DashboardCounts } from './DashboardCounts';
import type { HistoryItem } from './HistoryItem';
import type { Timestamp } from './Timestamp';
import type { VerificationState } from './VerificationState';
export type DashboardSummary = {
    generated_at: Timestamp;
    counts: DashboardCounts;
    unavailable_sections: Array<string>;
    recent_activity: Array<HistoryItem>;
    extraction_evidence_state: 'deterministic_demo' | 'credentialed_pending' | 'credentialed_verified' | 'failed';
    sheets_evidence_state: VerificationState;
};

