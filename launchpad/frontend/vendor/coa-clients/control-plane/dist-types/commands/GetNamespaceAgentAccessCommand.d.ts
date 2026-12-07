import { Command as $Command } from "@smithy/smithy-client";
import type { MetadataBearer as __MetadataBearer } from "@smithy/types";
import type { ControlPlaneServiceClientResolvedConfig, ServiceInputTypes, ServiceOutputTypes } from "../ControlPlaneServiceClient";
import type { GetNamespaceAgentAccessInput, NamespaceAgentAccessOutput } from "../models/models_0";
/**
 * @public
 */
export type { __MetadataBearer };
export { $Command };
/**
 * @public
 *
 * The input for {@link GetNamespaceAgentAccessCommand}.
 */
export interface GetNamespaceAgentAccessCommandInput extends GetNamespaceAgentAccessInput {
}
/**
 * @public
 *
 * The output of {@link GetNamespaceAgentAccessCommand}.
 */
export interface GetNamespaceAgentAccessCommandOutput extends NamespaceAgentAccessOutput, __MetadataBearer {
}
declare const GetNamespaceAgentAccessCommand_base: {
    new (input: GetNamespaceAgentAccessCommandInput): import("@smithy/smithy-client").CommandImpl<GetNamespaceAgentAccessCommandInput, GetNamespaceAgentAccessCommandOutput, ControlPlaneServiceClientResolvedConfig, ServiceInputTypes, ServiceOutputTypes>;
    new (input: GetNamespaceAgentAccessCommandInput): import("@smithy/smithy-client").CommandImpl<GetNamespaceAgentAccessCommandInput, GetNamespaceAgentAccessCommandOutput, ControlPlaneServiceClientResolvedConfig, ServiceInputTypes, ServiceOutputTypes>;
    getEndpointParameterInstructions(): import("@smithy/middleware-endpoint").EndpointParameterInstructions;
};
/**
 * Read whether a namespace is open to agents, who opened it and when, and
 * whether the caller may change that.
 *
 * Answers ServiceUnavailableError (503) when the state cannot be read, and
 * when the deployment has no agent endpoint; it never reports "not open" for
 * a state it could not read.
 * @example
 * Use a bare-bones client and the command you need to make an API call.
 * ```javascript
 * import { ControlPlaneServiceClient, GetNamespaceAgentAccessCommand } from "@coa/control-plane-client"; // ES Modules import
 * // const { ControlPlaneServiceClient, GetNamespaceAgentAccessCommand } = require("@coa/control-plane-client"); // CommonJS import
 * // import type { ControlPlaneServiceClientConfig } from "@coa/control-plane-client";
 * const config = {}; // type is ControlPlaneServiceClientConfig
 * const client = new ControlPlaneServiceClient(config);
 * const input = { // GetNamespaceAgentAccessInput
 *   namespaceId: "STRING_VALUE", // required
 * };
 * const command = new GetNamespaceAgentAccessCommand(input);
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
 * @param GetNamespaceAgentAccessCommandInput - {@link GetNamespaceAgentAccessCommandInput}
 * @returns {@link GetNamespaceAgentAccessCommandOutput}
 * @see {@link GetNamespaceAgentAccessCommandInput} for command's `input` shape.
 * @see {@link GetNamespaceAgentAccessCommandOutput} for command's `response` shape.
 * @see {@link ControlPlaneServiceClientResolvedConfig | config} for ControlPlaneServiceClient's `config` shape.
 *
 * @throws {@link ValidationError} (client fault)
 *  Standard error structure
 *
 * @throws {@link NotFoundError} (client fault)
 *  Returned with HTTP 404 when the requested resource does not exist.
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
 * @example A namespace that is open to agents
 * ```javascript
 * //
 * const input = {
 *   namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
 * };
 * const command = new GetNamespaceAgentAccessCommand(input);
 * const response = await client.send(command);
 * /* response is
 * {
 *   agentAccess: {
 *     canChange: true,
 *     limit: 10,
 *     namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
 *     open: true,
 *     openCount: 1,
 *     openedAt: "2026-07-23T14:30:00Z",
 *     openedBy: "data-team@example.com",
 *     openedVia: "CONSOLE"
 *   }
 * }
 * *\/
 * ```
 *
 * @example A namespace that is not open, read by somebody who may not change that
 * ```javascript
 * //
 * const input = {
 *   namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
 * };
 * const command = new GetNamespaceAgentAccessCommand(input);
 * const response = await client.send(command);
 * /* response is
 * {
 *   agentAccess: {
 *     canChange: false,
 *     limit: 10,
 *     namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
 *     open: false,
 *     openCount: 0
 *   }
 * }
 * *\/
 * ```
 *
 * @public
 */
export declare class GetNamespaceAgentAccessCommand extends GetNamespaceAgentAccessCommand_base {
    /** @internal type navigation helper, not in runtime. */
    protected static __types: {
        api: {
            input: GetNamespaceAgentAccessInput;
            output: NamespaceAgentAccessOutput;
        };
        sdk: {
            input: GetNamespaceAgentAccessCommandInput;
            output: GetNamespaceAgentAccessCommandOutput;
        };
    };
}
