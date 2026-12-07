import { Command as $Command } from "@smithy/smithy-client";
import type { MetadataBearer as __MetadataBearer } from "@smithy/types";
import type { ControlPlaneServiceClientResolvedConfig, ServiceInputTypes, ServiceOutputTypes } from "../ControlPlaneServiceClient";
import type { ListInducedDatasourcesInput, ListInducedDatasourcesOutput } from "../models/models_0";
/**
 * @public
 */
export type { __MetadataBearer };
export { $Command };
/**
 * @public
 *
 * The input for {@link ListInducedDatasourcesCommand}.
 */
export interface ListInducedDatasourcesCommandInput extends ListInducedDatasourcesInput {
}
/**
 * @public
 *
 * The output of {@link ListInducedDatasourcesCommand}.
 */
export interface ListInducedDatasourcesCommandOutput extends ListInducedDatasourcesOutput, __MetadataBearer {
}
declare const ListInducedDatasourcesCommand_base: {
    new (input: ListInducedDatasourcesCommandInput): import("@smithy/smithy-client").CommandImpl<ListInducedDatasourcesCommandInput, ListInducedDatasourcesCommandOutput, ControlPlaneServiceClientResolvedConfig, ServiceInputTypes, ServiceOutputTypes>;
    new (input: ListInducedDatasourcesCommandInput): import("@smithy/smithy-client").CommandImpl<ListInducedDatasourcesCommandInput, ListInducedDatasourcesCommandOutput, ControlPlaneServiceClientResolvedConfig, ServiceInputTypes, ServiceOutputTypes>;
    getEndpointParameterInstructions(): import("@smithy/middleware-endpoint").EndpointParameterInstructions;
};
/**
 * List data sources that have been successfully inducted, one page at a time,
 * ordered by data source ID.
 * @example
 * Use a bare-bones client and the command you need to make an API call.
 * ```javascript
 * import { ControlPlaneServiceClient, ListInducedDatasourcesCommand } from "@coa/control-plane-client"; // ES Modules import
 * // const { ControlPlaneServiceClient, ListInducedDatasourcesCommand } = require("@coa/control-plane-client"); // CommonJS import
 * // import type { ControlPlaneServiceClientConfig } from "@coa/control-plane-client";
 * const config = {}; // type is ControlPlaneServiceClientConfig
 * const client = new ControlPlaneServiceClient(config);
 * const input = { // ListInducedDatasourcesInput
 *   namespaceId: "STRING_VALUE", // required
 *   nextToken: "STRING_VALUE",
 *   maxResults: Number("int"),
 * };
 * const command = new ListInducedDatasourcesCommand(input);
 * const response = await client.send(command);
 * // { // ListInducedDatasourcesOutput
 * //   nextToken: "STRING_VALUE",
 * //   datasources: [ // InducedDatasourceList // required
 * //     { // InducedDatasource
 * //       datasourceId: "STRING_VALUE", // required
 * //       proposalId: "STRING_VALUE",
 * //       ontologyId: "STRING_VALUE",
 * //       label: "STRING_VALUE",
 * //       tablesProcessed: Number("int"),
 * //       columnsProcessed: Number("int"),
 * //       novelClassesCreated: Number("int"),
 * //     },
 * //   ],
 * // };
 *
 * ```
 *
 * @param ListInducedDatasourcesCommandInput - {@link ListInducedDatasourcesCommandInput}
 * @returns {@link ListInducedDatasourcesCommandOutput}
 * @see {@link ListInducedDatasourcesCommandInput} for command's `input` shape.
 * @see {@link ListInducedDatasourcesCommandOutput} for command's `response` shape.
 * @see {@link ControlPlaneServiceClientResolvedConfig | config} for ControlPlaneServiceClient's `config` shape.
 *
 * @throws {@link ValidationError} (client fault)
 *  Standard error structure
 *
 * @throws {@link InternalServerError} (server fault)
 *  Returned with HTTP 500 when the service fails unexpectedly. The message is a
 * fixed, generic description; the underlying cause is logged, never returned.
 *
 * @throws {@link ServiceUnavailableError} (server fault)
 *  Returned with HTTP 503 when the service, or a required dependency (including
 * one it needs to handle the request safely), is temporarily unavailable. For
 * example, a create that
 * carries a `clientToken` fails closed with this error when the retry-safety
 * store cannot be reached, rather than risk running the create twice. Retry
 * the request (with the same `clientToken`) after a backoff.
 *
 * @throws {@link ControlPlaneServiceServiceException}
 * <p>Base exception class for all service exceptions from ControlPlaneService service.</p>
 *
 *
 * @example List inducted data sources
 * ```javascript
 * //
 * const input = {
 *   namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
 * };
 * const command = new ListInducedDatasourcesCommand(input);
 * const response = await client.send(command);
 * /* response is
 * {
 *   datasources: [
 *     {
 *       columnsProcessed: 84,
 *       datasourceId: "orders_db",
 *       label: "Sales catalog induction",
 *       novelClassesCreated: 7,
 *       ontologyId: "ont-sales-2026",
 *       proposalId: "7c2e9a1b-4d6f-4b8a-9e3c-1f0a2b5d7c9e",
 *       tablesProcessed: 12
 *     }
 *   ]
 * }
 * *\/
 * ```
 *
 * @public
 */
export declare class ListInducedDatasourcesCommand extends ListInducedDatasourcesCommand_base {
    /** @internal type navigation helper, not in runtime. */
    protected static __types: {
        api: {
            input: ListInducedDatasourcesInput;
            output: ListInducedDatasourcesOutput;
        };
        sdk: {
            input: ListInducedDatasourcesCommandInput;
            output: ListInducedDatasourcesCommandOutput;
        };
    };
}
