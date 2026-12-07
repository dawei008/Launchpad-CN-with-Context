import type { PaginationConfiguration } from "@smithy/types";
import { ControlPlaneServiceClient } from "../ControlPlaneServiceClient";
/**
 * @public
 */
export interface ControlPlaneServicePaginationConfiguration extends PaginationConfiguration {
    client: ControlPlaneServiceClient;
}
