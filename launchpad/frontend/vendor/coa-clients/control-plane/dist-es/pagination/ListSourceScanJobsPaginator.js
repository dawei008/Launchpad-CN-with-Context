import { createPaginator } from "@smithy/core";
import { ListSourceScanJobsCommand, } from "../commands/ListSourceScanJobsCommand";
import { ControlPlaneServiceClient } from "../ControlPlaneServiceClient";
export const paginateListSourceScanJobs = createPaginator(ControlPlaneServiceClient, ListSourceScanJobsCommand, "nextToken", "nextToken", "maxResults");
