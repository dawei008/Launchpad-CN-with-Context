import { createPaginator } from "@smithy/core";
import { ListNamespacesCommand, } from "../commands/ListNamespacesCommand";
import { ControlPlaneServiceClient } from "../ControlPlaneServiceClient";
export const paginateListNamespaces = createPaginator(ControlPlaneServiceClient, ListNamespacesCommand, "nextToken", "nextToken", "maxResults");
