/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { Operator } from './Operator';
import type { Timestamp } from './Timestamp';
export type Session = {
    operator: Operator;
    readonly csrf_token: string;
    idle_expires_at: Timestamp;
    absolute_expires_at: Timestamp;
};

