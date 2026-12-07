import type { ExceptionOptionType as __ExceptionOptionType } from "@smithy/smithy-client";
import { ControlPlaneServiceServiceException as __BaseException } from "./ControlPlaneServiceServiceException";
/**
 * Returned with HTTP 500 when the service fails unexpectedly. The message is a
 * fixed, generic description; the underlying cause is logged, never returned.
 * @public
 */
export declare class InternalServerError extends __BaseException {
    readonly name: "InternalServerError";
    readonly $fault: "server";
    /**
     * @internal
     */
    constructor(opts: __ExceptionOptionType<InternalServerError, __BaseException>);
}
/**
 * Returned with HTTP 503 when the service, or a required dependency (including
 * one it needs to handle the request safely), is temporarily unavailable. For
 * example, a create that
 * carries a `clientToken` fails closed with this error when the retry-safety
 * store cannot be reached, rather than risk running the create twice. Retry
 * the request (with the same `clientToken`) after a backoff.
 * @public
 */
export declare class ServiceUnavailableError extends __BaseException {
    readonly name: "ServiceUnavailableError";
    readonly $fault: "server";
    $retryable: {};
    /**
     * @internal
     */
    constructor(opts: __ExceptionOptionType<ServiceUnavailableError, __BaseException>);
}
/**
 * Standard error structure
 * @public
 */
export declare class ValidationError extends __BaseException {
    readonly name: "ValidationError";
    readonly $fault: "client";
    /**
     * @internal
     */
    constructor(opts: __ExceptionOptionType<ValidationError, __BaseException>);
}
/**
 * Returned with HTTP 403 when the caller lacks permission to perform the requested operation.
 * @public
 */
export declare class AccessDeniedError extends __BaseException {
    readonly name: "AccessDeniedError";
    readonly $fault: "client";
    /**
     * @internal
     */
    constructor(opts: __ExceptionOptionType<AccessDeniedError, __BaseException>);
}
/**
 * Returned with HTTP 409 when a request conflicts with the current state of the resource, such as a duplicate.
 * @public
 */
export declare class ConflictError extends __BaseException {
    readonly name: "ConflictError";
    readonly $fault: "client";
    /**
     * @internal
     */
    constructor(opts: __ExceptionOptionType<ConflictError, __BaseException>);
}
/**
 * Returned with HTTP 404 when the requested resource does not exist.
 * @public
 */
export declare class NotFoundError extends __BaseException {
    readonly name: "NotFoundError";
    readonly $fault: "client";
    /**
     * @internal
     */
    constructor(opts: __ExceptionOptionType<NotFoundError, __BaseException>);
}
