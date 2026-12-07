import { ControlPlaneServiceServiceException as __BaseException } from "./ControlPlaneServiceServiceException";
export class InternalServerError extends __BaseException {
    name = "InternalServerError";
    $fault = "server";
    constructor(opts) {
        super({
            name: "InternalServerError",
            $fault: "server",
            ...opts,
        });
        Object.setPrototypeOf(this, InternalServerError.prototype);
    }
}
export class ServiceUnavailableError extends __BaseException {
    name = "ServiceUnavailableError";
    $fault = "server";
    $retryable = {};
    constructor(opts) {
        super({
            name: "ServiceUnavailableError",
            $fault: "server",
            ...opts,
        });
        Object.setPrototypeOf(this, ServiceUnavailableError.prototype);
    }
}
export class ValidationError extends __BaseException {
    name = "ValidationError";
    $fault = "client";
    constructor(opts) {
        super({
            name: "ValidationError",
            $fault: "client",
            ...opts,
        });
        Object.setPrototypeOf(this, ValidationError.prototype);
    }
}
export class AccessDeniedError extends __BaseException {
    name = "AccessDeniedError";
    $fault = "client";
    constructor(opts) {
        super({
            name: "AccessDeniedError",
            $fault: "client",
            ...opts,
        });
        Object.setPrototypeOf(this, AccessDeniedError.prototype);
    }
}
export class ConflictError extends __BaseException {
    name = "ConflictError";
    $fault = "client";
    constructor(opts) {
        super({
            name: "ConflictError",
            $fault: "client",
            ...opts,
        });
        Object.setPrototypeOf(this, ConflictError.prototype);
    }
}
export class NotFoundError extends __BaseException {
    name = "NotFoundError";
    $fault = "client";
    constructor(opts) {
        super({
            name: "NotFoundError",
            $fault: "client",
            ...opts,
        });
        Object.setPrototypeOf(this, NotFoundError.prototype);
    }
}
