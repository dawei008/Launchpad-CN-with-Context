import { ServiceException as __ServiceException, } from "@smithy/smithy-client";
export { __ServiceException };
export class ControlPlaneServiceServiceException extends __ServiceException {
    constructor(options) {
        super(options);
        Object.setPrototypeOf(this, ControlPlaneServiceServiceException.prototype);
    }
}
