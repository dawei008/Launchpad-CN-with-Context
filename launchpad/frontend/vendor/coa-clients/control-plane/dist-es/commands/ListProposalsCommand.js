import { getEndpointPlugin } from "@smithy/middleware-endpoint";
import { Command as $Command } from "@smithy/smithy-client";
import { commonParams } from "../endpoint/EndpointParameters";
import { ListProposals$ } from "../schemas/schemas_0";
export { $Command };
export class ListProposalsCommand extends $Command
    .classBuilder()
    .ep(commonParams)
    .m(function (Command, cs, config, o) {
    return [getEndpointPlugin(config, Command.getEndpointParameterInstructions())];
})
    .s("ControlPlaneService", "ListProposals", {})
    .n("ControlPlaneServiceClient", "ListProposalsCommand")
    .sc(ListProposals$)
    .build() {
}
