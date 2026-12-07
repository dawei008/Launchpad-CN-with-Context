import { getEndpointPlugin } from "@smithy/middleware-endpoint";
import { Command as $Command } from "@smithy/smithy-client";
import { commonParams } from "../endpoint/EndpointParameters";
import { UpdateNamespace$ } from "../schemas/schemas_0";
export { $Command };
export class UpdateNamespaceCommand extends $Command
    .classBuilder()
    .ep(commonParams)
    .m(function (Command, cs, config, o) {
    return [getEndpointPlugin(config, Command.getEndpointParameterInstructions())];
})
    .s("ControlPlaneService", "UpdateNamespace", {})
    .n("ControlPlaneServiceClient", "UpdateNamespaceCommand")
    .sc(UpdateNamespace$)
    .build() {
}
