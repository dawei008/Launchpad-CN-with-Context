import { Command as $Command } from "@smithy/smithy-client";
import type { MetadataBearer as __MetadataBearer } from "@smithy/types";
import type { ControlPlaneServiceClientResolvedConfig, ServiceInputTypes, ServiceOutputTypes } from "../ControlPlaneServiceClient";
import type { UpdateNamespaceStatusInput, UpdateNamespaceStatusOutput } from "../models/models_0";
/**
 * @public
 */
export type { __MetadataBearer };
export { $Command };
/**
 * @public
 *
 * The input for {@link UpdateNamespaceStatusCommand}.
 */
export interface UpdateNamespaceStatusCommandInput extends UpdateNamespaceStatusInput {
}
/**
 * @public
 *
 * The output of {@link UpdateNamespaceStatusCommand}.
 */
export interface UpdateNamespaceStatusCommandOutput extends UpdateNamespaceStatusOutput, __MetadataBearer {
}
declare const UpdateNamespaceStatusCommand_base: {
    new (input: UpdateNamespaceStatusCommandInput): import("@smithy/smithy-client").CommandImpl<UpdateNamespaceStatusCommandInput, UpdateNamespaceStatusCommandOutput, ControlPlaneServiceClientResolvedConfig, ServiceInputTypes, ServiceOutputTypes>;
    new (input: UpdateNamespaceStatusCommandInput): import("@smithy/smithy-client").CommandImpl<UpdateNamespaceStatusCommandInput, UpdateNamespaceStatusCommandOutput, ControlPlaneServiceClientResolvedConfig, ServiceInputTypes, ServiceOutputTypes>;
    getEndpointParameterInstructions(): import("@smithy/middleware-endpoint").EndpointParameterInstructions;
};
/**
 * Change a namespace's lifecycle status (e.g., archive or reactivate it).
 *
 * Takes no `clientToken`: the request names the target status, so it is a
 * state transition rather than a create. Repeating it after it succeeded
 * changes nothing and is rejected with ConflictError (409) because the
 * namespace is already in that status; GetNamespace confirms the outcome.
 * @example
 * Use a bare-bones client and the command you need to make an API call.
 * ```javascript
 * import { ControlPlaneServiceClient, UpdateNamespaceStatusCommand } from "@coa/control-plane-client"; // ES Modules import
 * // const { ControlPlaneServiceClient, UpdateNamespaceStatusCommand } = require("@coa/control-plane-client"); // CommonJS import
 * // import type { ControlPlaneServiceClientConfig } from "@coa/control-plane-client";
 * const config = {}; // type is ControlPlaneServiceClientConfig
 * const client = new ControlPlaneServiceClient(config);
 * const input = { // UpdateNamespaceStatusInput
 *   namespaceId: "STRING_VALUE", // required
 *   status: "ACTIVE" || "ARCHIVED" || "DELETING" || "DELETED" || "DELETE_FAILED", // required
 * };
 * const command = new UpdateNamespaceStatusCommand(input);
 * const response = await client.send(command);
 * // { // UpdateNamespaceStatusOutput
 * //   namespace: { // NamespaceDetail
 * //     namespaceId: "STRING_VALUE", // required
 * //     name: "STRING_VALUE", // required
 * //     displayName: "STRING_VALUE",
 * //     description: "STRING_VALUE",
 * //     owner: "STRING_VALUE", // required
 * //     status: "ACTIVE" || "ARCHIVED" || "DELETING" || "DELETED" || "DELETE_FAILED", // required
 * //     language: "STRING_VALUE", // required
 * //     dataZoneProjectId: "STRING_VALUE",
 * //     sourceCount: Number("int"),
 * //     createdAt: "STRING_VALUE", // required
 * //     updatedAt: "STRING_VALUE",
 * //     athenaWorkgroupName: "STRING_VALUE",
 * //     datasourceExternalId: "STRING_VALUE",
 * //     vkgHealth: "HEALTHY" || "DEGRADED" || "UNAVAILABLE" || "PROVISIONING" || "UNKNOWN",
 * //     vkgHealthReason: "STRING_VALUE",
 * //   },
 * // };
 *
 * ```
 *
 * @param UpdateNamespaceStatusCommandInput - {@link UpdateNamespaceStatusCommandInput}
 * @returns {@link UpdateNamespaceStatusCommandOutput}
 * @see {@link UpdateNamespaceStatusCommandInput} for command's `input` shape.
 * @see {@link UpdateNamespaceStatusCommandOutput} for command's `response` shape.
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
 * @example Archive a namespace
 * ```javascript
 * //
 * const input = {
 *   namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
 *   status: "ARCHIVED"
 * };
 * const command = new UpdateNamespaceStatusCommand(input);
 * const response = await client.send(command);
 * /* response is
 * {
 *   namespace: {
 *     createdAt: "2026-07-23T14:30:00Z",
 *     displayName: "Sales Analytics",
 *     language: "en",
 *     name: "sales-analytics",
 *     namespaceId: "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d",
 *     owner: "data-team@example.com",
 *     status: "ARCHIVED",
 *     updatedAt: "2026-07-23T17:10:00Z"
 *   }
 * }
 * *\/
 * ```
 *
 * @public
 */
export declare class UpdateNamespaceStatusCommand extends UpdateNamespaceStatusCommand_base {
    /** @internal type navigation helper, not in runtime. */
    protected static __types: {
        api: {
            input: UpdateNamespaceStatusInput;
            output: UpdateNamespaceStatusOutput;
        };
        sdk: {
            input: UpdateNamespaceStatusCommandInput;
            output: UpdateNamespaceStatusCommandOutput;
        };
    };
}
