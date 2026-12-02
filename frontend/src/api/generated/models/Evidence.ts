/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { Uuid } from './Uuid';
export type Evidence = {
    evidence_id: Uuid;
    revision_id: Uuid;
    field_name: string;
    evidence_kind: 'source_region' | 'extracted_text' | 'provider_signal' | 'missing';
    /**
     * Versioned safe evidence only; never interpreted as business truth.
     */
    payload: Record<string, any> | null;
    parser_warnings: Array<string>;
};

