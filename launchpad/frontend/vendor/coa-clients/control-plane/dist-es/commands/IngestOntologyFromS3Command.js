import { getEndpointPlugin } from "@smithy/middleware-endpoint";
import { Command as $Command } from "@smithy/smithy-client";
import { commonParams } from "../endpoint/EndpointParameters";
import { IngestOntologyFromS3$ } from "../schemas/schemas_0";
export { $Command };
export class IngestOntologyFromS3Command extends $Command
    .classBuilder()
    .ep(commonParams)
    .m(function (Command, cs, config, o) {
    return [getEndpointPlugin(config, Command.getEndpointParameterInstructions())];
})
    .s("ControlPlaneService", "IngestOntologyFromS3", {})
    .n("ControlPlaneServiceClient", "IngestOntologyFromS3Command")
    .sc(IngestOntologyFromS3$)
    .build() {
}
