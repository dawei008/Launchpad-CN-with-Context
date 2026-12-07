import { getEndpointPlugin } from "@smithy/middleware-endpoint";
import { Command as $Command } from "@smithy/smithy-client";
import { commonParams } from "../endpoint/EndpointParameters";
import { ReviewSourceColumn$ } from "../schemas/schemas_0";
export { $Command };
export class ReviewSourceColumnCommand extends $Command
    .classBuilder()
    .ep(commonParams)
    .m(function (Command, cs, config, o) {
    return [getEndpointPlugin(config, Command.getEndpointParameterInstructions())];
})
    .s("ControlPlaneService", "ReviewSourceColumn", {})
    .n("ControlPlaneServiceClient", "ReviewSourceColumnCommand")
    .sc(ReviewSourceColumn$)
    .build() {
}
