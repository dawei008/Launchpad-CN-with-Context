import type { Paginator } from "@smithy/types";
import { ListInducedDatasourcesCommandInput, ListInducedDatasourcesCommandOutput } from "../commands/ListInducedDatasourcesCommand";
import type { ControlPlaneServicePaginationConfiguration } from "./Interfaces";
/**
 * @public
 */
export declare const paginateListInducedDatasources: (config: ControlPlaneServicePaginationConfiguration, input: ListInducedDatasourcesCommandInput, ...rest: any[]) => Paginator<ListInducedDatasourcesCommandOutput>;
