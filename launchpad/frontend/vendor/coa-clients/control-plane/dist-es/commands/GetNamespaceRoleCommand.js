import { getEndpointPlugin } from "@smithy/middleware-endpoint";
import { Command as $Command } from "@smithy/smithy-client";
import { commonParams } from "../endpoint/EndpointParameters";
import { GetNamespaceRole$ } from "../schemas/schemas_0";
export { $Command };
export class GetNamespaceRoleCommand extends $Command
    .classBuilder()
    .ep(commonParams)
    .m(function (Command, cs, config, o) {
    return [getEndpointPlugin(config, Command.getEndpointParameterInstructions())];
})
    .s("ControlPlaneService", "GetNamespaceRole", {})
    .n("ControlPlaneServiceClient", "GetNamespaceRoleCommand")
    .sc(GetNamespaceRole$)
    .build() {
}
