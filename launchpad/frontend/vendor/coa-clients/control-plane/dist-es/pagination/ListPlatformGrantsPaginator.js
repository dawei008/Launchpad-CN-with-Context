import { createPaginator } from "@smithy/core";
import { ListPlatformGrantsCommand, } from "../commands/ListPlatformGrantsCommand";
import { ControlPlaneServiceClient } from "../ControlPlaneServiceClient";
export const paginateListPlatformGrants = createPaginator(ControlPlaneServiceClient, ListPlatformGrantsCommand, "nextToken", "nextToken", "maxResults");
