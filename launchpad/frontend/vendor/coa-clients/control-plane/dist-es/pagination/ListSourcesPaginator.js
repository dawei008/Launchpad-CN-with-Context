import { createPaginator } from "@smithy/core";
import { ListSourcesCommand } from "../commands/ListSourcesCommand";
import { ControlPlaneServiceClient } from "../ControlPlaneServiceClient";
export const paginateListSources = createPaginator(ControlPlaneServiceClient, ListSourcesCommand, "nextToken", "nextToken", "maxResults");
