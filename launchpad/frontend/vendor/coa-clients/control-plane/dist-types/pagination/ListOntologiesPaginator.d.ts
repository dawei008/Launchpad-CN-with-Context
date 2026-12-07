import type { Paginator } from "@smithy/types";
import { ListOntologiesCommandInput, ListOntologiesCommandOutput } from "../commands/ListOntologiesCommand";
import type { ControlPlaneServicePaginationConfiguration } from "./Interfaces";
/**
 * @public
 */
export declare const paginateListOntologies: (config: ControlPlaneServicePaginationConfiguration, input: ListOntologiesCommandInput, ...rest: any[]) => Paginator<ListOntologiesCommandOutput>;
