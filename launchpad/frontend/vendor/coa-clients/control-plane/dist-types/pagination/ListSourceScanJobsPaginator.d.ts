import type { Paginator } from "@smithy/types";
import { ListSourceScanJobsCommandInput, ListSourceScanJobsCommandOutput } from "../commands/ListSourceScanJobsCommand";
import type { ControlPlaneServicePaginationConfiguration } from "./Interfaces";
/**
 * @public
 */
export declare const paginateListSourceScanJobs: (config: ControlPlaneServicePaginationConfiguration, input: ListSourceScanJobsCommandInput, ...rest: any[]) => Paginator<ListSourceScanJobsCommandOutput>;
