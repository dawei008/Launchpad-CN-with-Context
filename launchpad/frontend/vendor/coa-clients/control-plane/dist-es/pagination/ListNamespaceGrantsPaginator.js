import { createPaginator } from "@smithy/core";
import { ListNamespaceGrantsCommand, } from "../commands/ListNamespaceGrantsCommand";
import { ControlPlaneServiceClient } from "../ControlPlaneServiceClient";
export const paginateListNamespaceGrants = createPaginator(ControlPlaneServiceClient, ListNamespaceGrantsCommand, "nextToken", "nextToken", "maxResults");
