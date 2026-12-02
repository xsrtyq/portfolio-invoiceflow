/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { Timestamp } from './Timestamp';
import type { Uuid } from './Uuid';
export type CsvSnapshot = {
    csv_snapshot_id: Uuid;
    /**
     * Non-ready states are never downloadable but do not by themselves prove physical artifact deletion; retained membership/artifact identity drives idempotent cleanup.
     */
    state: 'generating' | 'ready' | 'failed' | 'expired' | 'invalidated';
    selection_at: Timestamp;
    row_count: number;
    artifact_sha256?: string | null;
    expires_at: Timestamp;
    failure_code?: string | null;
};

