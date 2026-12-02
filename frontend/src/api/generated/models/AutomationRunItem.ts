/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { RetryDisposition } from './RetryDisposition';
import type { Sha256Hex } from './Sha256Hex';
import type { Timestamp } from './Timestamp';
import type { Uuid } from './Uuid';
export type AutomationRunItem = {
    /**
     * UUID when kind=processing; the complete 64-character Sheets effect identity when kind=external_effect. The value is never truncated or coerced between forms.
     */
    item_id: (Uuid | Sha256Hex);
    kind: 'processing' | 'external_effect';
    invoice_id: Uuid;
    state: string;
    occurred_at: Timestamp;
    phase?: string;
    attempt_no?: number;
    failure_category?: string | null;
    retry_disposition: RetryDisposition;
};

