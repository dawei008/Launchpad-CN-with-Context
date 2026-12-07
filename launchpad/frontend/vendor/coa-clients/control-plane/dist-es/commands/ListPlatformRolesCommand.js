import { getEndpointPlugin } from "@smithy/middleware-endpoint";
import { Command as $Command } from "@smithy/smithy-client";
import { commonParams } from "../endpoint/EndpointParameters";
import { ListPlatformRoles$ } from "../schemas/schemas_0";
export { $Command };
export class ListPlatformRolesCommand extends $Command
    .classBuilder()
    .ep(commonParams)
    .m(function (Command, cs, config, o) {
    return [getEndpointPlugin(config, Command.getEndpointParameterInstructions())];
})
    .s("ControlPlaneService", "ListPlatformRoles", {})
    .n("ControlPlaneServiceClient", "ListPlatformRolesCommand")
    .sc(ListPlatformRoles$)
    .build() {
}
