import { Command as $Command } from "@smithy/smithy-client";
import type { MetadataBearer as __MetadataBearer } from "@smithy/types";
import type { ControlPlaneServiceClientResolvedConfig, ServiceInputTypes, ServiceOutputTypes } from "../ControlPlaneServiceClient";
import type { CloseNamespaceToAgentsInput, NamespaceAgentAccessOutput } from "../models/models_0";
/**
 * @public
 */
export type { __MetadataBearer };
export { $Command };
/**
 * @public
 *
 * The input for {@link CloseNamespaceToAgentsCommand}.
 */
export interface CloseNamespaceToAgentsCommandInput extends CloseNamespaceToAgentsInput {
}
/**
 * @public
 *
 * The output of {@link CloseNamespaceToAgentsCommand}.
 */
export interface CloseNamespaceToAgentsCommandOutput extends NamespaceAgentAccessOutput, __MetadataBearer {
}
declare const CloseNamespaceToAgentsCommand_base: {
    new (input: CloseNamespaceToAgentsCommandInput): import("@smithy/smithy-client").CommandImpl<CloseNamespaceToAgentsCommandInput, CloseNamespaceToAgentsCommandOutput, ControlPlaneServiceClientResolvedConfig, ServiceInputTypes, ServiceOutputTypes>;
    new (input: CloseNamespaceToAgentsCommandInput): import("@smithy/smithy-client").CommandImpl<CloseNamespaceToAgentsCommandInput, CloseNamespaceToAgentsCommandOutput, ControlPlaneServiceClientResolvedConfig, ServiceInputTypes, ServiceOutputTypes>;
    getEndpointParameterInstructions(): import("@smithy/middleware-endpoint").EndpointParameterInstructions;
};
/**
 * Close a namespace to agents.
 *
 * Takes effect at the next query made through an agent; a query under way
 * runs to its end. Repeating the request changes nothing. Allowed whatever
 * the status of the namespace, and for a namespace that no longer exists.
 * @example
 * Use a bare-bones client and the command you need to make an API call.
 * ```javascript
 * import { ControlPlaneServiceClient, CloseNamespaceToAgentsCommand } from "@coa/control-plane-client"; // ES Modules import
 * // const { ControlPlaneServiceClient, CloseNamespaceToAgentsCommand } = require("@coa/control-plane-client"); // CommonJS import
 * // import type { ControlPlaneServiceClientConfig } from "@coa/control-plane-client";
 * const config = {}; // type is ControlPlaneServiceClientConfig
 * const client = new ControlPlaneServiceClient(config);
 * const input = { // CloseNamespaceToAgentsInput
 *   namespaceId: "STRING_VALUE", // required
 * };
 * const command = new CloseNamespaceToAgentsCommand(input);
 * const response = await client.send(command);
 * // { // NamespaceAgentAccessOutput
 * //   agentAccess: { // NamespaceAgentAccess
 * //     namespaceId: "STRING_VALUE", // required
 * //     open: true || false, // required
 * //     openedBy: "STRING_VALUE",
 * //     openedAt: "STRING_VALUE",
 * //     openedVia: "CONSOLE" || "OPERATOR",
 * //     openCount: Number("int"), // required
 * //     limit: Number("int"), // required
 * //     canChange: true || false, // required
 * //   },
 * // };
 *
 * ```
 *
 * @param CloseNamespaceToAgentsCommandInput - {@link CloseNamespaceToAgentsCommandInput}
 * @returns {@link CloseNamespaceToAgentsCommandOutput}
 * @see {@link CloseNamespaceToAgentsCommandInput} for command's `input` shape.
 * @see {@link CloseNamespaceToAgentsCommandOutput} for command's `response` shape.
 * @see {@link ControlPlaneServiceClientResolvedConfig | config} for ControlPlaneServiceClient's `config` shape.
 *
 * @throws {@link ValidationError} (client fault)
 *  Standard error structure
 *
 * @throws {@link AccessDeniedError} (client fault)
 *  Returned with HTTP 403 when the caller lacks permission to perform the requested operation.
 *
 * @throws {@link ServiceUnavailableError} (server fault)
 *  Returned with HTTP 503 when the service, or a required dependency (including
 * one it needs to handle the request safely), is temporarily unavailable. For
 * example, a create that
 * carries a `clientToken` fails closed with this error when the retry-safety
 * store cannot be reached, rather than risk running the create twice. Retry
 * the request (with the same `clientToken`) after a backoff.
 *
 * @throws {@link InternalServerError} (server fault)
 *  Returned with HTTP 500 when the service fails unexpectedly. The message is a
 * fixed, generic description; the underlying cause is logged, never returned.
 *
 * @throws {@link ControlPlaneServiceServiceException}
 * <p>Base exception class for all service exceptions from ControlPlaneService service.</p>
 *
 *
 * @example Close a namespace to agents
 * ```javascript
 * //
 * const input = {
 *   namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
 * };
 * const command = new CloseNamespaceToAgentsCommand(input);
 * const response = await client.send(command);
 * /* response is
 * {
 *   agentAccess: {
 *     canChange: true,
 *     limit: 10,
 *     namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
 *     open: false,
 *     openCount: 1
 *   }
 * }
 * *\/
 * ```
 *
 * @public
 */
export declare class CloseNamespaceToAgentsCommand extends CloseNamespaceToAgentsCommand_base {
    /** @internal type navigation helper, not in runtime. */
    protected static __types: {
        api: {
            input: CloseNamespaceToAgentsInput;
            output: NamespaceAgentAccessOutput;
        };
        sdk: {
            input: CloseNamespaceToAgentsCommandInput;
            output: CloseNamespaceToAgentsCommandOutput;
        };
    };
}
