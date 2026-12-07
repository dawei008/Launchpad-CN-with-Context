import { getEndpointPlugin } from "@smithy/middleware-endpoint";
import { Command as $Command } from "@smithy/smithy-client";
import { commonParams } from "../endpoint/EndpointParameters";
import { ListPlatformGrants$ } from "../schemas/schemas_0";
export { $Command };
export class ListPlatformGrantsCommand extends $Command
    .classBuilder()
    .ep(commonParams)
    .m(function (Command, cs, config, o) {
    return [getEndpointPlugin(config, Command.getEndpointParameterInstructions())];
})
    .s("ControlPlaneService", "ListPlatformGrants", {})
    .n("ControlPlaneServiceClient", "ListPlatformGrantsCommand")
    .sc(ListPlatformGrants$)
    .build() {
}
