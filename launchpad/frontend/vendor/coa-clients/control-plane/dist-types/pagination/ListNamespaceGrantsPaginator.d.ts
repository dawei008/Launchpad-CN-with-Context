import type { Paginator } from "@smithy/types";
import { ListNamespaceGrantsCommandInput, ListNamespaceGrantsCommandOutput } from "../commands/ListNamespaceGrantsCommand";
import type { ControlPlaneServicePaginationConfiguration } from "./Interfaces";
/**
 * @public
 */
export declare const paginateListNamespaceGrants: (config: ControlPlaneServicePaginationConfiguration, input: ListNamespaceGrantsCommandInput, ...rest: any[]) => Paginator<ListNamespaceGrantsCommandOutput>;
