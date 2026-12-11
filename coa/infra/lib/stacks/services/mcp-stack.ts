// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";
import * as bedrockagentcore from "aws-cdk-lib/aws-bedrockagentcore";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as kms from "aws-cdk-lib/aws-kms";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { DockerImageAsset, Platform } from "aws-cdk-lib/aws-ecr-assets";
import { Construct } from "constructs";
import {
  prefixedLambdaArn,
  resolveContext,
  resolvePreferIpv4BuildArgs,
} from "../../context";
import { agentCoreSupportedSubnets } from "../../utils/agentcore-az";
import { retainAgentCoreSecurityGroup } from "../../utils/agentcore-teardown";
import { brandEnv } from "../../utils/brand-env";
import { parseEcrImageUri } from "../../utils/ecr-utils";
import { Paths, fromRoot } from "../../paths";
import { bundlePython } from "../../utils/python-bundling";
import { METRIC_API_FUNCTION_NAME } from "./metric-service-stack";
import { ONTOLOGY_API_PROXY_FUNCTION_NAME } from "./ontology-stack";
import { DynamoDBTable, SCLStack } from "../../constructs";
import {
  AGENTCORE_INBOUND_AUTH_ENV,
  agentCoreRuntimeInboundAuth,
  entryParameterNames,
  registerEntryBackends,
} from "../../constructs/cn/entry";
import {
  EntryRole,
  apiIntegrationHandler,
  grantToEntryRole,
} from "../entry-wiring";
import {
  DELEGATED_AUDIENCE,
  LAUNCHPAD_CLIENT_ID,
  idpUserinfoUrl,
  mcpServerOidcEnvironment,
  mcpServiceUserOidcEnvironment,
} from "../../constructs/cn/idp";
import {
  McpServiceIdentity,
  McpServiceUserTokenKey,
  MCP_SERVICE_IDENTITIES_KEY,
  MCP_SERVICE_RATE_TABLE,
  MCP_SERVICE_USER_TOKEN_KEYS_ENV,
  MCP_SERVICE_USER_TOKEN_USE,
  mcpServiceParameterPrefix,
  resolveMcpServiceIdentities,
} from "../../utils/mcp-service-identity";
import { partitionOf } from "../../utils/partition";
import { AGENTCORE_PLATFORM_VERSION_PROPS } from "../../utils/deployment-switches";
import { imageAssetSource } from "../../utils/image-build-sources";
import { registerServeCallers } from "../../utils/serve-callers";

export interface McpStackProps extends cdk.StackProps {
  /** VPC for AgentCore Runtime network interfaces. */
  readonly vpc: ec2.IVpc;
  /** Roles DDB table for Cedar auth in MCP grant resolver. */
  readonly rolesTable: dynamodb.ITable;
  /** Resource-role-mappings DDB table for role resolution. */
  readonly resourceRoleMappingsTable: dynamodb.ITable;
  /** AgentCore-supported AZ names for subnet filtering. */
  readonly agentCoreAzNames?: string[];
  /**
   * JWKS URL for the server's own token check (`oidcSettings.jwksUri`).
   * Required (synth fails without it): the server verifies the forwarded user
   * token itself.
   */
  readonly jwksUri?: string;
  /** Private DNS namespace of a plain-HTTP `jwksUri` inside the VPC. */
  readonly internalJwksDomain?: string;
  /**
   * Additional security group for the runtime: the identity stack's
   * `JwksClient` group, whose only rule is egress to the identity provider's
   * JWKS-only listener. Unset with an identity provider outside the VPC.
   */
  readonly jwksClientSecurityGroup?: ec2.ISecurityGroup;
  /**
   * The entry's task role: granted `InvokeAgentRuntime` on exactly this
   * runtime.
   */
  readonly entryRole?: EntryRole;
  /**
   * Where a service runtime reaches the identity provider (`mcp_service_identities`):
   * the entry's public address and port. The provider's `userinfo` endpoint is
   * reached through the entry, so the runtime gets one egress rule to exactly
   * this address. Required when a service identity is configured.
   */
  readonly serviceTokenEndpoint?: {
    readonly ipAddress: string;
    readonly port: number;
  };
  /**
   * Shared platform Lambda security group, for the agent-access function
   * (`mcp_service_identities` with exactly one identity). Without it that
   * function is not deployed and the API route answers 501.
   */
  readonly lambdaSecurityGroup?: ec2.ISecurityGroup;
  /** `Access-Control-Allow-Origin` of the agent-access function's answers. */
  readonly allowedOrigin?: string;
}

/** SSM parameter (below the deployment's prefix) that holds the agent-access function's ARN. */
export const AGENT_ACCESS_FN_ARN_PARAMETER = "mcp/agent-access-fn-arn";
/** API path the agent-access function serves. */
export const AGENT_ACCESS_API_PATH = "/namespaces/{namespaceId}/agent-access";
/**
 * The attributes of a control item the agent-access function may write: the
 * key, the open set, who set it and when, and the record of each opening.
 * Not `enabled`, not `verifiedRuntimeArn`, not a limit, not a counter.
 */
export const AGENT_ACCESS_WRITABLE_ATTRIBUTES: readonly string[] = [
  "pk",
  "sk",
  "namespaces",
  "namespacesSetAt",
  "namespacesSetBy",
  "namespaceOpenings",
];

/**
 * Whether this deployment has the agent-access function: exactly one service
 * identity (the function writes one identity's control item, and the route has
 * no place to name another). `bin/app.ts` binds the API route with the same
 * test, so the route and the function exist together or not at all.
 */
export function hasAgentAccessFunction(
  identities: readonly McpServiceIdentity[],
): boolean {
  return identities.length === 1;
}

/** Longest runtime name AgentCore accepts. */
const RUNTIME_NAME_MAX_LENGTH = 48;
/** Refusals in five minutes that raise the refusal alarm. */
/**
 * The administration of a user-token key, action by action (the list of the
 * console host's signing key, plus the rotation of a symmetric key). No use of
 * the key is among them.
 */
const USER_TOKEN_KEY_ADMINISTRATION = [
  "kms:DescribeKey",
  "kms:GetKeyPolicy",
  "kms:PutKeyPolicy",
  "kms:ListKeyPolicies",
  "kms:GetKeyRotationStatus",
  "kms:EnableKeyRotation",
  "kms:DisableKeyRotation",
  "kms:RotateKeyOnDemand",
  "kms:ListKeyRotations",
  "kms:ListResourceTags",
  "kms:ListGrants",
  "kms:RevokeGrant",
  "kms:EnableKey",
  "kms:DisableKey",
  "kms:UpdateKeyDescription",
  "kms:TagResource",
  "kms:UntagResource",
  "kms:CreateAlias",
  "kms:UpdateAlias",
  "kms:DeleteAlias",
  "kms:ScheduleKeyDeletion",
  "kms:CancelKeyDeletion",
];

const SERVICE_REFUSALS_ALARM_THRESHOLD = 20;

/**
 * MCP Server: thin protocol adapter on AgentCore Runtime.
 *
 * - Discovery tools (list_metrics, describe_schema) invoke backend Lambdas directly
 * - Execution tools (query, translate, rag, graph) forward to Context Manager
 *   via AgentCore invocations API (HTTP POST with JWT forwarding)
 */
export class McpStack extends SCLStack {
  public readonly agentRuntimeArn: string;
  /** The roles of this stack's service runtimes: each forwards to the serve runtime. */
  private readonly serviceRuntimeRoleArns: string[] = [];

  constructor(scope: Construct, id: string, props: McpStackProps) {
    super(scope, id, props);
    this.addComponentTag("mcp");

    const region = cdk.Stack.of(this).region;
    const account = cdk.Stack.of(this).account;
    const { ssmPrefix } = resolveContext(this.node);

    const runtimeName = this.prefixed("mcp-server").replace(/-/g, "_");

    // ── Resolve Context Manager Runtime ARN from SSM ──────────────────
    const cmRuntimeArn = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/serve/runtime-arn`,
    );

    // IdP issuer and MCP client ID via SSM (avoids a cross-stack export on the
    // auth stack's UserPool/McpClient — see idp-authentication-stack.ts for the
    // writer).
    const issuerUrl = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/issuer`,
    );
    const mcpClientId = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/mcp-client-id`,
    );
    // JWT group claim name: read from SSM because "cognito:groups" is wrong on
    // the direct-OIDC path.
    const groupClaimName = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/authentication-group-token-name`,
    );

    // ── Backend Lambda ARNs (discovery tools) ─────────────────────────
    // Built from the functions' fixed names so this stack needs no dependency on
    // the metric-service and ontology stacks. Keep it that way: serve and mcp
    // share one image asset, and CDK makes that publish wait for all of mcp's
    // dependencies, so an edge here would delay ServeStack too.
    const metricServiceLambdaArn = prefixedLambdaArn(
      this,
      METRIC_API_FUNCTION_NAME,
    );
    const ontologyProxyLambdaArn = prefixedLambdaArn(
      this,
      ONTOLOGY_API_PROXY_FUNCTION_NAME,
    );

    // ── Security Group (minimal: HTTPS only) ──────────────────────────
    const mcpSg = new ec2.SecurityGroup(this, "McpSG", {
      vpc: props.vpc,
      description: "AgentCore Runtime - MCP Server (thin proxy)",
      allowAllOutbound: false,
    });
    // Its ENIs outlive the runtime by hours; destroy.sh deletes it afterwards.
    retainAgentCoreSecurityGroup(mcpSg);

    // HTTPS to VPC endpoints (AgentCore invocations)
    mcpSg.addEgressRule(
      ec2.Peer.ipv4(props.vpc.vpcCidrBlock),
      ec2.Port.tcp(443),
      "HTTPS to VPC endpoints (AgentCore)",
    );
    // HTTPS to AgentCore public endpoint (invocations API via NAT)
    mcpSg.addEgressRule(
      ec2.Peer.anyIpv4(),
      ec2.Port.tcp(443),
      "HTTPS to AgentCore invocations API",
    );

    // ── Container Image ───────────────────────────────────────────────
    const explicitImageUri = this.node.tryGetContext(
      "context_manager_image_uri",
    ) as string | undefined;

    const preferIpv4BuildArgs = resolvePreferIpv4BuildArgs(
      this,
      explicitImageUri ? "context_manager_image_uri" : undefined,
    );
    let imageUri: string;
    let dockerAsset: DockerImageAsset | undefined;
    if (explicitImageUri) {
      imageUri = explicitImageUri;
    } else {
      dockerAsset = new DockerImageAsset(this, "McpImage", {
        directory: Paths.root,
        // Same image as the serve stack's: same file and arguments, so the
        // two assets keep one hash with or without a package mirror.
        ...imageAssetSource(
          this,
          "context-manager",
          "packages/context-manager/Dockerfile",
          preferIpv4BuildArgs,
        ),
        platform: Platform.LINUX_ARM64,
      });
      imageUri = dockerAsset.imageUri;
    }

    // ── AgentCore Runtime (MCP protocol) ──────────────────────────────
    const runtime = new bedrockagentcore.Runtime(this, "McpRuntime", {
      runtimeName,
      ...AGENTCORE_PLATFORM_VERSION_PROPS,
      agentRuntimeArtifact:
        bedrockagentcore.AgentRuntimeArtifact.fromImageUri(imageUri),
      protocolConfiguration: bedrockagentcore.ProtocolType.MCP,
      networkConfiguration:
        bedrockagentcore.RuntimeNetworkConfiguration.usingVpc(this, {
          vpc: props.vpc,
          vpcSubnets: {
            subnets: agentCoreSupportedSubnets(
              props.vpc,
              props.agentCoreAzNames,
            ),
          },
          securityGroups: [
            mcpSg,
            ...(props.jwksClientSecurityGroup
              ? [props.jwksClientSecurityGroup]
              : []),
          ],
        }),
      tracingEnabled: false,
      description:
        "MCP Server - protocol adapter with PKCE auth, forwards execution to Context Manager",
      // Inbound authentication: authorizer, header allow-list and the verifier's
      // variables from ONE helper, spread last. The entry signs the call and
      // forwards the user's token in a custom header, which the server
      // verifies itself. Only the MCP client's audience: it is the one the
      // server's JWT check accepts (JWT_CLIENT_ID). (The serve runtime, which
      // MCP forwards to, accepts both clients.)
      ...agentCoreRuntimeInboundAuth({
        issuerUrl,
        allowedAudience: [mcpClientId],
        jwksUri: props.jwksUri,
        internalJwksDomain: props.internalJwksDomain,
        environmentVariables: {
          ...brandEnv(this.node),
          ENVIRONMENT: resolveContext(this.node).envName,
          SSM_PREFIX: ssmPrefix,
          LOG_LEVEL: "INFO",
          AWS_REGION: region,
          // Grant resolver needs roles/RRM tables
          ROLES_TABLE_NAME: props.rolesTable.tableName,
          RRM_TABLE_NAME: props.resourceRoleMappingsTable.tableName,
          GROUP_CLAIM_NAME: groupClaimName,
          // Execution tools forward to Context Manager via HTTP
          CM_RUNTIME_ARN: cmRuntimeArn,
          // Discovery tools invoke backend Lambdas directly
          METRIC_SERVICE_LAMBDA_ARN: metricServiceLambdaArn,
          ONTOLOGY_PROXY_LAMBDA_ARN: ontologyProxyLambdaArn,
          // Override entrypoint to run MCP server instead of Context Manager
          SCL_MCP_MODE: "true",
          // The default, stated so the template shows it. "false" is a local-dev
          // switch that the server refuses to start with under SCL_MCP_MODE.
          SCL_AUTH_ENABLED: "true",
          // The server's own JWT verification; callers are the MCP/CLI client,
          // so use mcpClientId.
          JWT_ISSUER_URL: issuerUrl,
          JWT_CLIENT_ID: mcpClientId,
          // JWT_JWKS_URI and the namespace an internal plain-HTTP address may be
          // fetched from.
          ...mcpServerOidcEnvironment({
            jwksUri: props.jwksUri,
            internalJwksDomain: props.internalJwksDomain,
          }),
        },
      }),
    });

    // ── IAM Policies (minimal) ────────────────────────────────────────

    // ECR image pull
    runtime.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["ecr:GetAuthorizationToken"],
        resources: ["*"],
      }),
    );
    if (explicitImageUri) {
      const ecr = parseEcrImageUri(explicitImageUri);
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "ecr:GetDownloadUrlForLayer",
            "ecr:BatchGetImage",
            "ecr:BatchCheckLayerAvailability",
          ],
          resources: [ecr.repositoryArn],
        }),
      );
    } else if (dockerAsset) {
      dockerAsset.repository.grantPull(runtime.role!);
    }

    // SSM read (resolve CM runtime ARN, other config)
    runtime.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["ssm:GetParameter"],
        resources: [
          `arn:${partitionOf(this)}:ssm:${region}:${account}:parameter${ssmPrefix}/*`,
        ],
      }),
    );

    // Invoke Context Manager via AgentCore invocations API
    runtime.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "bedrock-agentcore:InvokeAgentRuntime",
          "bedrock-agentcore:InvokeAgentRuntimeForUser",
        ],
        // With IAM inbound this grant IS the access control of a runtime: name
        // the one runtime this server forwards to, not every runtime of the
        // account.
        resources: [cmRuntimeArn, `${cmRuntimeArn}/*`],
      }),
    );

    // Invoke backend Lambdas directly (discovery tools)
    runtime.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["lambda:InvokeFunction"],
        resources: [metricServiceLambdaArn, ontologyProxyLambdaArn],
      }),
    );

    // DynamoDB read (grant resolver needs roles + resource-role-mappings)
    runtime.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "dynamodb:GetItem",
          "dynamodb:Query",
          "dynamodb:BatchGetItem",
        ],
        resources: [
          props.rolesTable.tableArn,
          props.resourceRoleMappingsTable.tableArn,
          props.resourceRoleMappingsTable.tableArn + "/index/*",
        ],
      }),
    );

    // ── SSM Parameters ────────────────────────────────────────────────
    // The entry forwards /agentcore/mcp/ to this runtime: it reads the ARN
    // from SSM and may invoke exactly this runtime.
    if (props.entryRole) {
      registerEntryBackends(this, "EntryBackends", {
        mcpRuntimeArn: runtime.agentRuntimeArn,
      });
      // The id names this stack's runtime: an inline policy's name comes
      // from its construct id, IAM keeps one inline policy per name on a role,
      // and the serve stack attaches "EntryInvokeRuntime" to the same role.
      grantToEntryRole(this, "EntryInvokeMcpRuntime", props.entryRole, [
        new iam.PolicyStatement({
          actions: ["bedrock-agentcore:InvokeAgentRuntime"],
          resources: [runtime.agentRuntimeArn, `${runtime.agentRuntimeArn}/*`],
        }),
      ]);
    }

    new ssm.StringParameter(this, "McpRuntimeArnParam", {
      parameterName: `${ssmPrefix}/mcp/runtime-arn`,
      stringValue: runtime.agentRuntimeArn,
      description: "AgentCore Runtime ARN for the MCP Server",
    });

    new ssm.StringParameter(this, "McpRuntimeRoleArnParam", {
      parameterName: `${ssmPrefix}/mcp/runtime-role-arn`,
      stringValue: runtime.role!.roleArn,
      description: "MCP Runtime IAM role ARN",
    });

    this.agentRuntimeArn = runtime.agentRuntimeArn;
    // This runtime invokes the serve runtime: its role is recorded as a
    // caller, for that runtime's resource policy.
    registerServeCallers(this, "ServeCallersMcp", "mcp", [
      runtime.role!.roleArn,
    ]);

    // ── Service runtimes (mcp_service_identities; none by default) ─────
    // A second runtime per configured service identity: same image, service
    // mode, invocable by exactly one role. Nothing above is changed by it, and
    // without the context key nothing below exists.
    const serviceIdentities = resolveMcpServiceIdentities(this, this.switches);
    if (serviceIdentities.length > 0) {
      if (!props.serviceTokenEndpoint) {
        throw new Error(
          "McpStack: mcp_service_identities needs the identity provider that is deployed with the product " +
            "(identity_provider=bundled): a service runtime's client, the audience of the user's token it " +
            "verifies and the address it confirms that token at are that provider's (serviceTokenEndpoint).",
        );
      }
      const rateTable = new DynamoDBTable(this, "ServiceCalls", {
        tableName: MCP_SERVICE_RATE_TABLE,
        partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
        sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
        timeToLiveAttribute: "expiresAt",
      }).table;
      const serviceSg = new ec2.SecurityGroup(this, "McpServiceSG", {
        vpc: props.vpc,
        description:
          "AgentCore Runtime - MCP service runtimes: token endpoint behind the entry",
        allowAllOutbound: false,
      });
      retainAgentCoreSecurityGroup(serviceSg);
      serviceSg.addEgressRule(
        ec2.Peer.ipv4(`${props.serviceTokenEndpoint.ipAddress}/32`),
        ec2.Port.tcp(props.serviceTokenEndpoint.port),
        "Token endpoint of the identity provider, through the entry",
      );
      if (!props.jwksUri) {
        // A service runtime verifies a user's token itself: it
        // needs the issuer's keys, from the key-only listener like every other
        // verifier.
        throw new Error(
          "McpStack: jwksUri is required when mcp_service_identities is set",
        );
      }
      const shared = {
        vpc: props.vpc,
        agentCoreAzNames: props.agentCoreAzNames,
        securityGroups: [
          mcpSg,
          serviceSg,
          // Admission to the identity provider's key-only listener.
          ...(props.jwksClientSecurityGroup
            ? [props.jwksClientSecurityGroup]
            : []),
        ],
        imageUri,
        dockerAsset,
        explicitImageUri,
        rateTable,
        environment: {
          ...brandEnv(this.node),
          ENVIRONMENT: resolveContext(this.node).envName,
          SSM_PREFIX: ssmPrefix,
          LOG_LEVEL: "INFO",
          AWS_REGION: region,
          ROLES_TABLE_NAME: props.rolesTable.tableName,
          RRM_TABLE_NAME: props.resourceRoleMappingsTable.tableName,
          CM_RUNTIME_ARN: cmRuntimeArn,
          METRIC_SERVICE_LAMBDA_ARN: metricServiceLambdaArn,
          ONTOLOGY_PROXY_LAMBDA_ARN: ontologyProxyLambdaArn,
          SCL_MCP_MODE: "true",
          SCL_AUTH_ENABLED: "true",
          // Serve is called with SigV4 and a token in the forwarded header: the
          // verified user's own. A call that names no user is refused.
          [AGENTCORE_INBOUND_AUTH_ENV]: "iam",
          // The end user of a call (docs/cn/interfaces/mcp-service-identity.md section 3a):
          // a user's access token in the MCP request's `params._meta`, which the
          // runtime verifies itself - issued by this issuer, for the delegated
          // audience and no other, to the console's login client - and then
          // confirms at the provider's userinfo endpoint (through the entry).
          // Not the JWT_* variables
          // of the other runtimes: no header reaches this one, and the token
          // it verifies has another audience.
          MCP_SERVICE_USER_ISSUER: issuerUrl,
          MCP_SERVICE_USER_USERINFO_URL: idpUserinfoUrl(issuerUrl),
          MCP_SERVICE_USER_AUDIENCE: DELEGATED_AUDIENCE,
          MCP_SERVICE_USER_AUTHORIZED_PARTIES: LAUNCHPAD_CLIENT_ID,
          GROUP_CLAIM_NAME: groupClaimName,
          // The key address, and the namespace an internal plain-HTTP one may
          // be fetched from.
          ...mcpServiceUserOidcEnvironment({
            jwksUri: props.jwksUri,
            internalJwksDomain: props.internalJwksDomain,
          }),
        },
        readStatements: [
          new iam.PolicyStatement({
            actions: [
              "bedrock-agentcore:InvokeAgentRuntime",
              "bedrock-agentcore:InvokeAgentRuntimeForUser",
            ],
            resources: [cmRuntimeArn, `${cmRuntimeArn}/*`],
          }),
          new iam.PolicyStatement({
            actions: ["lambda:InvokeFunction"],
            resources: [metricServiceLambdaArn, ontologyProxyLambdaArn],
          }),
          new iam.PolicyStatement({
            actions: [
              "dynamodb:GetItem",
              "dynamodb:Query",
              "dynamodb:BatchGetItem",
            ],
            resources: [
              props.rolesTable.tableArn,
              props.resourceRoleMappingsTable.tableArn,
              props.resourceRoleMappingsTable.tableArn + "/index/*",
            ],
          }),
        ],
      };
      for (const identity of serviceIdentities) {
        this.addServiceRuntime(identity, shared);
      }
      if (hasAgentAccessFunction(serviceIdentities)) {
        this.addAgentAccessFunction(serviceIdentities[0], rateTable, props);
      }
      // ... and so does every service runtime. A parameter of their own:
      // configuring an identity changes nothing that was there before.
      registerServeCallers(
        this,
        "ServeCallersMcpService",
        "mcp-service",
        this.serviceRuntimeRoleArns,
      );
    }

    // ── Outputs ───────────────────────────────────────────────────────
    new cdk.CfnOutput(this, "McpRuntimeArn", {
      value: runtime.agentRuntimeArn,
      description: "MCP AgentCore Runtime ARN",
    });

    new cdk.CfnOutput(this, "McpRuntimeId", {
      value: runtime.agentRuntimeId,
      description: "MCP AgentCore Runtime ID",
    });

    new cdk.CfnOutput(this, "McpRuntimeName", {
      value: runtimeName,
      description: "MCP AgentCore Runtime name",
    });
  }

  /**
   * The function behind `GET` / `PUT` / `DELETE /namespaces/{id}/agent-access`:
   * the console's "open to agents". It is the second writer of the open set
   * (`namespaces` in the identity's control item), beside the identity
   * provider's initializer, and its role is cut to that:
   *
   * - `GetItem` on this identity's control partition;
   * - `UpdateItem` on the same partition, restricted to the attributes in
   *   `AGENT_ACCESS_WRITABLE_ATTRIBUTES` - the way the service runtime's own
   *   role is restricted to its counters. It cannot enable the endpoint, record
   *   a verification or change a limit;
   * - `GetItem` on the namespaces table (a namespace must exist and be ACTIVE
   *   to be opened).
   *
   * It is reached through the API only: the handler is the API-authentication
   * wrapper with direct invocation denied, so a request must come through API
   * Gateway from the entry's role, carrying the authorizer's decision for
   * exactly the dispatched method and path. Nothing else is granted
   * `lambda:InvokeFunction` on it here.
   */
  private addAgentAccessFunction(
    identity: McpServiceIdentity,
    rateTable: dynamodb.ITable,
    props: McpStackProps,
  ): void {
    if (!props.lambdaSecurityGroup) {
      throw new Error(
        "McpStack: lambdaSecurityGroup is required with exactly one mcp_service_identities entry " +
          "(the agent-access function runs in the VPC with the platform's shared Lambda security group)",
      );
    }
    const { ssmPrefix } = resolveContext(this.node);
    const wrapped = apiIntegrationHandler(
      props.entryRole,
      "coa_control_plane.agent_access.handler.handler",
      "deny",
    );
    const namespacesTableName = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/namespace/namespaces-table-name`,
    );
    const fn = new lambda.Function(this, "AgentAccessFn", {
      functionName: this.prefixed("agent-access-api"),
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: wrapped.handler,
      // The control plane's bundle, as the namespace stack builds it: one asset.
      code: bundlePython({
        srcDirs: [
          Paths.controlPlaneSrc,
          Paths.commonLib,
          Paths.smithyGeneratedControlPlanePythonServer,
        ],
        requirementsFile: fromRoot(
          "packages/control-plane/requirements.lock.txt",
        ),
      }),
      timeout: cdk.Duration.seconds(15),
      memorySize: 256,
      vpc: props.vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [props.lambdaSecurityGroup],
      environment: {
        ...wrapped.environment,
        AGENT_ACCESS_TABLE: rateTable.tableName,
        AGENT_ACCESS_PRINCIPAL: identity.principal,
        AGENT_ACCESS_IDENTITY: identity.name,
        NAMESPACES_TABLE: namespacesTableName,
        ALLOWED_ORIGIN: props.allowedOrigin ?? "*",
      },
    });
    const ownPartition = {
      "dynamodb:LeadingKeys": [`SERVICE#${identity.principal}`],
    };
    fn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:GetItem"],
        resources: [rateTable.tableArn],
        conditions: { "ForAllValues:StringEquals": ownPartition },
      }),
    );
    fn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:UpdateItem"],
        resources: [rateTable.tableArn],
        conditions: {
          "ForAllValues:StringEquals": {
            ...ownPartition,
            "dynamodb:Attributes": [...AGENT_ACCESS_WRITABLE_ATTRIBUTES],
          },
          StringEqualsIfExists: { "dynamodb:ReturnValues": ["NONE"] },
        },
      }),
    );
    fn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:GetItem"],
        resources: [
          this.formatArn({
            service: "dynamodb",
            resource: "table",
            resourceName: namespacesTableName,
          }),
        ],
      }),
    );
    new ssm.StringParameter(this, "SsmAgentAccessFnArn", {
      parameterName: `${ssmPrefix}/${AGENT_ACCESS_FN_ARN_PARAMETER}`,
      stringValue: fn.functionArn,
      description:
        "Agent-access API Lambda ARN (open / close a namespace to agents)",
    });
  }

  /**
   * One service runtime: the MCP server in service mode for `identity`, and the
   * two alarms on its audit line. It is not registered with the entry and the
   * entry's role gets no grant.
   *
   * The resource policy that lets exactly `identity.callerRoleArn` invoke it is
   * NOT here: `AWS::BedrockAgentCore::ResourcePolicy` is not a registered type in
   * `aws-cn`. An operator puts and verifies it with
   * `scripts/cn_service_runtime_policy.py`, which reads the two parameters
   * written below. The runtime is safe without it because it refuses every tool
   * call until its control item says "enabled" for the runtime ARN recorded in
   * the first parameter — which a replaced runtime (new id, no policy) never
   * matches until it has been verified again.
   */
  private addServiceRuntime(
    identity: McpServiceIdentity,
    shared: {
      vpc: ec2.IVpc;
      agentCoreAzNames?: string[];
      securityGroups: ec2.ISecurityGroup[];
      imageUri: string;
      dockerAsset?: DockerImageAsset;
      explicitImageUri?: string;
      rateTable: dynamodb.ITable;
      environment: Record<string, string>;
      readStatements: iam.PolicyStatement[];
    },
  ): void {
    const id = `Service${identity.name.charAt(0).toUpperCase()}${identity.name.slice(1)}`;
    const runtimeName = this.prefixed(`mcp-svc-${identity.name}`).replace(
      /-/g,
      "_",
    );
    if (runtimeName.length > RUNTIME_NAME_MAX_LENGTH) {
      throw new Error(
        `McpStack: the service runtime name "${runtimeName}" is longer than ${RUNTIME_NAME_MAX_LENGTH} characters; shorten the identity's name`,
      );
    }
    const parameterPrefix = `${mcpServiceParameterPrefix(this)}${identity.name}`;
    const runtimeArnParameter = `${parameterPrefix}/runtime-arn`;
    // The same parameter the agent-access function reads (one per stack).
    const namespacesTableName = ssm.StringParameter.valueForStringParameter(
      this,
      `${resolveContext(this.node).ssmPrefix}/namespace/namespaces-table-name`,
    );

    const runtime = new bedrockagentcore.Runtime(this, `${id}Runtime`, {
      runtimeName,
      ...AGENTCORE_PLATFORM_VERSION_PROPS,
      agentRuntimeArtifact: bedrockagentcore.AgentRuntimeArtifact.fromImageUri(
        shared.imageUri,
      ),
      protocolConfiguration: bedrockagentcore.ProtocolType.MCP,
      networkConfiguration:
        bedrockagentcore.RuntimeNetworkConfiguration.usingVpc(this, {
          vpc: shared.vpc,
          vpcSubnets: {
            subnets: agentCoreSupportedSubnets(
              shared.vpc,
              shared.agentCoreAzNames,
            ),
          },
          securityGroups: shared.securityGroups,
        }),
      tracingEnabled: false,
      // A gateway without MCP sessions starts a session per call; idle ones
      // are ended quickly so they do not pile up against the account quota.
      lifecycleConfiguration: {
        idleRuntimeSessionTimeout: cdk.Duration.seconds(
          identity.idleSessionTimeoutSeconds,
        ),
        maxLifetime: cdk.Duration.seconds(identity.maxLifetimeSeconds),
      },
      description: `MCP Server in service mode for the service identity ${identity.name}`,
      // IAM inbound and NO header allow-list: nothing a caller sends reaches the
      // container except the body, so no header can carry an identity. Who may
      // call is decided by the resource policy (put by the operator script);
      // for whom a call is made, by a user's token in the body that the
      // runtime verifies against the variables here. A call without one is
      // refused.
      authorizerConfiguration:
        bedrockagentcore.RuntimeAuthorizerConfiguration.usingIAM(),
      environmentVariables: {
        ...shared.environment,
        // The principal, and NOT the namespaces it is served in: that pin is
        // in the principal's control item in the table below, set by an
        // operator after the deployment and read at every tool call. A
        // runtime whose item lists none refuses every call.
        MCP_SERVICE_PRINCIPAL: identity.principal,
        MCP_SERVICE_RATE_TABLE: shared.rateTable.tableName,
        // A name, not the ARN: the runtime cannot be told its own ARN at
        // creation. It reads the parameter and compares it with the ARN the
        // operator verified.
        MCP_SERVICE_RUNTIME_ARN_PARAMETER: runtimeArnParameter,
        // Its own name. The id in a runtime's ARN is `<name>-<suffix>`, and
        // CloudFormation can replace a runtime only under a new name, so a
        // replacement never takes the parameter's ARN (still the old
        // runtime's until the stack has finished) for its own.
        MCP_SERVICE_RUNTIME_NAME: runtimeName,
        // The NAME of the parameter holding the entry's CA, which the runtime
        // reads at each userinfo request. Not the certificate itself: AgentCore
        // refuses a variable value with a line break
        // ("Environment variable value contains invalid control characters").
        MCP_SERVICE_CA_PARAMETER: entryParameterNames(this).caCertificate,
        // Read for the names in the list of data domains, nothing else (below).
        MCP_SERVICE_DATA_DOMAIN_NAMES_TABLE: namespacesTableName,
        ...identity.limits,
      },
    });

    // ── The runtime's own role ──────────────────────────────────────────
    runtime.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["ecr:GetAuthorizationToken"],
        resources: ["*"],
      }),
    );
    if (shared.explicitImageUri) {
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "ecr:GetDownloadUrlForLayer",
            "ecr:BatchGetImage",
            "ecr:BatchCheckLayerAvailability",
          ],
          resources: [parseEcrImageUri(shared.explicitImageUri).repositoryArn],
        }),
      );
    } else if (shared.dockerAsset) {
      shared.dockerAsset.repository.grantPull(runtime.role!);
    }
    for (const statement of shared.readStatements) {
      runtime.addToRolePolicy(statement);
    }
    this.serviceRuntimeRoleArns.push(runtime.role!.roleArn);
    // The two parameters it reads: the ARN of the runtime deployed for this
    // identity, and the entry's CA certificate (public) for the token
    // request. (The MCP server reads no other parameter; the user-facing
    // runtime's grant on the whole prefix is not copied here.)
    runtime.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["ssm:GetParameter"],
        resources: [
          this.formatArn({
            service: "ssm",
            resource: "parameter",
            resourceName: runtimeArnParameter.replace(/^\//, ""),
          }),
          this.formatArn({
            service: "ssm",
            resource: "parameter",
            resourceName: entryParameterNames(this).caCertificate.replace(
              /^\//,
              "",
            ),
          }),
        ],
      }),
    );
    // The call gate: read this principal's control item, update its counters.
    // The update may write the counter attributes only, so the runtime cannot
    // enable itself, record a verification, change its limits or change the
    // namespaces it is pinned to (`namespaces` in the control item).
    runtime.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:GetItem"],
        resources: [shared.rateTable.tableArn],
        conditions: {
          "ForAllValues:StringEquals": {
            "dynamodb:LeadingKeys": [`SERVICE#${identity.principal}`],
          },
        },
      }),
    );
    runtime.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:UpdateItem"],
        resources: [shared.rateTable.tableArn],
        conditions: {
          "ForAllValues:StringEquals": {
            "dynamodb:LeadingKeys": [`SERVICE#${identity.principal}`],
            "dynamodb:Attributes": ["pk", "sk", "calls", "expiresAt"],
          },
          StringEqualsIfExists: { "dynamodb:ReturnValues": ["NONE"] },
        },
      }),
    );

    // The names of the data domains it lists: a namespace's metadata record,
    // three attributes of it. No call is decided by them; the grant resolver
    // has already said the user may view the namespace.
    runtime.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:GetItem"],
        resources: [
          this.formatArn({
            service: "dynamodb",
            resource: "table",
            resourceName: namespacesTableName,
          }),
        ],
        conditions: {
          "ForAllValues:StringLike": { "dynamodb:LeadingKeys": ["NS#*"] },
          "ForAllValues:StringEquals": {
            "dynamodb:Attributes": [
              "PK",
              "SK",
              "name",
              "displayName",
              "description",
            ],
          },
          StringEqualsIfExists: { "dynamodb:Select": "SPECIFIC_ATTRIBUTES" },
        },
      }),
    );

    // ── Audit line → metrics → alarms ───────────────────────────────────
    // The log group is AgentCore's, not this stack's: the service creates
    // `/aws/bedrock-agentcore/runtimes/<runtime id>-DEFAULT` itself, and it
    // exists by the time the runtime resource completes (a LogGroup
    // resource of that name fails with "already exists" right after the
    // runtime's CREATE_COMPLETE). Its name contains the
    // runtime id, so it cannot be created beforehand either. It is referred to
    // by name; the filters wait for the runtime. Retention and removal are
    // therefore not set here (as for the serve and the user-facing MCP runtime,
    // whose groups this app does not manage): see the runbook
    // (docs/cn/interfaces/mcp-service-identity.md §4).
    const logGroup = logs.LogGroup.fromLogGroupName(
      this,
      `${id}LogGroup`,
      `/aws/bedrock-agentcore/runtimes/${runtime.agentRuntimeId}-DEFAULT`,
    );
    const metricNamespace = this.prefixed("mcp-service");
    const metric = (metricName: string, ...terms: string[]) => {
      const filter = new logs.MetricFilter(this, `${id}${metricName}Filter`, {
        logGroup,
        // Terms, not a JSON pattern: holds however the platform frames the line.
        filterPattern: logs.FilterPattern.allTerms(...terms),
        metricNamespace,
        metricName,
        metricValue: "1",
        unit: cloudwatch.Unit.COUNT,
      });
      // The group exists once the runtime does; never before.
      filter.node.addDependency(runtime);
      return new cloudwatch.Metric({
        namespace: metricNamespace,
        metricName,
        statistic: cloudwatch.Stats.SUM,
      });
    };
    const refusals = metric(
      `${id}Refusals`,
      "mcp_service_call",
      "refused",
    ).with({ period: cdk.Duration.minutes(5) });
    const calls = metric(`${id}Calls`, "mcp_service_call").with({
      period: cdk.Duration.days(1),
    });
    new cloudwatch.Alarm(this, `${id}RefusalsAlarm`, {
      alarmName: this.prefixed(`mcp-svc-${identity.name}-refusals`),
      // What the metric counts: every audit line with outcome "refused",
      // whatever its reason (docs/cn/interfaces/mcp-service-identity.md §5;
      // what to check for each is in its §4). Not all of them are the
      // caller's doing: the text names every reason, in groups, and the last
      // group is outages, which refuse every call. CloudWatch gives a
      // description 1024 characters, so the groups are named in a word.
      alarmDescription:
        `Service identity ${identity.name}: ${SERVICE_REFUSALS_ALARM_THRESHOLD} or more tool calls were refused in five minutes. ` +
        "See the mcp_service_call lines of the runtime's log and the interface document, section 4. " +
        "Caller: namespace_not_pinned, namespace_required, option_not_allowed, undeclared_argument, invalid_argument, " +
        "rate_minute, rate_day, busy, cm_denied on some calls. User: user_token_missing, no_grant, action_denied. " +
        "Token: user_token_malformed, user_token_invalid, user_token_expired, user_token_audience, user_token_claims, " +
        "user_inactive, caller_ref_mismatch, user_token_not_sealed, user_token_sealed_malformed, user_token_sealed_expired, " +
        "user_token_sealed_binding, user_token_sealed_invalid. State: disabled, policy_unverified, no_namespace_pin, " +
        "bad_namespace_pin. Outages, not the caller's doing: cm_denied on every call (serve cannot evaluate its " +
        "authorization policies), limiter_unavailable (the counter table), user_check_unavailable (it cannot confirm a user), " +
        "user_token_sealed_unavailable (it cannot have a sealed token decrypted).",
      metric: refusals,
      threshold: SERVICE_REFUSALS_ALARM_THRESHOLD,
      evaluationPeriods: 1,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    new cloudwatch.Alarm(this, `${id}VolumeAlarm`, {
      alarmName: this.prefixed(`mcp-svc-${identity.name}-volume`),
      alarmDescription: `Service identity ${identity.name}: ${identity.dailyCallsAlarmThreshold} or more tool calls in a day.`,
      metric: calls,
      threshold: identity.dailyCallsAlarmThreshold,
      evaluationPeriods: 1,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });

    // ── A change of the namespace pin → metric → alarm ──────────────────
    // Which namespaces this runtime serves is changed after the deployment,
    // by the identity provider's initializer (set-service-identity-namespaces),
    // and no deployment, no CloudFormation event and no CloudTrail management
    // event records it. The initializer writes one line per change, and one
    // per refused attempt, to its own log group (the identity stack's, which
    // exists before this stack: a service identity needs the bundled
    // provider). This counts the lines that name the action and this
    // identity; one in five minutes raises the alarm. Like the two above it
    // has no action: somebody has to look. A pin changed by writing the table
    // directly never reaches this log; the runtime's own
    // service_namespace_pin_changed line is the record of that.
    const pinChangesMetricName = `${id}NamespacePinChanges`;
    new logs.MetricFilter(this, `${id}NamespacePinChangesFilter`, {
      logGroup: logs.LogGroup.fromLogGroupName(
        this,
        `${id}InitializerLogGroup`,
        `/aws/lambda/${this.prefixed("idp-init")}`,
      ),
      filterPattern: logs.FilterPattern.allTerms(
        "idp_set-service-identity-namespaces",
        identity.name,
      ),
      metricNamespace,
      metricName: pinChangesMetricName,
      metricValue: "1",
      unit: cloudwatch.Unit.COUNT,
    });
    new cloudwatch.Alarm(this, `${id}NamespacePinChangedAlarm`, {
      alarmName: this.prefixed(`mcp-svc-${identity.name}-namespaces-changed`),
      alarmDescription:
        `Service identity ${identity.name}: the namespaces its service runtime serves were changed, or somebody tried to change them, ` +
        "through the identity provider's initializer (set-service-identity-namespaces). Expected right after an operator did it; otherwise find out who. " +
        "The initializer's log has the line: previous, namespaces, by (as the invoker stated it) and at, or the refusal and its reason. " +
        "What the runtime serves now: cn_service_runtime_policy.py show. See the interface document, section 2b.",
      metric: new cloudwatch.Metric({
        namespace: metricNamespace,
        metricName: pinChangesMetricName,
        statistic: cloudwatch.Stats.SUM,
        period: cdk.Duration.minutes(5),
      }),
      threshold: 1,
      evaluationPeriods: 1,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });

    // ── The key a user's token is sealed under ──────────────────────────
    if (identity.userTokenKey) {
      this.addUserTokenKey(id, identity, identity.userTokenKey, runtime, {
        parameterName: `${parameterPrefix}/user-token-key-arn`,
      });
    }

    // ── What the operator script and the runtime itself read ───────────
    new ssm.StringParameter(this, `${id}RuntimeArnParam`, {
      parameterName: runtimeArnParameter,
      stringValue: runtime.agentRuntimeArn,
      description: `ARN of the deployed MCP service runtime for ${identity.name}; changes when the runtime is replaced`,
    });
    new ssm.StringParameter(this, `${id}CallerRoleArnParam`, {
      parameterName: `${parameterPrefix}/caller-role-arn`,
      stringValue: identity.callerRoleArn,
      description: `The one IAM role that may invoke the MCP service runtime for ${identity.name}`,
    });
    new ssm.StringParameter(this, `${id}PrincipalParam`, {
      parameterName: `${parameterPrefix}/principal`,
      stringValue: identity.principal,
      description: `Principal (sub) the MCP service runtime for ${identity.name} acts as`,
    });
    new cdk.CfnOutput(this, `${id}RuntimeArn`, {
      value: runtime.agentRuntimeArn,
      description: `MCP service runtime ARN (${identity.name}): the gateway target's runtime`,
    });
    new cdk.CfnOutput(this, `${id}RuntimeId`, {
      value: runtime.agentRuntimeId,
      description: `MCP service runtime id (${identity.name}): a new id means a replaced runtime without a resource policy - run cn_service_runtime_policy.py put and verify, then enable`,
    });
  }

  /**
   * The KMS key of ONE service identity: the calling console encrypts a user's
   * access token under it before the token leaves the console, and this
   * identity's runtime - nobody else - has KMS decrypt it
   * (`coa_mcp.sealed_token`; docs/cn/interfaces/mcp-service-identity.md §3a).
   *
   * The key policy is the whole of who may use the key. The account is given
   * the administration of the key action by action and nothing else: no
   * wildcard, no `kms:Decrypt`, `kms:Encrypt`, `kms:ReEncrypt*`,
   * `kms:GenerateDataKey*` or `kms:CreateGrant` - so no IAM policy
   * (AdministratorAccess included) can decrypt with it or hand out a grant;
   * whoever wants to has to rewrite this policy, which CloudTrail records.
   *
   * - Decrypt: this runtime's execution role, named. Only for the one use.
   * - Encrypt: the account, on the condition that the caller is the console
   *   host's role. Not the role named as a principal: the two products' stacks
   *   are deployed side by side and KMS refuses a policy that names a role
   *   which does not exist yet, and a rebuilt host is a new role of the same
   *   name. So the role needs its own IAM statement too (Launchpad's host
   *   template), limited by the alias made here.
   *
   * Deleted with the stack (KMS's shortest waiting period): a sealed token
   * lives fifteen minutes, nothing has to be decrypted later.
   */
  private addUserTokenKey(
    id: string,
    identity: McpServiceIdentity,
    settings: McpServiceUserTokenKey,
    runtime: bedrockagentcore.Runtime,
    names: { parameterName: string },
  ): void {
    const account = `arn:${partitionOf(this)}:iam::${this.account}:root`;
    const forThisUse = {
      "kms:EncryptionContext:lp:use": MCP_SERVICE_USER_TOKEN_USE,
    };
    const key = new kms.CfnKey(this, `${id}UserTokenKey`, {
      description: `MCP service runtime ${identity.name}: a user's access token is encrypted for it by the calling console`,
      keySpec: "SYMMETRIC_DEFAULT",
      keyUsage: "ENCRYPT_DECRYPT",
      enableKeyRotation: true,
      pendingWindowInDays: 7,
      keyPolicy: {
        Version: "2012-10-17",
        Statement: [
          {
            Sid: "AccountAdministersTheKey",
            Effect: "Allow",
            Principal: { AWS: account },
            Action: USER_TOKEN_KEY_ADMINISTRATION,
            Resource: "*",
          },
          {
            Sid: "TheServiceRuntimeDecrypts",
            Effect: "Allow",
            Principal: { AWS: runtime.role!.roleArn },
            Action: "kms:Decrypt",
            Resource: "*",
            Condition: { StringEquals: forThisUse },
          },
          {
            Sid: "TheConsoleHostEncrypts",
            Effect: "Allow",
            Principal: { AWS: account },
            Action: "kms:Encrypt",
            Resource: "*",
            Condition: {
              ArnEquals: { "aws:PrincipalArn": settings.sealerRoleArn },
              StringEquals: forThisUse,
            },
          },
        ],
      },
    });
    new kms.CfnAlias(this, `${id}UserTokenKeyAlias`, {
      aliasName: settings.alias,
      targetKeyId: key.attrKeyId,
    });
    // The runtime is told its key by ARN (it names the key in every request and
    // takes no other); set here because the key's policy needs the runtime's role.
    (runtime.node.defaultChild as cdk.CfnResource).addPropertyOverride(
      `EnvironmentVariables.${MCP_SERVICE_USER_TOKEN_KEYS_ENV}`,
      key.attrArn,
    );
    new ssm.StringParameter(this, `${id}UserTokenKeyArnParam`, {
      parameterName: names.parameterName,
      stringValue: key.attrArn,
      description: `ARN of the key a user's token is sealed under for the MCP service runtime ${identity.name}: what the calling console encrypts with`,
    });
  }
}
