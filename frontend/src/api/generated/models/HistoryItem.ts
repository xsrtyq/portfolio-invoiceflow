/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { Sha256Hex } from './Sha256Hex';
import type { Timestamp } from './Timestamp';
import type { Uuid } from './Uuid';
export type HistoryItem = {
    event_id: Uuid;
    occurred_at: Timestamp;
    actor_origin: 'operator' | 'system';
    action: string;
    result: string;
    invoice_id?: Uuid | null;
    run_id?: Uuid | null;
    effect_id?: Sha256Hex | null;
    reason?: string | null;
};

