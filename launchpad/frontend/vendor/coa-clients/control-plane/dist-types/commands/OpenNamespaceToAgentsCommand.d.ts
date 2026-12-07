import { Command as $Command } from "@smithy/smithy-client";
import type { MetadataBearer as __MetadataBearer } from "@smithy/types";
import type { ControlPlaneServiceClientResolvedConfig, ServiceInputTypes, ServiceOutputTypes } from "../ControlPlaneServiceClient";
import type { NamespaceAgentAccessOutput, OpenNamespaceToAgentsInput } from "../models/models_0";
/**
 * @public
 */
export type { __MetadataBearer };
export { $Command };
/**
 * @public
 *
 * The input for {@link OpenNamespaceToAgentsCommand}.
 */
export interface OpenNamespaceToAgentsCommandInput extends OpenNamespaceToAgentsInput {
}
/**
 * @public
 *
 * The output of {@link OpenNamespaceToAgentsCommand}.
 */
export interface OpenNamespaceToAgentsCommandOutput extends NamespaceAgentAccessOutput, __MetadataBearer {
}
declare const OpenNamespaceToAgentsCommand_base: {
    new (input: OpenNamespaceToAgentsCommandInput): import("@smithy/smithy-client").CommandImpl<OpenNamespaceToAgentsCommandInput, OpenNamespaceToAgentsCommandOutput, ControlPlaneServiceClientResolvedConfig, ServiceInputTypes, ServiceOutputTypes>;
    new (input: OpenNamespaceToAgentsCommandInput): import("@smithy/smithy-client").CommandImpl<OpenNamespaceToAgentsCommandInput, OpenNamespaceToAgentsCommandOutput, ControlPlaneServiceClientResolvedConfig, ServiceInputTypes, ServiceOutputTypes>;
    getEndpointParameterInstructions(): import("@smithy/middleware-endpoint").EndpointParameterInstructions;
};
/**
 * Open a namespace to agents.
 *
 * Takes no body and no `clientToken`: the namespace is the one in the path,
 * and repeating the request after it succeeded changes nothing and returns
 * the same state (who opened it first, and when, are kept). Only a signed-in
 * person who owns or maintains the namespace, or a platform administrator,
 * may do this; an agent's token is refused. The namespace must be ACTIVE.
 * ConflictError (409) when the limit of open namespaces is reached: close
 * another one first.
 * @example
 * Use a bare-bones client and the command you need to make an API call.
 * ```javascript
 * import { ControlPlaneServiceClient, OpenNamespaceToAgentsCommand } from "@coa/control-plane-client"; // ES Modules import
 * // const { ControlPlaneServiceClient, OpenNamespaceToAgentsCommand } = require("@coa/control-plane-client"); // CommonJS import
 * // import type { ControlPlaneServiceClientConfig } from "@coa/control-plane-client";
 * const config = {}; // type is ControlPlaneServiceClientConfig
 * const client = new ControlPlaneServiceClient(config);
 * const input = { // OpenNamespaceToAgentsInput
 *   namespaceId: "STRING_VALUE", // required
 * };
 * const command = new OpenNamespaceToAgentsCommand(input);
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
 * @param OpenNamespaceToAgentsCommandInput - {@link OpenNamespaceToAgentsCommandInput}
 * @returns {@link OpenNamespaceToAgentsCommandOutput}
 * @see {@link OpenNamespaceToAgentsCommandInput} for command's `input` shape.
 * @see {@link OpenNamespaceToAgentsCommandOutput} for command's `response` shape.
 * @see {@link ControlPlaneServiceClientResolvedConfig | config} for ControlPlaneServiceClient's `config` shape.
 *
 * @throws {@link ValidationError} (client fault)
 *  Standard error structure
 *
 * @throws {@link NotFoundError} (client fault)
 *  Returned with HTTP 404 when the requested resource does not exist.
 *
 * @throws {@link ConflictError} (client fault)
 *  Returned with HTTP 409 when a request conflicts with the current state of the resource, such as a duplicate.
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
 * @example Open a namespace to agents
 * ```javascript
 * //
 * const input = {
 *   namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
 * };
 * const command = new OpenNamespaceToAgentsCommand(input);
 * const response = await client.send(command);
 * /* response is
 * {
 *   agentAccess: {
 *     canChange: true,
 *     limit: 10,
 *     namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
 *     open: true,
 *     openCount: 2,
 *     openedAt: "2026-07-23T14:30:00Z",
 *     openedBy: "data-team@example.com",
 *     openedVia: "CONSOLE"
 *   }
 * }
 * *\/
 * ```
 *
 * @public
 */
export declare class OpenNamespaceToAgentsCommand extends OpenNamespaceToAgentsCommand_base {
    /** @internal type navigation helper, not in runtime. */
    protected static __types: {
        api: {
            input: OpenNamespaceToAgentsInput;
            output: NamespaceAgentAccessOutput;
        };
        sdk: {
            input: OpenNamespaceToAgentsCommandInput;
            output: OpenNamespaceToAgentsCommandOutput;
        };
    };
}
