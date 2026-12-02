/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { SheetsColumnMapping } from './SheetsColumnMapping';
import type { SheetsMode } from './SheetsMode';
import type { SheetsTarget } from './SheetsTarget';
import type { SheetsVerification } from './SheetsVerification';
import type { Uuid } from './Uuid';
export type SheetsConfiguration = {
    /**
     * Null only for the not_configured first-start projection.
     */
    configuration_id: Uuid | null;
    /**
     * Zero only for the not_configured first-start projection.
     */
    version: number;
    mode: SheetsMode;
    /**
     * False for not_configured/disabled; true for enabled mock/live configurations.
     */
    enabled: boolean;
    /**
     * Null is valid only while not_configured/disabled.
     */
    target: SheetsTarget | null;
    /**
     * Null is valid only while not_configured/disabled.
     */
    column_mapping: SheetsColumnMapping | null;
    verification: SheetsVerification;
};

