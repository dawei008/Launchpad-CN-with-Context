import { createPaginator } from "@smithy/core";
import { ListSourceTablesCommand, } from "../commands/ListSourceTablesCommand";
import { ControlPlaneServiceClient } from "../ControlPlaneServiceClient";
export const paginateListSourceTables = createPaginator(ControlPlaneServiceClient, ListSourceTablesCommand, "nextToken", "nextToken", "maxResults");
