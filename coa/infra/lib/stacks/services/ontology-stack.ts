// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as events from "aws-cdk-lib/aws-events";
import * as targets from "aws-cdk-lib/aws-events-targets";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as servicediscovery from "aws-cdk-lib/aws-servicediscovery";
import * as ssm from "aws-cdk-lib/aws-ssm";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import type { IAlarmActionStrategy } from "cdk-monitoring-constructs/lib/common/alarm/action";
import { Construct } from "constructs";

import { SCLStack } from "../../constructs/scl-stack";
import {
  EntryRole,
  apiIntegrationHandler,
  DOWNLOAD_DELIVERY_ENVIRONMENT,
} from "../entry-wiring";
import {
  grantMetadataStoreRead,
  importMetadataTable,
  metadataStoreEnvironment,
} from "../../constructs/cn/metadata-table";
import { grantVectorIndexAccess } from "../../constructs/cn/opensearch-domain";
import { SclMonitoring } from "../../constructs";
import { fromRoot, Paths } from "../../paths";
import { resolveContext, resolvePreferIpv4BuildArgs } from "../../context";
import { bundlePython } from "../../utils/python-bundling";
import {
  GRAPH_SOURCES_ENV,
  graphSourcesEnabled,
} from "../../utils/graph-sources";
import { grantIdempotencyTable } from "../../utils/idempotency";
import { grantGuardDutyAgentPull } from "../../utils/guardduty-agent";
import { NetworkStack } from "../foundation/network-stack";
import { MODEL_NAME_NOT_CONFIGURED } from "../../constants";
import { resolveDataRetention } from "../../utils/environment-policy";
import {
  metricNamespace,
  metricSearchSchema,
} from "../../utils/metric-namespace";
import { partitionOf } from "../../utils/partition";
import { CUSTOM_RESOURCE_SDK_PROPS } from "../../utils/deployment-switches";
import { imageAssetSource } from "../../utils/image-build-sources";

/** Name (without the `{prefix}-{env}-` prefix) of the ontology API proxy Lambda. */
export const ONTOLOGY_API_PROXY_FUNCTION_NAME = "ontology-api-proxy";

export interface OntologyStackProps extends cdk.StackProps {
  /**
   * The entry's task role: the only caller the integration Lambdas of this
   * stack accept through API Gateway.
   */
  readonly entryRole?: EntryRole;

  readonly network: NetworkStack;
  readonly neptuneClusterArn: string;
  readonly neptuneClusterEndpoint: string;
  readonly ontologyArtifactsBucket: s3.IBucket;
  /**
   * CORS allowed origin for the API proxy Lambda.
   * Production deployments require an explicit origin (e.g. https://app.example.com).
   */
  readonly allowedOrigin: string;

  readonly cpu?: number;
  readonly memoryLimitMiB?: number;
  readonly containerPort?: number;
  readonly desiredCount?: number;
  /** Shared Cloud Map private DNS namespace for service discovery. */
  readonly serviceNamespace: servicediscovery.IPrivateDnsNamespace;
  /**
   * Model IDs, as the model gateway names them, resolved from the SSM deploy
   * config. Omitted → the shared defaults apply.
   */
  readonly bedrockEmbedModelId?: string;
  readonly bedrockEmbedDimensions?: number;
  readonly bedrockInductionLlmModelId?: string;
  readonly bedrockChatModelId?: string;
  readonly bedrockGroundingLlmModelId?: string;
  readonly alarmAction?: IAlarmActionStrategy;
}

/**
 * Service stack: Ontology Engine — induction, catalog, validation, and
 * embedding management for the SemanticContext platform.
 *
 * Deploys the ontology-engine FastAPI service on ECS Fargate with access to:
 *   - Neptune DB (shared) — read/write for catalog projection + Turtle load
 *   - OpenSearch domain (shared) — read/write for lexical embeddings
 *   - DynamoDB (own table) — jobs, proposals, namespace registry
 *   - Model gateway — LLM (RIGOR induction) + embedding
 *   - Metadata table (namespace stack) — read approved catalog metadata
 *
 * Reachable via Cloud Map private DNS (resolvable VPC-wide):
 *   - http://ontology-engine:8001
 */
/** Fargate task sizes: CPU units → smallest and largest memory in MiB. */
const FARGATE_MEMORY_RANGE_MIB: Readonly<Record<number, [number, number]>> = {
  256: [512, 2048],
  512: [1024, 4096],
  1024: [2048, 8192],
  2048: [4096, 16384],
  4096: [8192, 30720],
  8192: [16384, 61440],
  16384: [32768, 122880],
};

/** The ontology engine task's size: props, else context, else 8 vCPU / 32 GiB. */
function resolveFargateTaskSize(
  scope: Construct,
  props: { cpu?: number; memoryLimitMiB?: number },
): { cpu: number; memoryLimitMiB: number } {
  const fromContext = (key: string, envVar: string): number | undefined => {
    const raw: unknown = scope.node.tryGetContext(key);
    const text = raw === undefined || raw === null ? "" : String(raw).trim();
    if (text === "") return undefined;
    if (!/^[1-9]\d*$/.test(text)) {
      throw new Error(
        `${key} (${envVar}) must be a whole number, got "${text}"`,
      );
    }
    return Number(text);
  };
  const cpu =
    props.cpu ??
    fromContext("ontology_task_cpu", "SCL_ONTOLOGY_TASK_CPU") ??
    8192;
  const memoryLimitMiB =
    props.memoryLimitMiB ??
    fromContext("ontology_task_memory_mib", "SCL_ONTOLOGY_TASK_MEMORY_MIB") ??
    32768;
  const range = FARGATE_MEMORY_RANGE_MIB[cpu];
  if (!range) {
    throw new Error(
      `ontology_task_cpu (SCL_ONTOLOGY_TASK_CPU) must be one of ${Object.keys(FARGATE_MEMORY_RANGE_MIB).join(", ")} CPU units, got ${cpu}`,
    );
  }
  if (memoryLimitMiB < range[0] || memoryLimitMiB > range[1]) {
    throw new Error(
      `ontology_task_memory_mib (SCL_ONTOLOGY_TASK_MEMORY_MIB) must be between ${range[0]} and ${range[1]} MiB for ${cpu} CPU units, got ${memoryLimitMiB}`,
    );
  }
  return { cpu, memoryLimitMiB };
}

export class OntologyStack extends SCLStack {
  public readonly cluster: ecs.Cluster;
  public readonly service: ecs.FargateService;
  public readonly table: dynamodb.Table;
  public readonly containerPort: number;

  constructor(scope: Construct, id: string, props: OntologyStackProps) {
    super(scope, id, props);
    this.addComponentTag("ontology-engine");

    const apiProxyHandler = apiIntegrationHandler(
      props.entryRole,
      "coa_ontology.api_proxy_handler.handler",
      "allow",
    );
    const { ssmPrefix } = resolveContext(this.node);
    const vpc = props.network.vpc;
    const ecsSecurityGroup = props.network.ecsSecurityGroup;

    // Model names are resolved once so the container environment and the
    // dashboard ModelId dimensions share the value. They come from the
    // deployment configuration; without it the stack carries a placeholder
    // and is not deployed.
    const embedModelId = props.bedrockEmbedModelId ?? MODEL_NAME_NOT_CONFIGURED;
    const embedDimensions = String(props.bedrockEmbedDimensions ?? 1024);
    const inductionModelId =
      props.bedrockInductionLlmModelId ?? MODEL_NAME_NOT_CONFIGURED;
    const chatModelId = props.bedrockChatModelId ?? MODEL_NAME_NOT_CONFIGURED;
    // Grounding rerank uses the chat model when the configuration names none of its own.
    const groundingModelId = props.bedrockGroundingLlmModelId ?? chatModelId;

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

    // 8 vCPU / 32 GB. Induction + accept (embeds) and async ontology teardown
    // (Neptune DROP + vector index drain) share this single task; 2 vCPU
    // bottlenecked BIRD e2e runs. The 20k-table induction fusion peak (~24-26 GB
    // from 360k column vectors held alongside one transient channel) OOM-killed
    // the task at 16 GB, so bump to 32 GB — 8 vCPU Fargate supports 16-60 GB in
    // 4 GB steps.
    // Task size: 8 vCPU / 32 GiB unless a prop or the context keys
    // ontology_task_cpu / ontology_task_memory_mib (SCL_ONTOLOGY_TASK_CPU,
    // SCL_ONTOLOGY_TASK_MEMORY_MIB) say otherwise. Checked against what Fargate
    // offers, so a wrong pair fails here and not in the middle of a deployment.
    const { cpu, memoryLimitMiB } = resolveFargateTaskSize(this, {
      cpu: props.cpu,
      memoryLimitMiB: props.memoryLimitMiB,
    });
    this.containerPort = props.containerPort ?? 8001;
    const desiredCount = props.desiredCount ?? 1;

    const namespace = props.serviceNamespace;

    // We avoid direct construct prop refs (which create CloudFormation
    // cross-stack exports) and instead read the table names from SSM
    // parameters published by NamespaceStack and SourcesStack.
    const namespacesTableName = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/namespace/namespaces-table-name`,
    );
    // Unified sources table — source of truth for both DATABASE and DOCUMENTS
    // sources. Published by SourcesStack.
    const sourcesTableName = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/sources/sources-table-name`,
    );

    // The catalog is the namespace stack's metadata table, which the engine
    // only reads (docs/cn/interfaces/metadata-store.md §4–§6).
    const metadataTable = importMetadataTable(this, "MetadataStoreTable");

    // DynamoDB Table (single-table PK/SK design)
    const retention = resolveDataRetention(this.node);
    this.table = new dynamodb.Table(this, "OntologyEngineTable", {
      tableName: this.prefixed("ontology-engine"),
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "SK", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.AWS_MANAGED,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
      removalPolicy: retention.removalPolicy,
      deletionProtection: retention.templateDeletionProtection,
    });

    // ECS Cluster
    this.cluster = new ecs.Cluster(this, "OntologyCluster", {
      clusterName: this.prefixed("ontology-cluster"),
      vpc,
    });

    // Task Definition
    const taskDef = new ecs.FargateTaskDefinition(this, "OntologyTaskDef", {
      family: this.prefixed("ontology-engine"),
      cpu,
      memoryLimitMiB,
    });
    grantGuardDutyAgentPull(taskDef);

    const logGroup = new logs.LogGroup(this, "OntologyLogGroup", {
      logGroupName: `/ecs/${this.prefixed("ontology-engine")}`,
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    const imageUri = this.node.tryGetContext("ontology_engine_image_uri") as
      | string
      | undefined;
    const ecrRepositoryArn = this.node.tryGetContext("ecr_repository_arn") as
      | string
      | undefined;
    const ecrRepositoryName = this.node.tryGetContext("ecr_repository_name") as
      | string
      | undefined;

    // String(): context from cdk.json may be a non-string; CLI values always are.
    const oopsEndpoint = String(
      this.node.tryGetContext("oops_endpoint") ?? "",
    ).trim();
    // The scan POSTs the whole serialised ontology, so never over plaintext.
    // URL schemes are case-insensitive (RFC 3986), so HTTPS:// is accepted too.
    if (oopsEndpoint && !/^https:\/\//i.test(oopsEndpoint)) {
      throw new Error(
        `oops_endpoint must be an https:// URL (got "${oopsEndpoint}"): the OoPS! scan sends the serialised ontology to it.`,
      );
    }

    const preferIpv4BuildArgs = resolvePreferIpv4BuildArgs(
      this,
      imageUri && ecrRepositoryArn && ecrRepositoryName
        ? "ontology_engine_image_uri"
        : undefined,
    );
    let containerImage: ecs.ContainerImage;
    if (imageUri && ecrRepositoryArn && ecrRepositoryName) {
      const ecrRepo = cdk.aws_ecr.Repository.fromRepositoryAttributes(
        this,
        "OntologyEcrRepo",
        { repositoryArn: ecrRepositoryArn, repositoryName: ecrRepositoryName },
      );
      containerImage = ecs.ContainerImage.fromEcrRepository(
        ecrRepo,
        imageUri.split(":").pop() || "latest",
      );
    } else {
      containerImage = ecs.ContainerImage.fromAsset(Paths.root, {
        ...imageAssetSource(
          this,
          "ontology-engine",
          "packages/ontology-engine/Dockerfile",
          preferIpv4BuildArgs,
        ),
        platform: cdk.aws_ecr_assets.Platform.LINUX_AMD64,
      });
    }

    taskDef.addContainer("OntologyEngineContainer", {
      containerName: this.prefixed("ontology-engine"),
      image: containerImage,
      environment: {
        NDB_ENDPOINT: `https://${props.neptuneClusterEndpoint}:8182`,
        NDB_IAM_AUTH: "true",
        NDB_REGION: cdk.Aws.REGION,
        OSS_ENDPOINT: opensearchEndpoint,
        OSS_REGION: cdk.Aws.REGION,
        OSS_INDEX: opensearchCollectionName,
        OSS_DIMENSIONS: embedDimensions,
        ONTOLOGY_ARTIFACTS_BUCKET: props.ontologyArtifactsBucket.bucketName,
        DYNAMODB_TABLE: this.table.tableName,
        DYNAMODB_REGION: cdk.Aws.REGION,
        BEDROCK_REGION: cdk.Aws.REGION,
        BEDROCK_EMBED_MODEL_ID: embedModelId,
        BEDROCK_EMBED_DIMENSIONS: embedDimensions,
        LLM_MODEL_ID: inductionModelId,
        // Description generation reads its own variable (main.py) — set it from
        // the same resolved value so it cannot silently stay on a `us.` profile.
        DESCRIPTION_LLM_MODEL_ID: inductionModelId,
        // Shared model client default (constraint inference / nl_generator).
        BEDROCK_CHAT_MODEL_ID: chatModelId,
        // Grounding reranker model (ontology-engine). Defaults to the chat
        // (Haiku-class) model; override via bedrockGroundingLlmModelId.
        GROUNDING_LLM_MODEL_ID: groundingModelId,
        LLM_REGION: cdk.Aws.REGION,
        // The model provider variables and the gateway.
        ...this.modelProvider.environment,
        // Download links as one-time tickets the entry redeems.
        ...DOWNLOAD_DELIVERY_ENVIRONMENT,
        CATALOG_SOURCE: "smus",
        NAMESPACES_TABLE: namespacesTableName,
        DATASOURCES_TABLE: sourcesTableName,
        SOURCES_TABLE: sourcesTableName,
        ...metadataStoreEnvironment(metadataTable),
        SOURCES_API_FN_NAME: `${this.prefixed("sources-api")}`,
        INDUCE_OUTPUT_DIR: "/tmp/induce",
        PORT: String(this.containerPort),
        // Optional OoPS! pitfall scan (Tier-3 validation). It sends the
        // serialised ontology to this endpoint, so it is opt-in: absent context
        // leaves the variable unset and the validator makes no request.
        ...(oopsEndpoint && { OOPS_ENDPOINT: oopsEndpoint }),
        // Ontology import binds classes to RDF_SPARQL graph sources only with
        // `-c graph_sources=on`; absent means off.
        ...(graphSourcesEnabled(this.node) && { [GRAPH_SOURCES_ENV]: "true" }),
      },
      portMappings: [
        {
          containerPort: this.containerPort,
          protocol: ecs.Protocol.TCP,
        },
      ],
      logging: ecs.LogDrivers.awsLogs({
        streamPrefix: "ontology-engine",
        logGroup,
      }),
      healthCheck: {
        command: [
          "CMD-SHELL",
          `curl -sf http://localhost:${this.containerPort}/health || exit 1`,
        ],
        interval: cdk.Duration.seconds(30),
        timeout: cdk.Duration.seconds(10),
        retries: 5,
        // 90s gives FastAPI module-load (Neptune/OSS/model client
        // construction) time to settle before the first probe is counted
        // against the failure budget.
        startPeriod: cdk.Duration.seconds(90),
      },
    });

    // IAM Permissions

    // Neptune DB — read/write/delete for SPARQL queries + Graph Store Protocol
    taskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: [
          "neptune-db:ReadDataViaQuery",
          "neptune-db:WriteDataViaQuery",
          "neptune-db:DeleteDataViaQuery",
          "neptune-db:GetQueryStatus",
          "neptune-db:CancelQuery",
        ],
        // neptuneClusterArn already includes the ``/*`` suffix from
        // storage-stack.ts:formatArn (cluster-id/*). Do NOT append another.
        resources: [props.neptuneClusterArn],
      }),
    );

    // Vector store access: HTTP methods on the role's own index patterns
    // (docs/cn/interfaces/vector-store.md §4). Read-write on the namespace
    // indexes; read on the namespace's chunk index, which the document bridge
    // searches.
    grantVectorIndexAccess(taskDef.taskRole, {
      domainArn: opensearchCollectionArn,
      access: "readWrite",
      indexPatterns: [`${opensearchCollectionName}-*`],
    });
    grantVectorIndexAccess(taskDef.taskRole, {
      domainArn: opensearchCollectionArn,
      access: "read",
      indexPatterns: ["chunk_*"],
    });

    // DynamoDB — full access to own table
    this.table.grantReadWriteData(taskDef.taskRole);

    // S3 — read/write ontology artifacts (Turtle, R2RML) for accepted proposals
    props.ontologyArtifactsBucket.grantReadWrite(taskDef.taskRole);

    // DynamoDB — read access to the namespaces table so the catalog reader
    // can look up the namespace's project id.
    const nsTable = dynamodb.Table.fromTableName(
      this,
      "NamespacesTable",
      namespacesTableName,
    );
    nsTable.grantReadData(taskDef.taskRole);

    // DynamoDB — read access to the unified sources table so the catalog
    // reader can verify a sourceId is registered before fetching catalog
    // assets. Replaces the legacy datasourcesTable lookup that only knew
    // about JDBC sources.
    const srcTable = dynamodb.Table.fromTableName(
      this,
      "SourcesTable",
      sourcesTableName,
    );
    srcTable.grantReadData(taskDef.taskRole);

    const region = cdk.Aws.REGION;
    const account = cdk.Aws.ACCOUNT_ID;
    // Model gateway — read its key (LLM + embeddings).
    this.modelProvider.grantKeyRead(taskDef.taskRole);

    // Catalog — read the metadata table.
    grantMetadataStoreRead(metadataTable, taskDef.taskRole);

    // Sources Lambda — invoke for catalog column fetching during induction
    taskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["lambda:InvokeFunction"],
        resources: [
          `arn:${partitionOf(this)}:lambda:${region}:${account}:function:${this.prefixed("sources-api")}`,
        ],
      }),
    );

    // EventBridge — emit ontology.published events for VKG reload
    taskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["events:PutEvents"],
        resources: [
          `arn:${partitionOf(this)}:events:${region}:${account}:event-bus/default`,
        ],
      }),
    );

    // CloudWatch — publish custom induction metrics (rerank latency, token
    // usage, per-job cost) under the deployment's Ontology namespace
    // (lib/utils/metric-namespace.ts).
    // PutMetricData exposes no resource-level ARN, so least-privilege is
    // enforced with the ``cloudwatch:namespace`` condition key instead.
    taskDef.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["cloudwatch:PutMetricData"],
        resources: ["*"],
        conditions: {
          StringEquals: {
            "cloudwatch:namespace": metricNamespace(this.node, "Ontology"),
          },
        },
      }),
    );

    // Fargate Service with Cloud Map service discovery
    // Uses ``cloudMapOptions`` (not ``serviceConnectConfiguration``) so the
    // task IPs are published as real Route 53 A records under
    // ontology-engine.<namespace>.local. Service Connect's namespace DNS is
    // only resolvable from inside another ECS task (via the Envoy sidecar),
    // which would block the api-proxy Lambda from reaching this service.
    this.service = new ecs.FargateService(this, "OntologyService", {
      serviceName: this.prefixed("ontology-engine"),
      cluster: this.cluster,
      taskDefinition: taskDef,
      desiredCount,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [ecsSecurityGroup],
      assignPublicIp: false,
      cloudMapOptions: {
        cloudMapNamespace: namespace,
        name: "ontology-engine",
        dnsRecordType: servicediscovery.DnsRecordType.A,
        dnsTtl: cdk.Duration.seconds(10),
      },
      circuitBreaker: { rollback: true },
      minHealthyPercent: 100,
      maxHealthyPercent: 200,
    });

    ecsSecurityGroup.addIngressRule(
      props.network.lambdaSecurityGroup,
      ec2.Port.tcp(this.containerPort),
      "Allow ontology-engine API from api-proxy Lambda",
    );

    // OE monitoring (cdk-monitoring-constructs)
    new SclMonitoring(this, "Monitoring", {
      alarmNamePrefix: this.prefixed("ontology"),
      alarmAction: props.alarmAction,
    })
      .monitorFargateService(this.service)
      .monitorTable(this.table);

    // Out-of-process OOM observability: a SIGKILL runs neither `except` nor `finally`, so the
    // app's terminal PutMetricData never fires; an EventBridge rule and a memory alarm cover it.

    // (b) Memory alarm at 85% Maximum, 1 period. 85 < the facade's 90% (which
    // sampled 81% and never breached); Maximum (not the facade's Average)
    // catches the ramp. Wired to props.alarmAction like the facade alarms.
    const memoryAlarm = new cloudwatch.Alarm(
      this,
      "MemoryUtilizationHighAlarm",
      {
        alarmName: this.prefixed("ontology-memory-high"),
        alarmDescription:
          "Ontology induction task memory >= 85% — pre-OOM ramp; the 32GB task exit-137'd once at 100%",
        metric: this.service.metricMemoryUtilization({
          period: cdk.Duration.minutes(1),
          statistic: "Maximum",
        }),
        threshold: 85,
        evaluationPeriods: 1,
        comparisonOperator:
          cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      },
    );
    props.alarmAction?.addAlarmActions({
      alarm: memoryAlarm,
      action: props.alarmAction,
    });

    // This deployment's namespace for the engine's custom metrics; the task
    // publishes to the same one (lib/utils/metric-namespace.ts).
    const inductionNamespace = metricNamespace(this.node, "Ontology");

    // (a) EventBridge rule on ECS OOM. The exit-137/OutOfMemory label lives only
    // in the ECS Task State Change event, so route it to a durable metric.
    // rule → Logs log group + metric filter emitting InductionTaskOOMKilled (Ontology namespace) → alarm;
    // the log group also keeps the raw stop events for post-mortems.
    const oomLogGroup = new logs.LogGroup(this, "OomEventLogGroup", {
      logGroupName: `/aws/events/${this.prefixed("ontology-oom")}`,
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    new events.Rule(this, "OntologyTaskOomRule", {
      ruleName: this.prefixed("ontology-oom"),
      description:
        "Ontology induction ECS task stopped by OOM (OutOfMemory reason, or an essential container that exited 137)",
      eventPattern: {
        source: ["aws.ecs"],
        detailType: ["ECS Task State Change"],
        detail: {
          clusterArn: [this.cluster.clusterArn],
          lastStatus: ["STOPPED"],
          // Exit 137 alone is any SIGKILL, including ECS killing a task that
          // outlived its stop timeout during a deploy (stopCode
          // ServiceSchedulerInitiated). Count it only when the essential
          // container died on its own; an OOM during a stop still matches on
          // its OutOfMemory reason.
          $or: [
            { stoppedReason: [{ wildcard: "*OutOfMemory*" }] },
            { containers: { reason: [{ wildcard: "*OutOfMemory*" }] } },
            {
              stopCode: ["EssentialContainerExited"],
              containers: { exitCode: [137] },
            },
          ],
        },
      },
      targets: [
        // The target's resource-policy custom resource, like COA's own, does
        // no run-time SDK install.
        new targets.CloudWatchLogGroup(oomLogGroup, CUSTOM_RESOURCE_SDK_PROPS),
      ],
    });

    // Metric filter — every event delivered to the log group is an OOM stop
    // (the rule already filtered), so match all events and emit a count of 1.
    new logs.MetricFilter(this, "OomEventMetricFilter", {
      logGroup: oomLogGroup,
      filterPattern: logs.FilterPattern.allEvents(),
      metricNamespace: inductionNamespace,
      metricName: "InductionTaskOOMKilled",
      metricValue: "1",
      defaultValue: 0,
    });

    const oomAlarm = new cloudwatch.Alarm(this, "InductionTaskOomKilledAlarm", {
      alarmName: this.prefixed("ontology-oom-killed"),
      alarmDescription:
        "An ontology induction ECS task was OOM-killed (exit 137) — right-size memory or shard the workload",
      metric: new cloudwatch.Metric({
        namespace: inductionNamespace,
        metricName: "InductionTaskOOMKilled",
        statistic: "Sum",
        period: cdk.Duration.minutes(5),
      }),
      threshold: 1,
      evaluationPeriods: 1,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    props.alarmAction?.addAlarmActions({
      alarm: oomAlarm,
      action: props.alarmAction,
    });

    // CloudWatch Dashboard — Induction Performance, Load & Cost. The container emits all
    // custom metrics under the Ontology namespace via PutMetricData (EMF is not extracted on this task).
    // NamespaceId is unbounded (ephemeral load-test namespaces), so custom-metric widgets use
    // SEARCH() MathExpressions; `usingMetrics` is intentionally empty for them.
    const defaultPeriod = cdk.Duration.minutes(5);
    const metricRegion = cdk.Aws.REGION;

    /** A SEARCH-based series across all NamespaceId dimensions for one metric. */
    const inductionSearch = (
      metricName: string,
      stat: string,
      label: string,
    ): cloudwatch.MathExpression =>
      new cloudwatch.MathExpression({
        expression: `SEARCH('${metricSearchSchema(inductionNamespace, "NamespaceId")} MetricName="${metricName}"', '${stat}', ${defaultPeriod.toSeconds()})`,
        label,
        usingMetrics: {},
        period: defaultPeriod,
        searchRegion: metricRegion,
      });

    /**
     * Same as `inductionSearch` but converts the `*DurationMs` value to MINUTES
     * for readability (a 60-min induce would otherwise read as 3,600,000 ms).
     * CloudWatch metric math broadcasts scalar division over the SEARCH array,
     * so appending `/60000` to the expression is valid. Display-only — emitted
     * metrics stay in milliseconds.
     */
    const inductionSearchMinutes = (
      metricName: string,
      stat: string,
      label: string,
    ): cloudwatch.MathExpression =>
      new cloudwatch.MathExpression({
        expression: `SEARCH('${metricSearchSchema(inductionNamespace, "NamespaceId")} MetricName="${metricName}"', '${stat}', ${defaultPeriod.toSeconds()})/60000`,
        label,
        usingMetrics: {},
        period: defaultPeriod,
        searchRegion: metricRegion,
      });

    /**
     * A SEARCH collapsed to a SINGLE series via SUM(), for use as a scalar
     * operand inside another MathExpression. Raw SEARCH() returns an ARRAY of
     * time series (one per NamespaceId), which cannot be combined with
     * arithmetic operators across two arrays — SUM() collapses each to one
     * series first.
     */
    const inductionSearchSum = (
      metricName: string,
      label: string,
    ): cloudwatch.MathExpression =>
      new cloudwatch.MathExpression({
        expression: `SUM(SEARCH('${metricSearchSchema(inductionNamespace, "NamespaceId")} MetricName="${metricName}"', 'Sum', ${defaultPeriod.toSeconds()}))`,
        label,
        usingMetrics: {},
        period: defaultPeriod,
        searchRegion: metricRegion,
      });

    /** AWS/Bedrock per-model metric (Invocations / InvocationThrottles / tokens). */
    const bedrockModelMetric = (
      metricName: string,
      modelId: string,
    ): cloudwatch.Metric =>
      new cloudwatch.Metric({
        namespace: "AWS/Bedrock",
        metricName,
        dimensionsMap: { ModelId: modelId },
        statistic: "Sum",
        period: defaultPeriod,
        region: metricRegion,
        label: `${modelId} ${metricName}`,
      });

    // Three DISTINCT Bedrock invokers feed these widgets, each priced on its
    // own tier — never overload one slot across two models, or a token series
    // gets double-counted / mispriced (grounding is Haiku-class, induction is
    // Sonnet-class). Grounding defaults to the chat model, so its term/series
    // is only emitted when it actually differs — otherwise the default deploy
    // would plot and charge the same Haiku series twice.
    const sonnetModelId = inductionModelId; // induction + description generation (Sonnet-priced)
    const haikuModelId = chatModelId; // enrichment / doc-ingestion invoker (Haiku-priced)
    const groundingDistinct = groundingModelId !== chatModelId;

    // ponytail: Hardcoded us-west-2 on-demand list prices (USD per 1K tokens) as of
    // 2026-07-21 — CloudWatch math cannot look prices up, so these MUST be updated by
    // hand if AWS Bedrock pricing changes. The Sonnet >200K-context tier ($6/$22.50
    // per 1M) is intentionally NOT modeled: induction prompts are per-table and small,
    // so only the base tier applies.
    const sonnetInputPer1K = 0.003;
    const sonnetOutputPer1K = 0.015;
    const haikuInputPer1K = 0.001;
    const haikuOutputPer1K = 0.005;
    const embedInputPer1K = 0.00012;

    const dashboard = new cloudwatch.Dashboard(this, "InductionDashboard", {
      dashboardName: this.prefixed("ontology-induction"),
      defaultInterval: cdk.Duration.days(1),
    });

    dashboard.addWidgets(
      new cloudwatch.TextWidget({
        markdown: [
          "# Ontology Induction — Performance, Load & Cost",
          "",
          `Metrics are emitted per **NamespaceId** under the \`${inductionNamespace}\` namespace via PutMetricData.`,
          "Induction widgets use CloudWatch SEARCH() so ephemeral load-test namespaces appear automatically.",
          "Duration widgets show p50/p90 across jobs (single-value-per-job datums).",
        ].join("\n"),
        width: 24,
        height: 3,
      }),
    );

    dashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Stage durations (Average, min)",
        left: [
          inductionSearchMinutes(
            "FetchMetadataDurationMs",
            "Average",
            "FetchMetadata",
          ),
          inductionSearchMinutes(
            "GroundingLoadDurationMs",
            "Average",
            "GroundingLoad",
          ),
          inductionSearchMinutes("InduceDurationMs", "Average", "Induce"),
          inductionSearchMinutes("StoreDurationMs", "Average", "Store"),
          inductionSearchMinutes(
            "InductionJobDurationMs",
            "Average",
            "JobWallclock",
          ),
        ],
        leftYAxis: { label: "min", showUnits: false },
        width: 12,
        height: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "Stage durations (p90, min)",
        left: [
          inductionSearchMinutes(
            "FetchMetadataDurationMs",
            "p90",
            "FetchMetadata p90",
          ),
          inductionSearchMinutes(
            "GroundingLoadDurationMs",
            "p90",
            "GroundingLoad p90",
          ),
          inductionSearchMinutes("InduceDurationMs", "p90", "Induce p90"),
          inductionSearchMinutes("StoreDurationMs", "p90", "Store p90"),
        ],
        leftYAxis: { label: "min", showUnits: false },
        width: 12,
        height: 6,
      }),
    );

    dashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Job wallclock (p50 / p90, min)",
        left: [
          inductionSearchMinutes(
            "InductionJobDurationMs",
            "p50",
            "JobWallclock p50",
          ),
          inductionSearchMinutes(
            "InductionJobDurationMs",
            "p90",
            "JobWallclock p90",
          ),
          inductionSearchMinutes("InduceDurationMs", "p50", "Induce p50"),
          inductionSearchMinutes("InduceDurationMs", "p90", "Induce p90"),
        ],
        leftYAxis: { label: "min", showUnits: false },
        width: 12,
        height: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "Throughput / volume (Sum)",
        left: [
          inductionSearch("TablesProcessed", "Sum", "Tables"),
          inductionSearch("ColumnsProcessed", "Sum", "Columns"),
          inductionSearch("GroundedClassesMatched", "Sum", "Grounded"),
          inductionSearch("NovelClassesCreated", "Sum", "Novel"),
        ],
        leftYAxis: { label: "count", showUnits: false },
        width: 12,
        height: 6,
      }),
    );

    dashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Grounding quality",
        left: [
          inductionSearch("GroundedClassesMatched", "Sum", "Grounded"),
          inductionSearch("NovelClassesCreated", "Sum", "Novel"),
        ],
        right: [
          new cloudwatch.MathExpression({
            // novel rate = novel / (grounded + novel)
            expression: "novel / (grounded + novel)",
            label: "Novel rate",
            usingMetrics: {
              grounded: inductionSearchSum(
                "GroundedClassesMatched",
                "grounded",
              ),
              novel: inductionSearchSum("NovelClassesCreated", "novel"),
            },
            period: defaultPeriod,
          }),
        ],
        leftYAxis: { label: "count", showUnits: false },
        rightYAxis: { label: "rate", min: 0, max: 1, showUnits: false },
        width: 12,
        height: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "Bedrock rerank",
        left: [
          // The emitter publishes RerankInvocations (Sum) and RerankLatencyMs as a StatisticSet
          // (Average + Maximum), and no rerank-errors metric, so no errors series here.
          inductionSearch("RerankInvocations", "Sum", "Invocations"),
        ],
        right: [
          inductionSearch("RerankLatencyMs", "Average", "Latency avg (ms)"),
          inductionSearch("RerankLatencyMs", "Maximum", "Latency max (ms)"),
        ],
        leftYAxis: { label: "count", showUnits: false },
        rightYAxis: { label: "ms", showUnits: false },
        width: 12,
        height: 6,
      }),
    );

    dashboard.addWidgets(
      new cloudwatch.GraphWidget({
        title: "Bedrock cost (USD)",
        left: [inductionSearch("InductionJobCostUsd", "Sum", "Job cost (Sum)")],
        right: [
          new cloudwatch.MathExpression({
            expression: `SEARCH('${metricSearchSchema(inductionNamespace, "NamespaceId", "Stage")} MetricName="BedrockInputTokens"', 'Sum', ${defaultPeriod.toSeconds()})`,
            label: "BedrockInputTokens by Stage",
            usingMetrics: {},
            period: defaultPeriod,
            searchRegion: metricRegion,
          }),
          new cloudwatch.MathExpression({
            expression: `SEARCH('${metricSearchSchema(inductionNamespace, "NamespaceId", "Stage")} MetricName="BedrockOutputTokens"', 'Sum', ${defaultPeriod.toSeconds()})`,
            label: "BedrockOutputTokens by Stage",
            usingMetrics: {},
            period: defaultPeriod,
            searchRegion: metricRegion,
          }),
        ],
        leftYAxis: { label: "USD", showUnits: false },
        rightYAxis: { label: "tokens", showUnits: false },
        width: 12,
        height: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "AWS/Bedrock per-model",
        left: [
          bedrockModelMetric("Invocations", sonnetModelId),
          bedrockModelMetric("Invocations", haikuModelId),
          ...(groundingDistinct
            ? [bedrockModelMetric("Invocations", groundingModelId)]
            : []),
          bedrockModelMetric("Invocations", embedModelId),
        ],
        right: [
          bedrockModelMetric("InvocationThrottles", sonnetModelId),
          bedrockModelMetric("InvocationThrottles", haikuModelId),
          ...(groundingDistinct
            ? [bedrockModelMetric("InvocationThrottles", groundingModelId)]
            : []),
          bedrockModelMetric("InvocationThrottles", embedModelId),
        ],
        leftYAxis: { label: "invocations", showUnits: false },
        rightYAxis: { label: "throttles", showUnits: false },
        width: 12,
        height: 6,
      }),
    );

    dashboard.addWidgets(
      new cloudwatch.SingleValueWidget({
        title: "Estimated run cost from AWS/Bedrock tokens (USD)",
        metrics: [
          new cloudwatch.MathExpression({
            // Total Bedrock spend: tokens are counts, so divide each term by 1000.
            // si/so = induction (Sonnet), hi/ho = chat/enrichment (Haiku),
            // ei = embed (input-only). gi/go = grounding (Haiku), added only
            // when the grounding model differs from the chat model — otherwise
            // its tokens are already the hi/ho series and would be double-charged.
            // Cohere embed is input-only (no output term).
            expression: [
              `si*${sonnetInputPer1K}/1000 + so*${sonnetOutputPer1K}/1000`,
              `hi*${haikuInputPer1K}/1000 + ho*${haikuOutputPer1K}/1000`,
              ...(groundingDistinct
                ? [`gi*${haikuInputPer1K}/1000 + go*${haikuOutputPer1K}/1000`]
                : []),
              `ei*${embedInputPer1K}/1000`,
            ].join(" + "),
            label: "Est. cost (USD)",
            usingMetrics: {
              si: bedrockModelMetric("InputTokenCount", sonnetModelId),
              so: bedrockModelMetric("OutputTokenCount", sonnetModelId),
              hi: bedrockModelMetric("InputTokenCount", haikuModelId),
              ho: bedrockModelMetric("OutputTokenCount", haikuModelId),
              ...(groundingDistinct
                ? {
                    gi: bedrockModelMetric("InputTokenCount", groundingModelId),
                    go: bedrockModelMetric(
                      "OutputTokenCount",
                      groundingModelId,
                    ),
                  }
                : {}),
              ei: bedrockModelMetric("InputTokenCount", embedModelId),
            },
            period: defaultPeriod,
          }),
        ],
        // Sum spans the whole selected time range, so this reads as the cost of the run in view.
        setPeriodToTimeRange: true,
        width: 12,
        height: 6,
      }),
      new cloudwatch.GraphWidget({
        title: "ECS service utilization (%)",
        left: [
          this.service.metricCpuUtilization({
            period: defaultPeriod,
            label: "CPU",
          }),
          this.service.metricMemoryUtilization({
            period: defaultPeriod,
            label: "Memory",
          }),
        ],
        leftYAxis: { label: "%", min: 0, max: 100, showUnits: false },
        width: 12,
        height: 6,
      }),
    );

    dashboard.addWidgets(
      new cloudwatch.SingleValueWidget({
        title: "Errors & throttles (Sum)",
        metrics: [
          inductionSearch("InductionJobErrors", "Sum", "Job errors"),
          bedrockModelMetric("InvocationThrottles", sonnetModelId),
          bedrockModelMetric("InvocationThrottles", haikuModelId),
          ...(groundingDistinct
            ? [bedrockModelMetric("InvocationThrottles", groundingModelId)]
            : []),
          bedrockModelMetric("InvocationThrottles", embedModelId),
        ],
        width: 24,
        height: 6,
      }),
    );

    // SSM Parameters
    new ssm.StringParameter(this, "SsmOntologyClusterArn", {
      parameterName: `${ssmPrefix}/ontology-engine/cluster-arn`,
      stringValue: this.cluster.clusterArn,
    });

    new ssm.StringParameter(this, "SsmOntologyServiceName", {
      parameterName: `${ssmPrefix}/ontology-engine/service-name`,
      stringValue: this.service.serviceName,
    });

    // Republishing the Cloud Map namespace ARN keeps the network-stack export: the deployed
    // ontology stack still imports it, and CFN refuses to drop an imported export.
    new ssm.StringParameter(this, "SsmServiceNamespaceArn", {
      parameterName: `${ssmPrefix}/ontology-engine/service-namespace-arn`,
      stringValue: namespace.namespaceArn,
      description:
        "Cloud Map private DNS namespace ARN (consumed by ontology services)",
    });

    new ssm.StringParameter(this, "SsmOntologyEndpoint", {
      parameterName: `${ssmPrefix}/ontology-engine/endpoint`,
      stringValue: `http://ontology-engine.${namespace.namespaceName}:${this.containerPort}`,
    });

    new ssm.StringParameter(this, "SsmOntologyTableName", {
      parameterName: `${ssmPrefix}/ontology-engine/dynamodb-table`,
      stringValue: this.table.tableName,
    });

    // API Proxy Lambda (forwards API Gateway → ECS via Cloud Map DNS)
    const apiProxyFn = new lambda.Function(this, "ApiProxyFn", {
      functionName: this.prefixed(ONTOLOGY_API_PROXY_FUNCTION_NAME),
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: apiProxyHandler.handler,
      // Merges libs/common/src into the asset root so
      // `coa_common` (used for resolve_region) is importable.
      // Its runtime deps (structlog, pydantic-settings, etc. — see
      // libs/common/pyproject.toml) are listed in the requirements file next
      // to the handler's lock, since the Lambda has no package of its own.
      code: bundlePython({
        srcDirs: [Paths.ontologyEngineSrc, Paths.commonLib],
        requirementsFile: fromRoot(
          "packages/ontology-engine/lambda/api-proxy/requirements.lock.txt",
        ),
      }),
      timeout: cdk.Duration.seconds(60),
      memorySize: 256,
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [props.network.lambdaSecurityGroup],
      environment: {
        // API authentication through the entry.
        ...apiProxyHandler.environment,
        // Use the FQDN under the Cloud Map private DNS namespace. The short
        // name ``ontology-engine`` only resolves from inside ECS tasks
        // (which inject the namespace as a search domain); Lambda's
        // resolver requires the fully-qualified name.
        ONTOLOGY_ENGINE_ENDPOINT: `http://ontology-engine.${namespace.namespaceName}:${this.containerPort}`,
        SOURCES_TABLE: sourcesTableName,
        NEPTUNE_ENDPOINT: props.neptuneClusterEndpoint,
        OPENSEARCH_ENDPOINT: opensearchEndpoint,
        ALLOWED_ORIGIN: props.allowedOrigin,
      },
    });
    // StartInduction is retry-safe with a clientToken; the proxy (not the ECS
    // service) enforces it because only it sees the caller identity.
    grantIdempotencyTable(this, apiProxyFn);
    // System-health check describes only the sources table (SOURCES_TABLE).
    apiProxyFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "HealthCheckDescribeSourcesTable",
        actions: ["dynamodb:DescribeTable"],
        resources: [srcTable.tableArn],
      }),
    );
    apiProxyFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["neptune-db:ReadDataViaQuery", "neptune-db:GetQueryStatus"],
        resources: [props.neptuneClusterArn],
      }),
    );
    // System health: GET /_cluster/health only.
    grantVectorIndexAccess(apiProxyFn, {
      domainArn: opensearchCollectionArn,
      access: "health",
    });

    new ssm.StringParameter(this, "SsmOntologyApiFnArn", {
      parameterName: `${ssmPrefix}/ontology-engine/api-fn-arn`,
      stringValue: apiProxyFn.functionArn,
    });

    // Outputs
    new cdk.CfnOutput(this, "OntologyServiceEndpoint", {
      value: `http://ontology-engine.${namespace.namespaceName}:${this.containerPort}`,
      description: "Ontology Engine internal endpoint via Cloud Map DNS",
    });

    new cdk.CfnOutput(this, "OntologyTableName", {
      value: this.table.tableName,
      description: "Ontology Engine DynamoDB table name",
    });
  }
}
