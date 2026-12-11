// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/**
 * Data Layer Stack — Lambda handler for runtime query/retrieval APIs, a thin
 * adapter to the Context Manager on AgentCore Runtime.
 */
import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { Construct } from "constructs";
import { EntryRole, apiIntegrationHandler } from "../entry-wiring";
import { AGENTCORE_INBOUND_AUTH_ENVIRONMENT } from "../../constructs/cn/entry";
import { SCLStack } from "../../constructs/scl-stack";
import { resolveContext } from "../../context";
import { fromRoot, Paths } from "../../paths";
import { bundlePython } from "../../utils/python-bundling";
import { registerServeCallers } from "../../utils/serve-callers";
import {
  GRAPH_SOURCES_ENV,
  graphSourcesEnabled,
} from "../../utils/graph-sources";

export interface DataLayerStackProps extends cdk.StackProps {
  /**
   * The entry's task role: the only caller the integration Lambdas of this
   * stack accept through API Gateway.
   */
  readonly entryRole?: EntryRole;

  /** VPC for Lambda placement (AgentCore Runtime requires VPC connectivity). */
  readonly vpc: ec2.IVpc;

  /** Shared Lambda security group (from network stack). */
  readonly lambdaSecurityGroup: ec2.ISecurityGroup;

  /** Allowed CORS origin (e.g. "https://app.example.com"). Defaults to "*". */
  readonly allowedOrigin?: string;
}

export class DataLayerStack extends SCLStack {
  public readonly apiFn: lambda.Function;

  constructor(scope: Construct, id: string, props: DataLayerStackProps) {
    super(scope, id, props);

    const { ssmPrefix } = resolveContext(this.node);

    const runtimeArn = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/serve/runtime-arn`,
    );

    // Ontology-engine api-proxy Lambda ARN — data-layer's DescribeSchema
    // proxies straight to it (the CM never sees the request). Same source
    // MCP's discovery.describe_schema uses, so both surfaces converge on
    // one backend endpoint (``/namespaces/{namespaceId}/schema``).
    const ontologyProxyLambdaArn = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/ontology-engine/api-fn-arn`,
    );

    const dataLayerApiHandler = apiIntegrationHandler(
      props.entryRole,
      "coa_data_layer.handler.handler",
      "deny",
    );

    // ── Lambda code bundle ─────────────────────────────────────────
    // The handler imports from ``coa_common`` (constants + smithy_shapes).
    // Importing any ``coa_common`` submodule runs its package ``__init__``,
    // which eagerly imports pydantic (authnz_types), pydantic-settings (config)
    // and structlog, so those must be bundled or cold start fails with
    // ImportModuleError. boto3/botocore come from the Lambda runtime.
    const lambdaCode = bundlePython({
      srcDirs: [fromRoot("packages/data-layer/src"), Paths.commonLib],
      requirementsFile: fromRoot("packages/data-layer/requirements.lock.txt"),
    });

    // ── Data Layer API Lambda ──────────────────────────────────────
    this.apiFn = new lambda.Function(this, "DataLayerApiFn", {
      functionName: this.prefixed("data-layer-api"),
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: dataLayerApiHandler.handler,
      code: lambdaCode,
      timeout: cdk.Duration.seconds(30),
      memorySize: 256,
      vpc: props.vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [props.lambdaSecurityGroup],
      environment: {
        // API authentication through the entry.
        ...dataLayerApiHandler.environment,
        // This function signs its calls to the serve runtime (IAM inbound) and
        // forwards the user's token.
        ...AGENTCORE_INBOUND_AUTH_ENVIRONMENT,
        AGENTCORE_RUNTIME_ARN: runtimeArn,
        ONTOLOGY_PROXY_LAMBDA_ARN: ontologyProxyLambdaArn,
        ALLOWED_ORIGIN: props.allowedOrigin ?? "*",
        // The REST contract accepts strategy=nl_to_sparql only with `-c graph_sources=on`.
        ...(graphSourcesEnabled(this.node) && { [GRAPH_SOURCES_ENV]: "true" }),
      },
    });

    // ── IAM: invoke AgentCore Runtime ─────────────────────────────
    // The actual invocation targets runtime/{id}/runtime-endpoint/{qualifier},
    // so we need a wildcard suffix on the runtime ARN.
    this.apiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["bedrock-agentcore:InvokeAgentRuntime"],
        resources: [`${runtimeArn}`, `${runtimeArn}/*`],
      }),
    );
    // ... and the function's role is recorded as a caller, for the serve
    // runtime's resource policy.
    registerServeCallers(this, "ServeCallersDataLayer", "data-layer", [
      this.apiFn.role!.roleArn,
    ]);

    // ── IAM: invoke the discovery Lambda direct-through (bypass CM) ──
    // Schema queries hit the ontology-api-proxy. It is a pure read with no
    // tier orchestration, so it skips the Context Manager entirely.
    this.apiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["lambda:InvokeFunction"],
        resources: [ontologyProxyLambdaArn],
      }),
    );

    // ── Publish Lambda ARN to SSM ──────────────────────────────────
    new ssm.StringParameter(this, "SsmDataLayerApiFnArn", {
      parameterName: `${ssmPrefix}/data-layer/api-fn-arn`,
      stringValue: this.apiFn.functionArn,
    });

    // ── Stack output ──────────────────────────────────────────────
    new cdk.CfnOutput(this, "DataLayerApiFnArn", {
      value: this.apiFn.functionArn,
      description: "Data Layer API Lambda function ARN",
    });
  }
}
