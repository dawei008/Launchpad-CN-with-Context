import type { Paginator } from "@smithy/types";
import { ListNamespacesCommandInput, ListNamespacesCommandOutput } from "../commands/ListNamespacesCommand";
import type { ControlPlaneServicePaginationConfiguration } from "./Interfaces";
/**
 * @public
 */
export declare const paginateListNamespaces: (config: ControlPlaneServicePaginationConfiguration, input: ListNamespacesCommandInput, ...rest: any[]) => Paginator<ListNamespacesCommandOutput>;
