import { getEndpointPlugin } from "@smithy/middleware-endpoint";
import { Command as $Command } from "@smithy/smithy-client";
import { commonParams } from "../endpoint/EndpointParameters";
import { AcceptProposal$ } from "../schemas/schemas_0";
export { $Command };
export class AcceptProposalCommand extends $Command
    .classBuilder()
    .ep(commonParams)
    .m(function (Command, cs, config, o) {
    return [getEndpointPlugin(config, Command.getEndpointParameterInstructions())];
})
    .s("ControlPlaneService", "AcceptProposal", {})
    .n("ControlPlaneServiceClient", "AcceptProposalCommand")
    .sc(AcceptProposal$)
    .build() {
}
