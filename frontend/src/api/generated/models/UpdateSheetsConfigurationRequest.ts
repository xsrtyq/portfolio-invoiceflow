/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { SheetsColumnMapping } from './SheetsColumnMapping';
import type { SheetsTarget } from './SheetsTarget';
export type UpdateSheetsConfigurationRequest = {
    base_version: number;
    /**
     * not_configured is server-projected and cannot be submitted.
     */
    mode: 'disabled' | 'mock' | 'live';
    /**
     * Must be false for disabled and true for mock/live.
     */
    enabled: boolean;
    /**
     * May be null for disabled; required for mock/live.
     */
    target: SheetsTarget | null;
    /**
     * May be null for disabled; required for mock/live.
     */
    column_mapping: SheetsColumnMapping | null;
};

