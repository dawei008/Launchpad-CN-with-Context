import type { Paginator } from "@smithy/types";
import { ListPrincipalGrantsCommandInput, ListPrincipalGrantsCommandOutput } from "../commands/ListPrincipalGrantsCommand";
import type { ControlPlaneServicePaginationConfiguration } from "./Interfaces";
/**
 * @public
 */
export declare const paginateListPrincipalGrants: (config: ControlPlaneServicePaginationConfiguration, input: ListPrincipalGrantsCommandInput, ...rest: any[]) => Paginator<ListPrincipalGrantsCommandOutput>;
