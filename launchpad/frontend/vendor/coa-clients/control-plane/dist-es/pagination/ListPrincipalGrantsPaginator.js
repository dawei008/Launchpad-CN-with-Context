import { createPaginator } from "@smithy/core";
import { ListPrincipalGrantsCommand, } from "../commands/ListPrincipalGrantsCommand";
import { ControlPlaneServiceClient } from "../ControlPlaneServiceClient";
export const paginateListPrincipalGrants = createPaginator(ControlPlaneServiceClient, ListPrincipalGrantsCommand, "nextToken", "nextToken", "maxResults");
