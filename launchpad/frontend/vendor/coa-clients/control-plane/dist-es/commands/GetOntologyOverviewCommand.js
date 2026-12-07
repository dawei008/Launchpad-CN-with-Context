import { getEndpointPlugin } from "@smithy/middleware-endpoint";
import { Command as $Command } from "@smithy/smithy-client";
import { commonParams } from "../endpoint/EndpointParameters";
import { GetOntologyOverview$ } from "../schemas/schemas_0";
export { $Command };
export class GetOntologyOverviewCommand extends $Command
    .classBuilder()
    .ep(commonParams)
    .m(function (Command, cs, config, o) {
    return [getEndpointPlugin(config, Command.getEndpointParameterInstructions())];
})
    .s("ControlPlaneService", "GetOntologyOverview", {})
    .n("ControlPlaneServiceClient", "GetOntologyOverviewCommand")
    .sc(GetOntologyOverview$)
    .build() {
}
