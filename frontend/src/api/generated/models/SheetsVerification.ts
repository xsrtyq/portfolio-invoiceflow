/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { Timestamp } from './Timestamp';
import type { Uuid } from './Uuid';
import type { VerificationState } from './VerificationState';
/**
 * Runtime verification is asynchronous and credentialed. State is verified only when its credentialed checks and the read-only deterministic CI/test evidence required by the PRD have both passed; the Product API cannot trigger the fault suite.
 */
export type SheetsVerification = {
    /**
     * Null for not_configured/not_applicable and until a verification intent exists.
     */
    verification_id: Uuid | null;
    state: VerificationState;
    evidence_scopes_completed: Array<'mock_contract' | 'credentialed_sandbox' | 'deterministic_fault_evidence'>;
    credentialed_checks: Array<'authentication' | 'permissions' | 'mapping' | 'create' | 'update' | 'read' | 'write' | 'reconciliation_read'>;
    /**
     * Read-only evidence installed from CI/test results; never work requested by verifySheetsConfiguration.
     */
    deterministic_fault_checks: Array<'quota_or_rate_limit' | 'timeout' | 'transient_failure' | 'ambiguous_response' | 'remote_conflict' | 'safe_reconciliation'>;
    verified_at?: Timestamp | null;
    /**
     * Worker-produced terminal category; never a synchronous execution error after POST verification intent acceptance.
     */
    failure_category?: 'AUTHENTICATION' | 'PERMISSION' | 'MAPPING' | 'TRANSIENT' | 'REMOTE_CONFLICT' | 'AMBIGUOUS' | null;
    request_id?: Uuid | null;
};

