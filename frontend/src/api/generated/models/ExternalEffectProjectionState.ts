/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
/**
 * Aggregate state for the active current-approved context, except that a same-logical-row claimed/ambiguous/reconciling/conflict effect from an older revision retains remote-risk precedence until resolved. Other historical effects remain history; not_required and required_not_created never imply an ExternalEffect row.
 */
export type ExternalEffectProjectionState = 'not_required' | 'required_not_created' | 'intended' | 'claimed' | 'retry_wait' | 'succeeded' | 'failed_permanent' | 'ambiguous' | 'reconciling' | 'conflict' | 'cancelled';
