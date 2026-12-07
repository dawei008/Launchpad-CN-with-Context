import { getEndpointPlugin } from "@smithy/middleware-endpoint";
import { Command as $Command } from "@smithy/smithy-client";
import { commonParams } from "../endpoint/EndpointParameters";
import { GetInferConstraintsJob$ } from "../schemas/schemas_0";
export { $Command };
export class GetInferConstraintsJobCommand extends $Command
    .classBuilder()
    .ep(commonParams)
    .m(function (Command, cs, config, o) {
    return [getEndpointPlugin(config, Command.getEndpointParameterInstructions())];
})
    .s("ControlPlaneService", "GetInferConstraintsJob", {})
    .n("ControlPlaneServiceClient", "GetInferConstraintsJobCommand")
    .sc(GetInferConstraintsJob$)
    .build() {
}
