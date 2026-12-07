import { createPaginator } from "@smithy/core";
import { ListMetricsCommand } from "../commands/ListMetricsCommand";
import { ControlPlaneServiceClient } from "../ControlPlaneServiceClient";
export const paginateListMetrics = createPaginator(ControlPlaneServiceClient, ListMetricsCommand, "nextToken", "nextToken", "maxResults");
