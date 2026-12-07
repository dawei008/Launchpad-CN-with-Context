import { createPaginator } from "@smithy/core";
import { ListInducedDatasourcesCommand, } from "../commands/ListInducedDatasourcesCommand";
import { ControlPlaneServiceClient } from "../ControlPlaneServiceClient";
export const paginateListInducedDatasources = createPaginator(ControlPlaneServiceClient, ListInducedDatasourcesCommand, "nextToken", "nextToken", "maxResults");
