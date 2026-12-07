import type { Paginator } from "@smithy/types";
import { ListMetricsCommandInput, ListMetricsCommandOutput } from "../commands/ListMetricsCommand";
import type { ControlPlaneServicePaginationConfiguration } from "./Interfaces";
/**
 * @public
 */
export declare const paginateListMetrics: (config: ControlPlaneServicePaginationConfiguration, input: ListMetricsCommandInput, ...rest: any[]) => Paginator<ListMetricsCommandOutput>;
