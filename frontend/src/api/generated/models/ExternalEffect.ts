/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { Attempt } from './Attempt';
import type { Eligibility } from './Eligibility';
import type { ExternalEffectState } from './ExternalEffectState';
import type { Sha256Hex } from './Sha256Hex';
import type { Uuid } from './Uuid';
export type ExternalEffect = {
    effect_id: Sha256Hex;
    /**
     * P0 ExternalEffect represents Google Sheets only; CSV uses CsvSnapshot.
     */
    effect_kind: 'google_sheets';
    invoice_id: Uuid;
    revision_id: Uuid;
    configuration_id: Uuid;
    configuration_version: number;
    /**
     * Current relation of the effect's immutable bound version to workspace configuration authority; it does not rewrite effect history.
     */
    configuration_status: 'current_enabled' | 'current_disabled' | 'superseded';
    state: ExternalEffectState;
    payload_hash: string;
    /**
     * Immutable mapping version within the bound configuration.
     */
    mapping_version: number;
    attempts: Array<Attempt>;
    /**
     * Sole action authority for retryExternalEffect on this effect; false while another same-logical-row effect is claimed
     */
    retry_eligible: Eligibility;
    /**
     * True only while state is ambiguous and a read-only reconciliation can be scheduled; false for conflict.
     */
    reconcile_eligible: Eligibility;
    /**
     * Sole action authority for a Human-triggered read-only conflict recheck on this effect; false for ordinary automatic reconciliation.
     */
    conflict_recheck_eligible: Eligibility;
    /**
     * The typed active recovery intent
     */
    active_reconciliation_intent: 'ambiguous_reconcile' | 'conflict_recheck' | null;
    last_failure_category?: string | null;
};

