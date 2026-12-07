import type { Paginator } from "@smithy/types";
import { ListPlatformGrantsCommandInput, ListPlatformGrantsCommandOutput } from "../commands/ListPlatformGrantsCommand";
import type { ControlPlaneServicePaginationConfiguration } from "./Interfaces";
/**
 * @public
 */
export declare const paginateListPlatformGrants: (config: ControlPlaneServicePaginationConfiguration, input: ListPlatformGrantsCommandInput, ...rest: any[]) => Paginator<ListPlatformGrantsCommandOutput>;
