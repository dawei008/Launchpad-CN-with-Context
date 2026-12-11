// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";
import * as bedrockagentcore from "aws-cdk-lib/aws-bedrockagentcore";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { DockerImageAsset, Platform } from "aws-cdk-lib/aws-ecr-assets";
import { Construct } from "constructs";
import type { IAlarmActionStrategy } from "cdk-monitoring-constructs/lib/common/alarm/action";
import {
  resolveContext,
  namespaceTagKey,
  resolvePreferIpv4BuildArgs,
} from "../../context";
import { agentCoreSupportedSubnets } from "../../utils/agentcore-az";
import { retainAgentCoreSecurityGroup } from "../../utils/agentcore-teardown";
import { brandEnv } from "../../utils/brand-env";
import { assertLabSwitchAllowed } from "../../utils/environment-policy";
import { metricNamespaceEnv } from "../../utils/metric-namespace";
import { parseEcrImageUri } from "../../utils/ecr-utils";
import {
  GRAPH_SOURCES_ENV,
  graphSourcesEnabled,
} from "../../utils/graph-sources";
import { bundlePython } from "../../utils/python-bundling";
import { fromRoot, Paths } from "../../paths";
import { DynamoDBTable, SCLStack, SclMonitoring } from "../../constructs";
import {
  MODEL_NAME_NOT_CONFIGURED,
  DEFAULT_GRAPH_URI_BASE,
} from "../../constants";
import { TABLE_NAMES } from "@coa/shared";
import {
  METADATA_STORE_READ_ACTIONS,
  importMetadataTable,
  metadataStoreEnvironment,
} from "../../constructs/cn/metadata-table";
import { partitionOf } from "../../utils/partition";
import {
  AGENTCORE_PLATFORM_VERSION_PROPS,
  QUERY_TRACES_TABLE_NAME,
  QUERY_TRACE_RETENTION_DAYS_DEFAULT,
  resolveQueryTraceRetentionDays,
} from "../../utils/deployment-switches";
import {
  agentCoreRuntimeInboundAuth,
  registerEntryBackends,
} from "../../constructs/cn/entry";
import {
  DOWNLOAD_TICKET_PREFIX,
  EntryRole,
  grantToEntryRole,
} from "../entry-wiring";
import {
  GRAPHRAG_INDEX_PATTERNS,
  grantVectorIndexAccess,
} from "../../constructs/cn/opensearch-domain";
import { imageAssetSource } from "../../utils/image-build-sources";
import {
  MCP_SERVICE_AUDIENCE,
  resolveMcpServiceIdentities,
} from "../../utils/mcp-service-identity";
import { DELEGATED_AUDIENCE } from "../../constructs/cn/idp/oidc-settings";
import { registerServeCallers } from "../../utils/serve-callers";

/**
 * Query trace history: what the serve runtime logs about a record it did not
 * write, and when that is worth an operator's look (the alarms below; names and
 * meaning in docs/cn/interfaces/query-trace-history.md, section 9.7).
 *
 * A record that was not written, for a reason that is not the caller's doing:
 * the write failed (a missing permission or table, throttling), the recorder
 * of a query could not be built, or the store could not be built at start-up
 * (the feature is then off in that process and says nothing else). None of
 * these happens in normal operation, so one is enough.
 */
export const QUERY_TRACE_WRITE_FAILED_EVENTS = [
  "query_trace_write_failed",
  "query_trace_recorder_unavailable",
  "query_trace_store_unavailable",
] as const;
export const QUERY_TRACE_WRITE_FAILED_ALARM_THRESHOLD = 1;
/**
 * A write that did not finish within the time a query waits for it (250 ms)
 * or within the client's own limits. An occasional one is expected (the first
 * write of a fresh microVM); a table that cannot be reached gives two per
 * query (the wait, then the client), so ten in five minutes is five queries.
 * The threshold is reasoned, not measured: adjust it to a deployment's own
 * numbers.
 */
export const QUERY_TRACE_WRITE_TIMEOUT_EVENT = "query_trace_write_timeout";
export const QUERY_TRACE_WRITE_TIMEOUT_ALARM_THRESHOLD = 10;
/** A record that was written: the count the two above are read against. */
export const QUERY_TRACE_WRITTEN_EVENT = "query_trace_written";

export interface ServeStackProps extends cdk.StackProps {
  /** VPC for AgentCore Runtime network interfaces. */
  readonly vpc: ec2.IVpc;
  /** Security group of the vector store (the OpenSearch domain) — AgentCore SG needs ingress here. */
  readonly aossSecurityGroup: ec2.ISecurityGroup;
  /** Neptune cluster security group — AgentCore SG needs ingress here (Gremlin/SPARQL). */
  readonly neptuneSecurityGroup: ec2.ISecurityGroup;
  /** Lambda security group (allowAllOutbound) for the search proxy. TODO(aoss-proxy): remove */
  readonly lambdaSecurityGroup: ec2.ISecurityGroup;
  /** Neptune cluster ARN — graph store for ontology traversal. */
  readonly neptuneClusterArn: string;
  /** Neptune cluster writer endpoint (host for SigV4 Gremlin/SPARQL). */
  readonly neptuneEndpoint: string;

  /** S3 bucket ARN — compiled ontology artifacts (OWL, R2RML). */
  readonly ontologyBucketArn: string;
  /** VKG translation service endpoint (e.g. http://vkg.coa-dev-services.local:8080). */
  readonly vkgEndpoint: string;
  /** S3 bucket name for Athena query results. */
  readonly athenaResultsBucketName?: string;
  /**
   * Roles DDB table (authnz stack) — the serve-path Cedar authorizer loads
   * role policies from DDB (control-plane parity, enables namespace-custom
   * policies on the data path). Required, matching {@link ApiStack}; the authnz
   * stack always provides it. Seed-only operation is selected at the runtime
   * layer (the `ROLES_TABLE_NAME` env var being unset), not by omitting it here.
   */
  readonly rolesTable: dynamodb.ITable;
  /** Resource-role-mappings DDB table (authnz stack) — resolves principal
   *  (user/group) grants to globalRoles/resourceRoles for Cedar evaluation. */
  readonly resourceRoleMappingsTable: dynamodb.ITable;
  /**
   * AgentCore-supported AZ **names** for the deploying account (resolved
   * in the app entrypoint). Used to defensively filter the subnets handed
   * to AgentCore Runtime. Omit to pass all subnets through.
   */
  readonly agentCoreAzNames?: string[];

  /** Name of the LLM for query resolution (NL-to-SPARQL, synthesis), as the
   *  model gateway knows it. There is no built-in name: without it the runtime
   *  carries a placeholder and the stack is not deployed. */
  readonly bedrockLlmModelId?: string;

  /** Name of the embedding model for query embedding + the graphrag lexical
   *  retriever, as the model gateway knows it. MUST match what doc-kg-build
   *  ingested with; resolved from the SSM deploy config. Falls back to the
   *  shared default when omitted. */
  readonly bedrockEmbedModelId?: string;

  /**
   * Vector dimension of the deployment's embeddings, set on the runtime and
   * the search proxy. Defaults to 1024.
   */
  readonly embedDimensions?: number;

  /** Comma-separated list of model IDs allowed for per-request override.
   *  When omitted, any valid model ID is accepted (open by default). */
  readonly allowedOverrideModels?: string[];

  /** OE alarm action strategy (SNS/chatbot routing). */
  readonly alarmAction?: IAlarmActionStrategy;

  /**
   * Additional security group for the runtime: the identity stack's
   * `JwksClient` group, whose only rule is egress to the identity provider's
   * JWKS-only listener. Unset with an identity provider outside the VPC.
   */
  readonly jwksClientSecurityGroup?: ec2.ISecurityGroup;

  /**
   * JWKS URL of the identity provider inside the VPC (`oidcSettings.jwksUri`)
   * and the private DNS namespace it lives under. Required (synth fails
   * without the URL): the runtime verifies the forwarded user token itself.
   */
  readonly jwksUri?: string;
  readonly internalJwksDomain?: string;

  /**
   * The entry's task role: granted `InvokeAgentRuntime` on exactly this
   * runtime.
   */
  readonly entryRole?: EntryRole;
}

/**
 * Serve layer: Context Manager on Bedrock AgentCore Runtime.
 *
 * Uses the L2 alpha construct (@aws-cdk/aws-bedrock-agentcore-alpha) which
 * handles role trust policy, workload identity, and runtime lifecycle
 * automatically — matching the proven Fusion pattern.
 *
 * The runtime's image is `context_manager_image_uri` (CDK context) when given,
 * otherwise an image asset built from packages/context-manager.
 */
/**
 * Variables of the serve runtime whose value, when it is the one given here,
 * is the fallback the serve code uses when the variable is absent
 * (`packages/context-manager/src/coa_serve`; a test reads those files and
 * pins every pair). The runtime must stay within AgentCore's limit of 50
 * variables, so a variable holding its fallback is not set; set to anything
 * else it is kept. Numbers compare by value.
 */
export const SERVE_CODE_DEFAULTS: Readonly<Record<string, string>> = {
  LOG_LEVEL: "INFO",
  TIER3_STRATEGY: "lexical-baseline",
  LEXICAL_RETRIEVER_STRATEGY: "topic_beam",
  REDSHIFT_SERVE_DATABASE: "dev",
  NEPTUNE_TIMEOUT: "8",
  TIER1_METRIC_TIMEOUT_S: "35",
  SCL_CEDAR_FAIL_OPEN_NO_ROLES: "false",
  DEEP_REASONING_ONTOLOGY_TIMEOUT_S: "6",
  DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE: "0",
  DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD: "0",
  DEEP_REASONING_STABILITY_STEPS: "2",
  DEEP_REASONING_STOP_TELEMETRY: "false",
};

export class ServeStack extends SCLStack {
  public readonly agentRuntimeName: string;
  /** Search proxy Lambda ARN — shared with MCP stack. */
  public readonly aossProxyLambdaArn: string;
  /** AgentCore Runtime public invocations endpoint for SSE streaming. */
  public readonly queryEndpoint?: string;

  constructor(scope: Construct, id: string, props: ServeStackProps) {
    super(scope, id, props);
    this.addComponentTag("serve");

    this.agentRuntimeName = this.prefixed("context-manager");

    const region = cdk.Stack.of(this).region;
    const account = cdk.Stack.of(this).account;
    const { prefix, ssmPrefix } = resolveContext(this.node);

    // The deployment's one embedding dimension, for every unit here that
    // embeds or queries a vector index (model-provider.md §3).
    const embedDimensionsEnvironment: Record<string, string> = {
      BEDROCK_EMBED_DIMENSIONS: String(props.embedDimensions ?? 1024),
    };
    // ── Resolve OpenSearch config via SSM (decoupled from storage stack exports) ──
    const opensearchEndpoint = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/opensearch/endpoint`,
    );
    const opensearchCollectionName =
      ssm.StringParameter.valueForStringParameter(
        this,
        `${ssmPrefix}/opensearch/collection-name`,
      );
    const opensearchCollectionArn = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/opensearch/collection-arn`,
    );

    // ── Construct sources table name deterministically ─────────────────
    // Avoids an SSM cross-stack read from SourcesStack (which would create a
    // circular dependency when SourcesStack needs this stack's runtime role ARN).
    const dataSourcesTableName = this.prefixed(TABLE_NAMES.SOURCES);
    const dataSourcesTableArn = `arn:${partitionOf(this)}:dynamodb:${region}:${account}:table/${dataSourcesTableName}`;

    // The metadata store, owned by the namespace stack (deployed before this one).
    const metadataTable = importMetadataTable(this, "MetadataStoreTable");

    const namespacesTableName = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/namespace/namespaces-table-name`,
    );

    // IdP issuer/client IDs via SSM (avoids a cross-stack export on the auth
    // stack's UserPool/UserPoolClient/McpClient — see idp-authentication-stack.ts
    // for the writer). The MCP client ID is included in the allowed audience so
    // ID tokens minted for the MCP/CLI client are also accepted.
    const issuerUrl = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/issuer`,
    );
    const clientId = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/userpool-client-id`,
    );
    const mcpClientId = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/mcp-client-id`,
    );
    // The JWT claim name carrying group membership: the deployment's
    // configured claim (oidcSettings.groupClaim), read from SSM. A wrong name
    // silently breaks all group-based role resolution.
    const groupClaimName = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/authentication-group-token-name`,
    );
    const namespacesTableArn = `arn:${partitionOf(this)}:dynamodb:${region}:${account}:table/${namespacesTableName}`;

    const runtimeName = this.agentRuntimeName.replace(/-/g, "_");

    // ── Security Group ──────────────────────────────────────────────────

    const agentCoreSg = new ec2.SecurityGroup(this, "AgentCoreSG", {
      vpc: props.vpc,
      description: "AgentCore Runtime - Context Manager",
      allowAllOutbound: false,
    });
    // Its ENIs outlive the runtime by hours; destroy.sh deletes it afterwards.
    retainAgentCoreSecurityGroup(agentCoreSg);

    agentCoreSg.addEgressRule(
      ec2.Peer.ipv4(props.vpc.vpcCidrBlock),
      ec2.Port.tcp(443),
      "HTTPS to VPC endpoints",
    );
    agentCoreSg.addEgressRule(
      ec2.Peer.anyIpv4(),
      ec2.Port.tcp(443),
      "HTTPS to external services via NAT",
    );
    agentCoreSg.addEgressRule(
      ec2.Peer.ipv4(props.vpc.vpcCidrBlock),
      ec2.Port.tcp(8182),
      "Neptune within VPC",
    );
    agentCoreSg.addEgressRule(
      ec2.Peer.ipv4(props.vpc.vpcCidrBlock),
      ec2.Port.tcp(8080),
      "VKG service within VPC",
    );
    agentCoreSg.addEgressRule(
      ec2.Peer.ipv4(props.vpc.vpcCidrBlock),
      ec2.Port.tcp(5432),
      "PostgreSQL to JDBC sources within VPC",
    );
    agentCoreSg.addEgressRule(
      ec2.Peer.ipv4(props.vpc.vpcCidrBlock),
      ec2.Port.tcp(3306),
      "MySQL to JDBC sources within VPC",
    );
    agentCoreSg.addEgressRule(
      ec2.Peer.ipv4(props.vpc.vpcCidrBlock),
      ec2.Port.tcp(1433),
      "MSSQL to JDBC sources within VPC",
    );
    agentCoreSg.addEgressRule(
      ec2.Peer.ipv4(props.vpc.vpcCidrBlock),
      ec2.Port.tcp(5439),
      "Redshift to JDBC sources within VPC",
    );

    // ── Cross-VPC JDBC egress (peering / TGW destination CIDRs) ──────
    // When jdbc_peer_cidrs or jdbc_tgw_cidrs are configured, the serve
    // runtime must reach databases in those remote networks. Without these
    // rules, connections hang at 60s (TCP SYN silently dropped by SG).
    // Standard DB ports: PostgreSQL(5432), MySQL(3306), MSSQL(1433), Redshift(5439).
    const jdbcDbPorts = [5432, 3306, 1433, 5439];
    const parseCidrs = (key: string): string[] => {
      const raw = this.node.tryGetContext(key);
      if (typeof raw !== "string" || !raw.trim()) {
        return [];
      }
      return raw
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
    };
    const remoteCidrs = [
      ...parseCidrs("jdbc_peer_cidrs"),
      ...parseCidrs("jdbc_tgw_cidrs"),
    ];
    // RDF_SPARQL graph sources ship dark: with `-c graph_sources=on` only, serve
    // gets the env var, the source-cluster data read and the peer 8182 egress.
    const graphSources = graphSourcesEnabled(this.node);
    for (const cidr of remoteCidrs) {
      for (const port of jdbcDbPorts) {
        agentCoreSg.addEgressRule(
          ec2.Peer.ipv4(cidr),
          ec2.Port.tcp(port),
          `JDBC port ${port} to peer network ${cidr}`,
        );
      }
      // An RDF_SPARQL graph source can be a Neptune cluster in a peered / TGW
      // network; the in-VPC 8182 rule above does not reach it. The remote
      // cluster's own SG must also admit 8182 from this VPC (owned by that cluster).
      if (graphSources) {
        agentCoreSg.addEgressRule(
          ec2.Peer.ipv4(cidr),
          ec2.Port.tcp(8182),
          `SPARQL (graph source) to peer network ${cidr}`,
        );
      }
    }

    // Allow AgentCore → vector store (L1 to avoid cross-stack cycle)
    new ec2.CfnSecurityGroupIngress(this, "AossVpceIngress", {
      groupId: props.aossSecurityGroup.securityGroupId,
      ipProtocol: "tcp",
      fromPort: 443,
      toPort: 443,
      sourceSecurityGroupId: agentCoreSg.securityGroupId,
      description: "Allow HTTPS from AgentCore to AOSS VPC endpoint",
    });

    // Allow AgentCore → Neptune (L1 to avoid cross-stack cycle). Without this,
    // agentCoreSg's egress rule on 8182 is necessary but not sufficient —
    // Neptune's own SG only allowed ingress from the ECS and Lambda SGs, so
    // every Gremlin/SPARQL call from the AgentCore runtime hung until
    // ConnectTimeout (~30s) and Tier-1/Tier-2 resolution never completed.
    new ec2.CfnSecurityGroupIngress(this, "NeptuneIngress", {
      groupId: props.neptuneSecurityGroup.securityGroupId,
      ipProtocol: "tcp",
      fromPort: 8182,
      toPort: 8182,
      sourceSecurityGroupId: agentCoreSg.securityGroupId,
      description: "Allow Neptune Gremlin/SPARQL from AgentCore runtime",
    });

    // ── Search Proxy Lambda ───────────────────────────────────────────
    // The runtime's hand-rolled vector search goes through this function
    // (OPENSEARCH_PROXY_LAMBDA_ARN below); the graphrag retrievers connect to
    // the domain directly (docs/cn/interfaces/vector-store.md §7).

    const proxyCode = bundlePython({
      srcDirs: [
        fromRoot("packages/context-manager/lambda/aoss-search-proxy"),
        // index.py imports coa_common (resolve_region); include
        // libs/common/src + its runtime deps or the Lambda fails at import
        // with Runtime.ImportModuleError: No module named
        // 'coa_common'.
        fromRoot("libs/common/src"),
      ],
      requirementsFile: fromRoot(
        "packages/context-manager/lambda/aoss-search-proxy/requirements.lock.txt",
      ),
      architecture: "arm64",
    });

    const aossProxyFn = new lambda.Function(this, "AossSearchProxyFn", {
      functionName: this.prefixed("aoss-search-proxy"),
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      handler: "index.handler",
      code: proxyCode,
      timeout: cdk.Duration.seconds(30),
      memorySize: 512,
      environment: {
        OPENSEARCH_ENDPOINT: opensearchEndpoint,
        ...embedDimensionsEnvironment,
      },
      vpc: props.vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [props.lambdaSecurityGroup],
    });

    // Expose for MCP stack to share the same proxy
    this.aossProxyLambdaArn = aossProxyFn.functionArn;

    // Write to SSM so other stacks can read without cross-stack exports
    new ssm.StringParameter(this, "AossProxyArnParam", {
      parameterName: `${ssmPrefix}/serve/aoss-proxy-lambda-arn`,
      stringValue: aossProxyFn.functionArn,
      description: "AOSS search proxy Lambda ARN (shared with MCP stack)",
    });

    // Vector store access of the search proxy: read on the namespace and
    // GraphRAG indexes of the domain (docs/cn/interfaces/vector-store.md §4).
    grantVectorIndexAccess(aossProxyFn, {
      domainArn: opensearchCollectionArn,
      access: "read",
      indexPatterns: [
        `${opensearchCollectionName}-*`,
        ...GRAPHRAG_INDEX_PATTERNS,
      ],
    });

    // OE monitoring (cdk-monitoring-constructs). Covers the search proxy
    // Lambda; AgentCore Runtime internal health is not monitored (no native facade support).
    const monitoring = new SclMonitoring(this, "Monitoring", {
      alarmNamePrefix: this.prefixed("serve"),
      alarmAction: props.alarmAction,
    });
    monitoring.monitorLambda(aossProxyFn);

    // ── Session Metadata Table (DynamoDB) ────────────────────────────────
    // Lightweight index for session discovery (most-recent lookup). It stores
    // session metadata only, no message content.
    const sessionMetadata = new DynamoDBTable(this, "SessionMetadata", {
      tableName: "session-metadata",
      partitionKey: { name: "userId", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sessionId", type: dynamodb.AttributeType.STRING },
      timeToLiveAttribute: "ttl",
    });
    sessionMetadata.addGlobalSecondaryIndex({
      indexName: "userId-lastActiveAt-index",
      partitionKey: { name: "userId", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "lastActiveAt", type: dynamodb.AttributeType.STRING },
      projectionType: dynamodb.ProjectionType.ALL,
    });
    // GSI for namespace-scoped session queries (most recent per user+namespace)
    sessionMetadata.addGlobalSecondaryIndex({
      indexName: "userId-nsLastActiveAt-index",
      partitionKey: { name: "userId", type: dynamodb.AttributeType.STRING },
      sortKey: {
        name: "nsLastActiveAt",
        type: dynamodb.AttributeType.STRING,
      },
      projectionType: dynamodb.ProjectionType.ALL,
    });

    const sessionMetadataTableArn = sessionMetadata.table.tableArn;

    // ── Query traces (query_trace_history; off by default) ───────────────
    // One record per resolved query, written and read by the serve runtime
    // only (docs/cn/interfaces/query-trace-history.md). With the switch off:
    // no table, no variable, no statement. The DynamoDBTable construct gives
    // it what every table of this project has: on-demand billing, AWS-managed
    // encryption at rest and point-in-time recovery.
    // The index holds keys only: it finds a record by request id, the record
    // itself is read from the table.
    const queryTraces = this.switches.queryTraceHistory
      ? new DynamoDBTable(this, "QueryTraces", {
          tableName: QUERY_TRACES_TABLE_NAME,
          partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
          sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
          timeToLiveAttribute: "ttl",
          // Unlike the other tables, in EVERY environment: the switch is off by
          // default and CDK context is not persisted, so one deployment that
          // forgets the variable removes this resource from the stack. The
          // table then stays, with its records, and nothing can delete it by
          // accident. Removing it for good is an operator's deliberate act
          // (docs/cn/interfaces/query-trace-history.md, section 9.5).
          removalPolicy: cdk.RemovalPolicy.RETAIN,
          deletionProtection: true,
        })
      : undefined;
    queryTraces?.addGlobalSecondaryIndex({
      indexName: "requestId-index",
      partitionKey: { name: "requestId", type: dynamodb.AttributeType.STRING },
      projectionType: dynamodb.ProjectionType.KEYS_ONLY,
    });
    // A person's own records, newest first (the list of somebody who may not see
    // the whole namespace reads this index and nothing else, so it never touches
    // a record of anybody else). It projects what a list row shows and what a
    // listing filters on: OWN_INDEX_ATTRIBUTES of
    // packages/context-manager/src/coa_serve/query_trace_store.py, which a unit
    // test there compares with this list. On a table that exists already the
    // stack update creates the index and DynamoDB fills it from the records.
    queryTraces?.addGlobalSecondaryIndex({
      indexName: "principal-index",
      partitionKey: { name: "principal", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
      projectionType: dynamodb.ProjectionType.INCLUDE,
      nonKeyAttributes: [
        "requestId",
        "namespaceId",
        "ts",
        "entry",
        "principalLabel",
        "mode",
        "answeredBy",
        "status",
        "errorType",
        "totalMs",
        "stepCount",
        "truncated",
        "partial",
        "sessionId",
        "callerRef",
        "question",
        "ttl",
        "questionLower",
      ],
    });
    const queryTraceRetentionDays = resolveQueryTraceRetentionDays(this);
    const serviceIdentities = queryTraces
      ? resolveMcpServiceIdentities(this, this.switches)
      : [];
    const queryTraceServiceLabels =
      serviceIdentities.length > 0
        ? JSON.stringify(
            Object.fromEntries(
              serviceIdentities.map((identity) => [
                identity.principal,
                identity.name,
              ]),
            ),
          )
        : undefined;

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
      dockerAsset = new DockerImageAsset(this, "ContextManagerImage", {
        directory: Paths.root,
        // The image's Dockerfile and build arguments, plus the package
        // sources when a mirror is set for the build
        // (utils/image-build-sources.ts).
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

    {
      // No session memory of its own: a playground session's turns are the
      // asker's own records in the query trace history (coa_serve
      // session_context), read with the grants below.

      // serve reads NEPTUNE_TIMEOUT with a bare float() on every Neptune query,
      // so a bad value must fail synth, not the first request. The ontology
      // lookup must time out before the tool step does, or it never degrades
      // to empty. Defaults match the code defaults.
      const secondsContext = (key: string, fallback: number): number => {
        const raw: unknown = this.node.tryGetContext(key) ?? fallback;
        const value = Number(raw);
        if (!Number.isFinite(value) || value <= 0) {
          throw new Error(
            `${key} must be a positive number of seconds, got "${String(raw)}"`,
          );
        }
        return value;
      };
      const ontologyTimeoutS = secondsContext(
        "deep_reasoning_ontology_timeout_s",
        6,
      );
      const neptuneTimeoutS = secondsContext("neptune_timeout_s", 8);
      const perToolTimeoutS = secondsContext(
        "deep_reasoning_per_tool_timeout_s",
        45,
      );
      if (ontologyTimeoutS >= perToolTimeoutS) {
        throw new Error(
          `deep_reasoning_ontology_timeout_s (${ontologyTimeoutS}) must be below ` +
            `deep_reasoning_per_tool_timeout_s (${perToolTimeoutS})`,
        );
      }

      const runtime = new bedrockagentcore.Runtime(this, "AgentCoreRuntime", {
        runtimeName,
        ...AGENTCORE_PLATFORM_VERSION_PROPS,
        agentRuntimeArtifact:
          bedrockagentcore.AgentRuntimeArtifact.fromImageUri(imageUri),
        // Defense-in-depth: even though NetworkStack pins the VPC's
        // AZs to AgentCore-supported ones, filter again here so an
        // imported VPC (or a future regression) can't sneak an
        // unsupported subnet through. ``agentCoreSupportedSubnets``
        // throws at synth time if the result would be empty.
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
              agentCoreSg,
              ...(props.jwksClientSecurityGroup
                ? [props.jwksClientSecurityGroup]
                : []),
            ],
          }),
        description: "Context Manager orchestration service",
        // Inbound authentication: authorizer, header allow-list and the
        // variables the runtime's own verifier reads, from ONE helper and
        // spread last. The entry and the other server-side callers sign the
        // call and forward the user's token in a custom header, which the
        // runtime verifies itself (docs/cn/interfaces/entry.md §6, §8).
        ...agentCoreRuntimeInboundAuth({
          issuerUrl,
          // ID tokens from the web app AND the MCP proxy (`aud` == client id);
          // with a service identity configured, also the service audience and
          // the audience of a user's token that a service MCP runtime verified
          // and handed on — here and on no other verifier (besides that
          // runtime itself), so such a token is good for the serve runtime
          // behind a service MCP runtime and for nothing else.
          allowedAudience: [
            clientId,
            mcpClientId,
            ...(resolveMcpServiceIdentities(this, this.switches).length > 0
              ? [MCP_SERVICE_AUDIENCE, DELEGATED_AUDIENCE]
              : []),
          ],
          jwksUri: props.jwksUri,
          internalJwksDomain: props.internalJwksDomain,
          environmentVariables: this.withinRuntimeVariableLimit({
            ...brandEnv(this.node),
            // Serve publishes embedding and authorization metrics; this names the
            // deployment's own namespace for them (lib/utils/metric-namespace.ts).
            ...metricNamespaceEnv(this.node),
            ENVIRONMENT: resolveContext(this.node).envName,
            LOG_LEVEL: "INFO",
            AWS_REGION: region,
            // Which audience marks a user's token handed on by a service MCP
            // runtime: serve files such a query as coming through that
            // runtime, from the verified token and not from the request.
            ...(resolveMcpServiceIdentities(this, this.switches).length > 0 && {
              COA_DELEGATED_AUDIENCE: DELEGATED_AUDIENCE,
            }),
            NEPTUNE_ENDPOINT: props.neptuneEndpoint,
            VKG_ENDPOINT: props.vkgEndpoint,
            OPENSEARCH_ENDPOINT: opensearchEndpoint,
            // TODO(aoss-proxy): remove once the direct path to the domain is confirmed
            OPENSEARCH_PROXY_LAMBDA_ARN: aossProxyFn.functionArn,
            ATHENA_OUTPUT_S3: `s3://${props.athenaResultsBucketName ?? this.prefixed("athena-results")}/`,
            // Platform bucket that holds UPLOADED documents (<namespaceId>/raw/<uploadId>/...).
            // Upload sources carry no bucket of their own, so Deep Reasoning's document
            // reads resolve them here. Same name the sources stack gives the bucket; the
            // prefix-scoped S3 read grant below already covers it.
            SOURCES_DATA_BUCKET: `${this.prefixed("sources-data")}-${account}`,
            ATHENA_WORKGROUP_PREFIX: `${this.prefixed("")}`,
            // ATHENA_WORKGROUP_PREFIX is a fallback; primary resolution reads
            // athenaWorkgroupName from the namespaces DDB table at runtime.
            // Redshift Data API `Database` used for awsdatacatalog queries.
            // Redshift Serverless namespaces default their DB to "dev"; override
            // via the redshift_serve_database context if a namespace differs.
            REDSHIFT_SERVE_DATABASE:
              (this.node.tryGetContext("redshift_serve_database") as string) ??
              "dev",
            OSS_ONTOLOGY_INDEX: opensearchCollectionName,
            // Default engine for a request that does not set `options.mode`. Standard
            // (not deep reasoning), because deep reasoning runs ~90s at p50 and the
            // REST/MCP callers time out at 15-30s. This does NOT gate construction —
            // the deep-reasoning retriever is always built, so an explicit
            // `options.mode: "deep-reasoning"` still engages the loop.
            //
            // Within standard, the engine is "lexical-baseline" running topic_beam
            // (LEXICAL_RETRIEVER_STRATEGY below). Override with TIER3_STRATEGY context to get
            // back to "hand-rolled" (or "deep-reasoning") deployment-wide.
            TIER3_STRATEGY:
              (this.node.tryGetContext("tier3_strategy") as string) ??
              "lexical-baseline",
            // The graphrag strategy standard mode runs under lexical-baseline. Only
            // consulted when TIER3_STRATEGY == "lexical-baseline"; a per-request
            // options.retrieverStrategy still overrides it.
            LEXICAL_RETRIEVER_STRATEGY:
              (this.node.tryGetContext(
                "lexical_retriever_strategy",
              ) as string) ?? "topic_beam",
            // RDF_SPARQL graph sources (native Tier-2 SPARQL); absent means off.
            ...(graphSources && { [GRAPH_SOURCES_ENV]: "true" }),
            // Tier-2 flat NL→SQL: append the tables one induced FK hop out from the
            // retrieved ones. On in the code default, so this key exists to turn it
            // OFF (`-c serve_nl2sql_graph_expand=false`) or to pin it explicitly —
            // an operator should not need an image rebuild to disable a retrieval
            // lever that misbehaves on their schema. Left absent, the runtime's own
            // default applies and the variable is not set at all, so the code stays
            // the single source of truth for what "default" means.
            ...(this.node.tryGetContext("serve_nl2sql_graph_expand") !==
              undefined && {
              SERVE_NL2SQL_GRAPH_EXPAND: String(
                this.node.tryGetContext("serve_nl2sql_graph_expand"),
              ),
            }),
            // Deployment-wide switch for the recommended Deep Reasoning options that a
            // request leaves unset. "off" puts every option back to off, for callers
            // that cannot send per-request options (the REST Query contract carries
            // none). Absent: the variable is not set and the recommended set applies.
            ...(this.node.tryGetContext(
              "serve_deep_reasoning_default_options",
            ) !== undefined && {
              DEEP_REASONING_DEFAULT_OPTIONS: String(
                this.node.tryGetContext("serve_deep_reasoning_default_options"),
              ),
            }),
            // Companion budget: how many walked tables may be appended (default 8 in
            // code — the value the walk was benchmarked at). Raise when the missing
            // join table is plausibly further down the FK ordering.
            ...(this.node.tryGetContext(
              "serve_nl2sql_graph_expand_max_tables",
            ) !== undefined && {
              SERVE_NL2SQL_GRAPH_EXPAND_MAX_TABLES: String(
                this.node.tryGetContext("serve_nl2sql_graph_expand_max_tables"),
              ),
            }),
            // Deep-reasoning Tier-3 budgets. The 30s code default squeezes later tools
            // below their runtime (graphrag strategy calls take 10-40s); much above this
            // the AgentCore endpoint returns an empty envelope. MUST stay under
            // RESOLVE_TIMEOUT_S below, which is itself under the ~180s AgentCore
            // ceiling. Note the synthesis floor (retriever.py _MIN_SYNTHESIS_TIMEOUT_S)
            // is 60s, so worst case is budget + 60, not budget + reserve.
            DEEP_REASONING_TIME_BUDGET_S:
              (this.node.tryGetContext(
                "deep_reasoning_time_budget_s",
              ) as string) ?? "110",
            DEEP_REASONING_PER_TOOL_TIMEOUT_S:
              (this.node.tryGetContext(
                "deep_reasoning_per_tool_timeout_s",
              ) as string) ?? "45",
            DEEP_REASONING_SYNTHESIS_RESERVE_S:
              (this.node.tryGetContext(
                "deep_reasoning_synthesis_reserve_s",
              ) as string) ?? "25",
            DEEP_REASONING_ONTOLOGY_TIMEOUT_S: String(ontologyTimeoutS),
            NEPTUNE_TIMEOUT: String(neptuneTimeoutS),
            // Deep-reasoning stop signals. serve parses all four once, in config.py
            // load_config() at startup: a malformed or out-of-range value logs a
            // warning and falls back to the code default (it is not clamped). The
            // defaults below match those code defaults, so a deploy changes nothing
            // until an operator sets them. SUFFICIENCY_MIN_CONFIDENCE (float 0..1)
            // holds back a "sufficient" stop whose confidence is below it;
            // PROGRESS_SIMILARITY_THRESHOLD (float 0..1) stops once the working
            // answer stays at or above this cosine similarity for STABILITY_STEPS
            // (int 1..20) compared replies; STOP_TELEMETRY (bool) records per-reply
            // stop_signals traces even when both thresholds are 0. String() keeps a
            // JSON-number context value (e.g. from cdk.json) a string env var.
            DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE: String(
              this.node.tryGetContext(
                "deep_reasoning_sufficiency_min_confidence",
              ) ?? "0",
            ),
            DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD: String(
              this.node.tryGetContext(
                "deep_reasoning_progress_similarity_threshold",
              ) ?? "0",
            ),
            DEEP_REASONING_STABILITY_STEPS: String(
              this.node.tryGetContext("deep_reasoning_stability_steps") ?? "2",
            ),
            DEEP_REASONING_STOP_TELEMETRY: String(
              this.node.tryGetContext("deep_reasoning_stop_telemetry") ??
                "false",
            ),
            // Hard per-request cap inside serve (main.py RESOLVE_TIMEOUT_S, clamped
            // 10..300). Must exceed DEEP_REASONING_TIME_BUDGET_S + SYNTHESIS_RESERVE_S
            // or serve aborts a session the deep-reasoning budget still considers live.
            RESOLVE_TIMEOUT_S:
              (this.node.tryGetContext("resolve_timeout_s") as string) ?? "170",
            // Tier-1 curated metrics execute synchronously. Keep their SQL budget
            // explicit and operator-configurable instead of inheriting the
            // CompositeQueryExecutor's 10-second method default.
            TIER1_METRIC_TIMEOUT_S:
              (this.node.tryGetContext("tier1_metric_timeout_s") as string) ??
              "35",
            // Whole-translation budget for the NL->SPARQL->SQL route (T-Box build, LLM
            // call, validation and every validate-and-retry attempt), clamped 10..600 in
            // nl_to_sparql. Unset => the shipped 60s, so no deployment moves. Raising it
            // matters on wide namespaces, where 60s was the binding constraint rather than a backstop.
            //
            // Outer budgets bound this one and it cannot raise them: RESOLVE_TIMEOUT_S
            // above, half of it if the request retries translation, 90s under
            // strategy="best", and ~29s over REST. See
            // nl_to_sparql._resolve_translation_timeout_s.
            //
            ...(this.node.tryGetContext("serve_vkg_translation_timeout_s") !==
              undefined && {
              SERVE_VKG_TRANSLATION_TIMEOUT_S: String(
                this.node.tryGetContext("serve_vkg_translation_timeout_s"),
              ),
            }),
            // Same base as the writers (metric-service NDB_GRAPH_URI_BASE,
            // ontology-engine neptune_db_graph). Serve reads these graphs, so a
            // reader-only override matches nothing — hence the guard above.
            GRAPH_URI_TEMPLATE: `${DEFAULT_GRAPH_URI_BASE}/{namespace}`,
            DATA_SOURCES_TABLE: dataSourcesTableName,
            NAMESPACES_TABLE: namespacesTableName,
            // The relations each data domain registered and a steward approved:
            // a caller with a table or column restriction reads no other
            // (coa_serve/clients/relation_catalog.py). Absent, every statement
            // of such a caller is refused.
            ...metadataStoreEnvironment(metadataTable),
            // Serve-path Cedar: DDB role-policy loading (control-plane parity).
            ROLES_TABLE_NAME: props.rolesTable.tableName,
            // Role resolution: maps principal (user/group) to globalRoles/resourceRoles.
            RRM_TABLE_NAME: props.resourceRoleMappingsTable.tableName,
            // IdP group claim name, resolved via SSM above.
            GROUP_CLAIM_NAME: groupClaimName,
            SESSION_METADATA_TABLE: sessionMetadata.table.tableName,
            // Query traces: the table's name turns the writer and the two
            // read actions on; absent, serve neither writes nor reads. The
            // retention is passed only when it is not the code's own 30 days.
            ...(queryTraces && {
              QUERY_TRACES_TABLE: queryTraces.table.tableName,
              // Display names of the service identities, by subject id, so that
              // their records show "launchpad" and not a bare id. Only where
              // both the history and an identity are configured. Its keys are
              // also how serve tells a service identity from a person: by this
              // configuration, not by a role the principal holds.
              ...(queryTraceServiceLabels && {
                QUERY_TRACE_SERVICE_LABELS: queryTraceServiceLabels,
              }),
              ...(queryTraceRetentionDays !==
                QUERY_TRACE_RETENTION_DAYS_DEFAULT && {
                QUERY_TRACE_RETENTION_DAYS: String(queryTraceRetentionDays),
              }),
            }),
            SCL_CEDAR_FAIL_OPEN_NO_ROLES: (() => {
              const optIn =
                this.node.tryGetContext("cedar_fail_open_no_roles") === "true";
              // Lets a caller with no resolved role pass the query gate: a
              // lab switch, refused unless the deployment is declared ephemeral.
              if (optIn) {
                assertLabSwitchAllowed(
                  this.node,
                  "cedar_fail_open_no_roles (SCL_CEDAR_FAIL_OPEN_NO_ROLES)",
                );
              }
              return optIn ? "true" : "false";
            })(),
            // Always emitted so the effective query model is visible in the template.
            BEDROCK_MODEL_ID:
              props.bedrockLlmModelId ?? MODEL_NAME_NOT_CONFIGURED,
            // Query embedding + graphrag lexical retriever MUST use the same model
            // doc-kg-build ingested with. Config-resolved so a non-US deploy
            // can set a region-appropriate model; shared ts-shared constant is the
            // fallback, keeping producers and consumers on one value.
            BEDROCK_EMBED_MODEL_ID:
              props.bedrockEmbedModelId ?? MODEL_NAME_NOT_CONFIGURED,
            ...(props.allowedOverrideModels?.length && {
              ALLOWED_OVERRIDE_MODELS: props.allowedOverrideModels.join(","),
            }),
            // Model provider and gateway; the embedding dimension.
            ...this.modelProvider.environment,
            ...embedDimensionsEnvironment,
          }),
        }),
      });
      this.modelProvider.grantKeyRead(runtime);

      // ── AgentCore public endpoint for SSE streaming ──────────────────
      // Write the runtime ARN to the config. The frontend constructs the
      // full InvokeAgentRuntime URL at runtime using the ARN + region.
      this.queryEndpoint = runtime.agentRuntimeArn;

      // ── Add service-specific IAM policies to the L2's auto-created role ──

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

      // SSM read access
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["ssm:GetParameter"],
          resources: [
            `arn:${partitionOf(this)}:ssm:${region}:${account}:parameter${ssmPrefix}/*`,
          ],
        }),
      );

      // Neptune — graph store (read-only). Two read surfaces, two statements:
      //   1. the SHARED ontology endpoint (T-Box) — always the platform cluster;
      //   2. a graph source's DATA endpoint (A-Box) — a customer-chosen cluster
      //      whose resource id is known only from the source record at request
      //      time, so it is granted on every cluster in THIS account and region
      //      (registration accepts only a cluster of the deployment's region).
      //      Cross-account Neptune is out of scope. The SPARQL firewall keeps every
      //      such query read-only.
      // Off, only the first exists, without a sid, so the deployed policy is unchanged.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          ...(graphSources && { sid: "ServeNeptuneOntologyRead" }),
          actions: ["neptune-db:ReadDataViaQuery"],
          resources: [props.neptuneClusterArn],
        }),
      );
      if (graphSources) {
        runtime.addToRolePolicy(
          new iam.PolicyStatement({
            sid: "ServeNeptuneSourceDataRead",
            actions: ["neptune-db:ReadDataViaQuery"],
            resources: [
              `arn:${cdk.Aws.PARTITION}:neptune-db:${region}:${account}:*/*`,
            ],
          }),
        );
      }

      // DynamoDB — data sources registry (read-only)
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "dynamodb:GetItem",
            "dynamodb:Query",
            "dynamodb:BatchGetItem",
          ],
          resources: [
            dataSourcesTableArn,
            dataSourcesTableArn + "/index/*",
            namespacesTableArn,
            // Roles table (Cedar role policies) — read-only.
            props.rolesTable.tableArn,
            // RRM table (role resolution via PrincipalIndex GSI) — read-only.
            props.resourceRoleMappingsTable.tableArn,
            props.resourceRoleMappingsTable.tableArn + "/index/*",
          ],
        }),
      );

      // DynamoDB — the metadata store (read-only): which relations a data
      // domain registered, and their review status.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [...METADATA_STORE_READ_ACTIONS],
          resources: [metadataTable.tableArn],
        }),
      );

      // DynamoDB — session metadata (read-write for session lifecycle)
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "dynamodb:PutItem",
            "dynamodb:GetItem",
            "dynamodb:Query",
            "dynamodb:DeleteItem",
            "dynamodb:UpdateItem",
          ],
          resources: [
            sessionMetadataTableArn,
            sessionMetadataTableArn + "/index/*",
          ],
        }),
      );

      // DynamoDB — query traces: write one record per query, read a day's
      // partition (the list) and one record (by request id through the
      // keys-only index, then the item). No update, delete or scan.
      if (queryTraces) {
        runtime.addToRolePolicy(
          new iam.PolicyStatement({
            actions: ["dynamodb:PutItem", "dynamodb:GetItem", "dynamodb:Query"],
            resources: [queryTraces.table.tableArn],
          }),
        );
        // The indexes can only be queried.
        runtime.addToRolePolicy(
          new iam.PolicyStatement({
            actions: ["dynamodb:Query"],
            resources: [
              queryTraces.table.tableArn + "/index/requestId-index",
              queryTraces.table.tableArn + "/index/principal-index",
            ],
          }),
        );

        // ── Records that were not written → metrics → alarms ─────────────
        // A query never fails because of its trace, so a table the runtime
        // cannot write to shows nowhere but in its log. The log group is
        // AgentCore's, as for the MCP service runtime (mcp-stack.ts): the
        // service creates it with the runtime, its name holds the runtime id,
        // and this stack refers to it by name; the filters wait for the
        // runtime. Terms, not a JSON pattern: holds however the platform
        // frames the line. No alarm action: this deployment has no
        // notification channel (the alarms show in CloudWatch).
        const traceLogGroup = logs.LogGroup.fromLogGroupName(
          this,
          "QueryTraceLogGroup",
          `/aws/bedrock-agentcore/runtimes/${runtime.agentRuntimeId}-DEFAULT`,
        );
        const traceMetricNamespace = this.prefixed(QUERY_TRACES_TABLE_NAME);
        const traceMetric = (
          metricName: string,
          events: readonly string[],
        ): cloudwatch.Metric => {
          events.forEach((event, index) => {
            const filter = new logs.MetricFilter(
              this,
              `QueryTrace${metricName}Filter${index}`,
              {
                logGroup: traceLogGroup,
                filterPattern: logs.FilterPattern.allTerms(event),
                metricNamespace: traceMetricNamespace,
                metricName,
                metricValue: "1",
                unit: cloudwatch.Unit.COUNT,
              },
            );
            // The group exists once the runtime does; never before.
            filter.node.addDependency(runtime);
          });
          return new cloudwatch.Metric({
            namespace: traceMetricNamespace,
            metricName,
            statistic: cloudwatch.Stats.SUM,
            period: cdk.Duration.minutes(5),
          });
        };
        traceMetric("Written", [QUERY_TRACE_WRITTEN_EVENT]);
        new cloudwatch.Alarm(this, "QueryTraceWriteFailedAlarm", {
          alarmName: this.prefixed("query-trace-write-failed"),
          alarmDescription:
            "Query trace history: the serve runtime did not write the record of a query (the query itself was answered). " +
            "Its log has the line: query_trace_write_failed with the error type (AccessDeniedException: the runtime role's statement on the table; " +
            "ResourceNotFoundException: the table is gone; a throttling type: the table's capacity), " +
            "query_trace_recorder_unavailable, or query_trace_store_unavailable (at start-up; that process then keeps no history at all). " +
            "What to check: docs/cn/interfaces/query-trace-history.md, section 9.7.",
          metric: traceMetric("WriteFailed", QUERY_TRACE_WRITE_FAILED_EVENTS),
          threshold: QUERY_TRACE_WRITE_FAILED_ALARM_THRESHOLD,
          evaluationPeriods: 1,
          comparisonOperator:
            cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
          treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
        });
        new cloudwatch.Alarm(this, "QueryTraceWriteTimeoutAlarm", {
          alarmName: this.prefixed("query-trace-write-timeout"),
          alarmDescription:
            `Query trace history: ${QUERY_TRACE_WRITE_TIMEOUT_ALARM_THRESHOLD} or more record writes in five minutes did not finish in time. ` +
            "Each query_trace_write_timeout line of the serve runtime's log names the stage: wait (the query answered after waiting 250 ms; " +
            "the record may still be written), connect or read (the table did not answer; the record is lost). " +
            "Many connect or read lines: the runtime cannot reach DynamoDB. Many wait lines only: writes are slow, queries are delayed by 250 ms each. " +
            "What to check: docs/cn/interfaces/query-trace-history.md, section 9.7.",
          metric: traceMetric("WriteTimeout", [
            QUERY_TRACE_WRITE_TIMEOUT_EVENT,
          ]),
          threshold: QUERY_TRACE_WRITE_TIMEOUT_ALARM_THRESHOLD,
          evaluationPeriods: 1,
          comparisonOperator:
            cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
          treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
        });
      }

      // S3 — ontology bucket + Athena results + data buckets
      const athenaResultsBucket =
        props.athenaResultsBucketName ?? this.prefixed("athena-results");
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "s3:GetObject",
            "s3:ListBucket",
            "s3:PutObject",
            "s3:GetBucketLocation",
            // Required for Athena to write query results reliably
            "s3:AbortMultipartUpload",
            "s3:ListMultipartUploadParts",
            "s3:DeleteObject",
          ],
          resources: [
            props.ontologyBucketArn,
            props.ontologyBucketArn + "/*",
            `arn:${partitionOf(this)}:s3:::${athenaResultsBucket}`,
            `arn:${partitionOf(this)}:s3:::${athenaResultsBucket}/*`,
            `arn:${partitionOf(this)}:s3:::${this.prefixed("demo-data")}`,
            `arn:${partitionOf(this)}:s3:::${this.prefixed("demo-data")}/*`,
          ],
        }),
      );

      // S3 — data source buckets that Athena reads from (Glue tables backed by S3).
      // Lake Formation GetDataAccess handles LF-governed tables, but non-LF tables
      // require direct IAM S3 access. Scoped to prefix-matching buckets.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation"],
          resources: [
            `arn:${partitionOf(this)}:s3:::${prefix}-*`,
            `arn:${partitionOf(this)}:s3:::${prefix}-*/*`,
          ],
        }),
      );

      // Athena — query execution + federated catalog resolution
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "athena:StartQueryExecution",
            "athena:GetQueryExecution",
            "athena:GetQueryResults",
            "athena:GetWorkGroup",
            "athena:GetDataCatalog",
          ],
          resources: [
            `arn:${partitionOf(this)}:athena:${region}:${account}:workgroup/*`,
            `arn:${partitionOf(this)}:athena:${region}:${account}:datacatalog/*`,
          ],
        }),
      );

      // Redshift Data API — execute Glue/Iceberg queries via Redshift
      // Serverless (`awsdatacatalog` auto-mount) as an alternative to Athena for
      // Glue sources that opt in (GlueConfiguration.executionEngine=REDSHIFT).
      // The workgroup itself is provisioned/owned by the customer and named at
      // onboarding; this grants the serve runtime the Data API + Serverless
      // credential-vend actions to run statements against those workgroups. The
      // Glue/Lake Formation/S3 grants below are shared with the Athena path and
      // already cover the auto-mount's catalog + underlying-data reads.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "redshift-data:ExecuteStatement",
            "redshift-data:DescribeStatement",
            "redshift-data:GetStatementResult",
            "redshift-data:ListStatements",
          ],
          // redshift-data actions do not support resource-level scoping to a
          // specific workgroup/statement (statement ids are created at call time
          // and owned by this principal); AWS models these as account-wide.
          resources: ["*"],
        }),
      );
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["redshift-serverless:GetCredentials"],
          resources: [
            `arn:${partitionOf(this)}:redshift-serverless:${region}:${account}:workgroup/*`,
          ],
        }),
      );

      // Federated (nested) Glue catalogs are named `{sanitizedPrefix}ds_*` by the
      // federation provisioner; their database/table ARNs carry the catalog segment.
      const fedCatalogPrefix =
        this.prefixed("")
          .toLowerCase()
          .replace(/[^a-z0-9]/g, "") + "ds_";

      // Glue — read table/database/catalog metadata for Athena queries.
      // Nested Glue federated catalogs require actions on arn:...:catalog/*
      // in addition to standard database/table resources.
      // GetUnfiltered* required when Lake Formation enforces fine-grained access.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "glue:GetCatalog",
            "glue:GetDatabase",
            "glue:GetTable",
            "glue:GetTables",
            "glue:GetPartitions",
            "glue:GetConnection",
            "glue:GetUnfilteredTableMetadata",
            "glue:GetUnfilteredPartitionMetadata",
          ],
          resources: [
            `arn:${partitionOf(this)}:glue:${region}:${account}:catalog`,
            `arn:${partitionOf(this)}:glue:${region}:${account}:catalog/*`,
            `arn:${partitionOf(this)}:glue:${region}:${account}:database/*`,
            `arn:${partitionOf(this)}:glue:${region}:${account}:table/*/*`,
            `arn:${partitionOf(this)}:glue:${region}:${account}:connection/${fedCatalogPrefix}*`,
            `arn:${partitionOf(this)}:glue:${region}:${account}:catalog/${fedCatalogPrefix}*`,
            `arn:${partitionOf(this)}:glue:${region}:${account}:database/${fedCatalogPrefix}*/*`,
            `arn:${partitionOf(this)}:glue:${region}:${account}:table/${fedCatalogPrefix}*/*/*`,
          ],
        }),
      );

      // Lake Formation — credential vending for LF-governed (federated) tables.
      // Data permissions (SELECT/DESCRIBE) are granted to this role at federation
      // provision time; this allows the query engine to obtain access.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["lakeformation:GetDataAccess"],
          resources: ["*"],
        }),
      );

      // S3 — Athena federated connector spill bucket. The managed connector
      // writes spill data here; the query engine reads it to assemble results.
      const athenaSpillBucket = this.prefixed(`athena-spill-${this.account}`);
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "s3:GetObject",
            "s3:PutObject",
            "s3:ListBucket",
            "s3:GetBucketLocation",
            "s3:AbortMultipartUpload",
            "s3:ListMultipartUploadParts",
            "s3:DeleteObject",
          ],
          resources: [
            `arn:${partitionOf(this)}:s3:::${athenaSpillBucket}`,
            `arn:${partitionOf(this)}:s3:::${athenaSpillBucket}/*`,
          ],
        }),
      );

      // Athena must never invoke a Lambda for this role.
      //
      // An Athena UDF (`USING EXTERNAL FUNCTION ... LAMBDA '<arn>'`) needs only
      // StartQueryExecution — held above for every user question — plus
      // lambda:InvokeFunction, and serve's SQL is LLM-generated, so the vector is
      // plausibly reachable by prompt injection. No source type is served through a
      // Lambda (federated JDBC uses Glue managed connectors), so every
      // Athena-mediated invoke is denied outright.
      //
      // Conditioned on `aws:CalledVia` so it cannot touch the direct invokes this
      // role makes legitimately (the search proxy Lambda, granted an unconditioned
      // grantInvoke). The key is multi-valued and its order cannot be constrained,
      // hence ForAnyValue. Account-wide and region-wide, not scoped to our name
      // prefix: breadth is the safe direction for a Deny.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "DenyAthenaInvokeOfFunctions",
          effect: iam.Effect.DENY,
          actions: ["lambda:InvokeFunction"],
          resources: [
            `arn:${partitionOf(this)}:lambda:*:${account}:function:*`,
          ],
          conditions: {
            "ForAnyValue:StringEquals": {
              "aws:CalledVia": "athena.amazonaws.com",
            },
          },
        }),
      );

      // Secrets Manager — platform secrets for this deployment prefix (e.g. the
      // memory API key).
      //
      // JDBC source credentials are NOT granted here. They are granted per secret
      // by the federation handler, which writes a resource policy whose StringLike
      // condition matches this namespace as a whole entry in the secret's
      // `<prefix>:namespace` tag. Same-account access is satisfied by EITHER
      // policy, so an identity grant covering those secrets would make that
      // condition unenforceable: `{prefix}-*` matches the platform's own
      // `{prefix}-{env}-datasource-*` credential-secret naming, so the runtime
      // could read any namespace's credential secret directly and the tag
      // condition would never be consulted. Verified against a live account: with
      // this statement unconditioned, a secret tagged for a DIFFERENT namespace was
      // readable.
      //
      // The two mechanisms are kept disjoint by requiring the tag to be ABSENT
      // here: platform secrets are untagged and stay readable by identity, while
      // every namespace-bound credential secret is reachable only through its
      // tag-conditioned resource policy.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          sid: "ReadPlatformSecrets",
          actions: ["secretsmanager:GetSecretValue"],
          resources: [
            `arn:${partitionOf(this)}:secretsmanager:${region}:${account}:secret:${prefix}-*`,
          ],
          conditions: {
            Null: {
              [`secretsmanager:ResourceTag/${namespaceTagKey(this.node)}`]:
                "true",
            },
          },
        }),
      );

      // Grant AgentCore → Lambda proxy invoke
      // TODO(aoss-proxy): remove once the direct path to the domain is confirmed
      aossProxyFn.grantInvoke(runtime.grantPrincipal);

      // ── Direct vector store access for the graphrag retrievers ─────────
      // The hand-rolled vector_search path goes through the proxy Lambda
      // above, but the graphrag retrievers (the `traversal` and
      // `topic-beam-chunk_only` strategies selected via options.retrieverStrategy)
      // open their own SigV4 connection straight to the domain: the same read
      // grant as the search proxy. The network path already exists (AgentCore
      // SG → the vector store's security group, see AossVpceIngress).
      grantVectorIndexAccess(runtime, {
        domainArn: opensearchCollectionArn,
        access: "read",
        indexPatterns: [
          `${opensearchCollectionName}-*`,
          ...GRAPHRAG_INDEX_PATTERNS,
        ],
      });

      // Download tickets live under download-tickets/ in the ontology artifacts
      // bucket. Only the minter (the ontology engine) and the redeemer (the
      // entry) may write there, and a deleted claim marker would make a spent
      // ticket usable again; this runtime's S3 grant above covers the whole
      // bucket, so the prefix is taken out of it explicitly.
      runtime.addToRolePolicy(
        new iam.PolicyStatement({
          effect: iam.Effect.DENY,
          actions: ["s3:PutObject", "s3:DeleteObject"],
          resources: [`${props.ontologyBucketArn}/${DOWNLOAD_TICKET_PREFIX}*`],
        }),
      );

      // ── The entry ─────────────────────────────────────────────────────
      // It forwards /agentcore/serve/ to this runtime: it reads the ARN from
      // SSM and may invoke exactly this runtime and its endpoints.
      if (props.entryRole) {
        registerEntryBackends(this, "EntryBackends", {
          serveRuntimeArn: runtime.agentRuntimeArn,
        });
        grantToEntryRole(this, "EntryInvokeRuntime", props.entryRole, [
          new iam.PolicyStatement({
            actions: ["bedrock-agentcore:InvokeAgentRuntime"],
            resources: [
              runtime.agentRuntimeArn,
              `${runtime.agentRuntimeArn}/*`,
            ],
          }),
        ]);
        // ... and is recorded as a caller, for this runtime's resource policy.
        registerServeCallers(this, "ServeCallersEntry", "entry", [
          props.entryRole.roleArn,
        ]);
      }

      // ── SSM Parameter for auto-discovery ─────────────────────────────
      new ssm.StringParameter(this, "AgentRuntimeArnParam", {
        parameterName: `${ssmPrefix}/serve/runtime-arn`,
        stringValue: runtime.agentRuntimeArn,
        description: "AgentCore Runtime ARN for the Context Manager",
      });
      // The runtime's IAM role ARN — the consumer query principal that the
      // federation provisioner grants Lake Formation SELECT to.
      //
      // ENV-SCOPED, unlike this platform's other role parameters. `ssmPrefix` is
      // `/${prefix}` alone and environments share an account, so an env-less name lets a
      // sibling environment's deploy overwrite this value and the last one wins. This one
      // fails OPEN: the wrong value has the federation provisioner grant a sibling
      // environment's serve role Lake Formation SELECT on this environment's catalogs.
      new ssm.StringParameter(this, "AgentRuntimeRoleArnParam", {
        parameterName: `${ssmPrefix}/${this.envName}/serve/runtime-role-arn`,
        stringValue: runtime.role!.roleArn,
        description:
          "AgentCore Runtime IAM role ARN (consumer query principal)",
      });

      // ── Outputs ──────────────────────────────────────────────────────
      new cdk.CfnOutput(this, "AgentRuntimeArn", {
        value: runtime.agentRuntimeArn,
        description: "AgentCore Runtime ARN",
      });

      new cdk.CfnOutput(this, "AgentRuntimeId", {
        value: runtime.agentRuntimeId,
        description: "AgentCore Runtime ID",
      });
    }

    new cdk.CfnOutput(this, "AgentRuntimeName", {
      value: runtimeName,
      description: "AgentCore Runtime name for the Context Manager",
    });
  }

  /**
   * The runtime's environment, without the variables that hold the serve
   * code's own fallback: the runtime must stay within AgentCore's limit of 50
   * variables.
   */
  private withinRuntimeVariableLimit(
    environment: Record<string, string>,
  ): Record<string, string> {
    const same = (value: string, fallback: string): boolean => {
      if (typeof value !== "string" || cdk.Token.isUnresolved(value)) {
        return false;
      }
      const text = value.trim();
      if (text.toLowerCase() === fallback.toLowerCase()) return true;
      return (
        text !== "" &&
        /^-?\d+(\.\d+)?$/.test(text) &&
        /^-?\d+(\.\d+)?$/.test(fallback) &&
        Number(text) === Number(fallback)
      );
    };
    return Object.fromEntries(
      Object.entries(environment).filter(
        ([name, value]) =>
          !(
            name in SERVE_CODE_DEFAULTS &&
            same(value, SERVE_CODE_DEFAULTS[name])
          ),
      ),
    );
  }
}
