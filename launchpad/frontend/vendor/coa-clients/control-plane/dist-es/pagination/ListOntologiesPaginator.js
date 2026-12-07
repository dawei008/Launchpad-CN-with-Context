import { createPaginator } from "@smithy/core";
import { ListOntologiesCommand, } from "../commands/ListOntologiesCommand";
import { ControlPlaneServiceClient } from "../ControlPlaneServiceClient";
export const paginateListOntologies = createPaginator(ControlPlaneServiceClient, ListOntologiesCommand, "nextToken", "nextToken", "maxResults");
