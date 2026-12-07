import type { Paginator } from "@smithy/types";
import { ListSourceTablesCommandInput, ListSourceTablesCommandOutput } from "../commands/ListSourceTablesCommand";
import type { ControlPlaneServicePaginationConfiguration } from "./Interfaces";
/**
 * @public
 */
export declare const paginateListSourceTables: (config: ControlPlaneServicePaginationConfiguration, input: ListSourceTablesCommandInput, ...rest: any[]) => Paginator<ListSourceTablesCommandOutput>;
