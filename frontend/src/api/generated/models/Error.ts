/* generated using openapi-typescript-codegen -- do not edit */
/* istanbul ignore file */
/* tslint:disable */
/* eslint-disable */
import type { ErrorCode } from './ErrorCode';
import type { FieldError } from './FieldError';
import type { RetryInfo } from './RetryInfo';
import type { Uuid } from './Uuid';
export type Error = {
    code: ErrorCode;
    /**
     * Safe operator-facing message
     */
    message: string;
    request_id: Uuid;
    field_errors: Array<FieldError>;
    retry: RetryInfo;
    current_etag: string | null;
};

