import { createPaginator } from "@smithy/core";
import { ListProposalsCommand, } from "../commands/ListProposalsCommand";
import { ControlPlaneServiceClient } from "../ControlPlaneServiceClient";
export const paginateListProposals = createPaginator(ControlPlaneServiceClient, ListProposalsCommand, "nextToken", "nextToken", "maxResults");
