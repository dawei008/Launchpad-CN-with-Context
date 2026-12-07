import { getEndpointPlugin } from "@smithy/middleware-endpoint";
import { Command as $Command } from "@smithy/smithy-client";
import { commonParams } from "../endpoint/EndpointParameters";
import { CreateNamespace$ } from "../schemas/schemas_0";
export { $Command };
export class CreateNamespaceCommand extends $Command
    .classBuilder()
    .ep(commonParams)
    .m(function (Command, cs, config, o) {
    return [getEndpointPlugin(config, Command.getEndpointParameterInstructions())];
})
    .s("ControlPlaneService", "CreateNamespace", {})
    .n("ControlPlaneServiceClient", "CreateNamespaceCommand")
    .sc(CreateNamespace$)
    .build() {
}
