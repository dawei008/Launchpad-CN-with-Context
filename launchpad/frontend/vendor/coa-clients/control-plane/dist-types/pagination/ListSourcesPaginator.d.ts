import type { Paginator } from "@smithy/types";
import { ListSourcesCommandInput, ListSourcesCommandOutput } from "../commands/ListSourcesCommand";
import type { ControlPlaneServicePaginationConfiguration } from "./Interfaces";
/**
 * @public
 */
export declare const paginateListSources: (config: ControlPlaneServicePaginationConfiguration, input: ListSourcesCommandInput, ...rest: any[]) => Paginator<ListSourcesCommandOutput>;
