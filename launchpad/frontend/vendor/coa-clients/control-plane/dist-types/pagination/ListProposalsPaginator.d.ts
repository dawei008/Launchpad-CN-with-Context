import type { Paginator } from "@smithy/types";
import { ListProposalsCommandInput, ListProposalsCommandOutput } from "../commands/ListProposalsCommand";
import type { ControlPlaneServicePaginationConfiguration } from "./Interfaces";
/**
 * @public
 */
export declare const paginateListProposals: (config: ControlPlaneServicePaginationConfiguration, input: ListProposalsCommandInput, ...rest: any[]) => Paginator<ListProposalsCommandOutput>;
