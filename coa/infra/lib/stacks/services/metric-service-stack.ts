// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/**
 * Metric Service Stack — Lambda handlers for metric CRUD operations.
 *
 * Provisions:
 * - Metric API Lambda (combined handler for create/get/list/update/delete)
 * - IAM permissions for Neptune, OpenSearch, EventBridge, the model gateway key
 * - SSM parameter publishing the Lambda ARN for the API stack
 */
import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as lambdaEventSources from "aws-cdk-lib/aws-lambda-event-sources";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as sqs from "aws-cdk-lib/aws-sqs";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { Construct } from "constructs";
import { SCLStack } from "../../constructs/scl-stack";
import {
  grantMetadataStoreRead,
  importMetadataTable,
  metadataStoreEnvironment,
} from "../../constructs/cn/metadata-table";
import { grantVectorIndexAccess } from "../../constructs/cn/opensearch-domain";
import { AccessLogsBucket, SclMonitoring } from "../../constructs";
import { Paths, fromRoot } from "../../paths";
import type { IAlarmActionStrategy } from "cdk-monitoring-constructs/lib/common/alarm/action";
import { resolveContext } from "../../context";
import {
  DEFAULT_EVENT_BUS_NAME,
  MODEL_NAME_NOT_CONFIGURED,
  DEFAULT_GRAPH_URI_BASE,
} from "../../constants";
import { bundlePython } from "../../utils/python-bundling";
import { requireUploadOrigin } from "../../utils/upload-origin";
import { watchUploads } from "../../utils/upload-watch";
import { grantIdempotencyTable } from "../../utils/idempotency";
import {
  bucketRetention,
  resolveDataRetention,
} from "../../utils/environment-policy";
import { partitionOf } from "../../utils/partition";
import {
  entryDownloadStoreStatements,
  registerEntryBackends,
} from "../../constructs/cn/entry";
import {
  EntryRole,
  addDownloadTicketLifecycle,
  apiIntegrationHandler,
  DOWNLOAD_TICKET_PREFIX,
  DOWNLOAD_DELIVERY_ENVIRONMENT,
  grantToEntryRole,
} from "../entry-wiring";

/** Name (without the `{prefix}-{env}-` prefix) of the metric API Lambda. */
export const METRIC_API_FUNCTION_NAME = "metric-api";

export interface MetricServiceStackProps extends cdk.StackProps {
  /**
   * The entry's task role: the only caller the integration Lambdas of this
   * stack accept through API Gateway.
   */
  readonly entryRole?: EntryRole;

  /** VPC for Lambda placement. */
  readonly vpc: ec2.IVpc;

  /** Shared Lambda security group (from network stack). */
  readonly lambdaSecurityGroup: ec2.ISecurityGroup;

  /** Security group of the OpenSearch domain — needs ingress rule for Lambda access. */
  readonly aossSecurityGroup: ec2.ISecurityGroup;

  /** Neptune cluster writer endpoint (host only, no protocol/port). */
  readonly neptuneEndpoint: string;

  /** Neptune cluster ARN for IAM scoping. */
  readonly neptuneClusterArn: string;

  /** EventBridge bus name for metric lifecycle events. */
  readonly eventBusName?: string;

  /** Embedding model, by its name at the model gateway. */
  readonly bedrockModelId?: string;

  /** Vector dimension of the deployment's embeddings (default 1024). */
  readonly embedDimensions?: number;

  /**
   * The one origin whose pages upload to the OSI bucket and call the API
   * ("https://app.example.com"). Required, no default and no wildcard
   * (`requireUploadOrigin`).
   */
  readonly allowedOrigin: string;

  /** OE alarm action strategy (optional, for monitoring alarms). */
  readonly alarmAction?: IAlarmActionStrategy;
}

export class MetricServiceStack extends SCLStack {
  public readonly metricApiFn: lambda.Function;

  constructor(scope: Construct, id: string, props: MetricServiceStackProps) {
    super(scope, id, props);

    const allowedOrigin = requireUploadOrigin(
      props.allowedOrigin,
      "MetricServiceStack",
    );
    const { ssmPrefix } = resolveContext(this.node);
    const eventBusName = props.eventBusName ?? DEFAULT_EVENT_BUS_NAME;
    const bedrockModelId = props.bedrockModelId ?? MODEL_NAME_NOT_CONFIGURED;
    const metricApiHandler = apiIntegrationHandler(
      props.entryRole,
      "coa_metrics.api.metric_api_handler.handler",
      "allow",
    );
    // The model provider variables and the gateway, and the deployment's one
    // embedding dimension (model-provider.md §3).
    const modelEnvironment: Record<string, string> = {
      ...this.modelProvider.environment,
      BEDROCK_EMBED_DIMENSIONS: String(props.embedDimensions ?? 1024),
    };

    // ── OpenSearch config via SSM ──────────────────────────────────────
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

    // ── Catalog access (metric validation Checks 2-5) ──────────────
    // Resolved via SSM dynamic refs to avoid direct stack dependencies.
    // Same pattern as OntologyStack (ontology-stack.ts).
    const sourcesTableName = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/sources/sources-table-name`,
    );
    const namespacesTableName = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/namespace/namespaces-table-name`,
    );
    // The namespace stack's metadata table, read-only
    // (docs/cn/interfaces/metadata-store.md §4–§6).
    const metadataTable = importMetadataTable(this, "MetadataStoreTable");
    /** The catalog variables of a unit. */
    const catalogEnvironment: Record<string, string> =
      metadataStoreEnvironment(metadataTable);

    // ── Lambda code bundle ─────────────────────────────────────────
    const lambdaCode = bundlePython({
      srcDirs: [
        fromRoot("packages/metric-service/src"),
        Paths.commonLib,
        Paths.smithyGeneratedControlPlanePythonServer,
      ],
      requirementsFile: fromRoot(
        "packages/metric-service/requirements.lock.txt",
      ),
    });

    // ── S3 Bucket — OSI import/export staging ────────────────────────
    const osiAccessLogs = new AccessLogsBucket(this, "OsiAccessLogs", {
      nameSuffix: "metric-logs",
    });
    const osiBucket = new s3.Bucket(this, "OsiBucket", {
      bucketName: cdk.Lazy.string({
        produce: () => `${this.prefixed("metric-osi")}-${this.account}`,
      }),
      versioned: true,
      encryption: s3.BucketEncryption.S3_MANAGED,
      serverAccessLogsBucket: osiAccessLogs.bucket,
      serverAccessLogsPrefix: "metric-osi/",
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      ...bucketRetention(this.node),
      cors: [
        {
          allowedOrigins: [allowedOrigin],
          allowedMethods: [s3.HttpMethods.PUT, s3.HttpMethods.GET],
          allowedHeaders: ["Content-Type"],
          maxAge: 3600,
        },
      ],
      lifecycleRules: [
        {
          // Keep pinned sources and checkpoints beyond the 4-day source queue
          // and 14-day DLQ recovery windows.
          expiration: cdk.Duration.days(30),
          noncurrentVersionExpiration: cdk.Duration.days(30),
        },
      ],
    });
    // Downloads through the entry: the OSI export hands out one-time tickets,
    // written under download-tickets/ here and redeemed by the entry
    // (docs/cn/interfaces/api-auth.md §7).
    addDownloadTicketLifecycle(osiBucket);
    // Pages upload metric definitions here with presigned URLs, which carry no
    // size limit. Everything in the bucket expires after thirty days already.
    watchUploads(this, "OsiUploadsStoredAlarm", {
      bucket: osiBucket,
      alarmName: this.prefixed("metric-osi-stored-size"),
      storedGibThreshold: 20,
    });
    // The entry's permissions and parameter, when the entry's role is known
    // (always, in the app; a stack built alone in a test has none).
    if (props.entryRole) {
      grantToEntryRole(
        this,
        "EntryMetricDownloads",
        props.entryRole,
        entryDownloadStoreStatements("metric", osiBucket.bucketArn),
      );
      registerEntryBackends(this, "EntryBackends", {
        downloadBucketMetric: osiBucket.bucketName,
      });
    }

    // ── Metric API Lambda ──────────────────────────────────────────
    this.metricApiFn = new lambda.Function(this, "MetricApiFn", {
      functionName: this.prefixed(METRIC_API_FUNCTION_NAME),
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: metricApiHandler.handler,
      code: lambdaCode,
      timeout: cdk.Duration.seconds(30),
      memorySize: 512,
      vpc: props.vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [props.lambdaSecurityGroup],
      environment: {
        // API authentication through the entry.
        ...metricApiHandler.environment,
        // Download links as one-time tickets the entry redeems.
        ...DOWNLOAD_DELIVERY_ENVIRONMENT,
        NEPTUNE_ENDPOINT: `https://${props.neptuneEndpoint}:8182`,
        NDB_GRAPH_URI_BASE: DEFAULT_GRAPH_URI_BASE,
        OPENSEARCH_ENDPOINT: opensearchEndpoint,
        OSS_INDEX_PREFIX: opensearchCollectionName,
        EVENTBRIDGE_BUS_NAME: eventBusName,
        BEDROCK_MODEL_ID: bedrockModelId,
        ...modelEnvironment,
        BEDROCK_REGION: this.region,
        ALLOWED_ORIGIN: allowedOrigin,
        OSI_BUCKET_NAME: osiBucket.bucketName,
        // Catalog access — metric validation Checks 2-5
        DATA_SOURCES_TABLE: sourcesTableName,
        NAMESPACES_TABLE: namespacesTableName,
        ...catalogEnvironment,
      },
    });

    // CreateMetric / ImportOsi are retry-safe with a caller-supplied clientToken.
    grantIdempotencyTable(this, this.metricApiFn);

    // ── IAM: S3 (OSI import/export) ──────────────────────────────
    this.metricApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
        resources: [`${osiBucket.bucketArn}/*`],
      }),
    );

    // ── IAM: Neptune (SPARQL read/write/delete) ──────────────────
    this.metricApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "neptune-db:ReadDataViaQuery",
          "neptune-db:WriteDataViaQuery",
          "neptune-db:DeleteDataViaQuery",
        ],
        resources: [props.neptuneClusterArn],
      }),
    );

    // ── IAM: vector store ──────────────────────────────────────────
    // Read-write on the namespace indexes of the OpenSearch domain
    // (docs/cn/interfaces/vector-store.md §4).
    grantVectorIndexAccess(this.metricApiFn, {
      domainArn: opensearchCollectionArn,
      access: "readWrite",
      indexPatterns: [`${opensearchCollectionName}-*`],
    });

    // ── IAM: model gateway key (embedding generation) ──────────────
    this.modelProvider.grantKeyRead(this.metricApiFn);

    // ── IAM: EventBridge (lifecycle events) ────────────────────────
    this.metricApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["events:PutEvents"],
        resources: [
          `arn:${partitionOf(this)}:events:${this.region}:${this.account}:event-bus/${eventBusName}`,
        ],
      }),
    );

    // ── IAM: catalog access (metric validation Checks 2-5) ────────
    const sourcesTable = dynamodb.Table.fromTableName(
      this,
      "SourcesTable",
      sourcesTableName,
    );
    sourcesTable.grantReadData(this.metricApiFn);

    const namespacesTable = dynamodb.Table.fromTableName(
      this,
      "NamespacesTable",
      namespacesTableName,
    );
    namespacesTable.grantReadData(this.metricApiFn);

    grantMetadataStoreRead(metadataTable, this.metricApiFn);

    // ── OpenSearch domain access ──────────────────────────────────
    // Allow the Lambda security group to reach the OpenSearch domain
    props.aossSecurityGroup.addIngressRule(
      props.lambdaSecurityGroup as ec2.SecurityGroup,
      ec2.Port.tcp(443),
      "Allow HTTPS from metric Lambda to AOSS VPC endpoint",
    );

    // ── Publish Lambda ARN to SSM ──────────────────────────────────
    new ssm.StringParameter(this, "SsmMetricApiFnArn", {
      parameterName: `${ssmPrefix}/metric/api-fn-arn`,
      stringValue: this.metricApiFn.functionArn,
    });

    // ── DynamoDB: Import Jobs table ────────────────────────────────
    const importJobsRetention = resolveDataRetention(this.node);
    const importJobsTable = new dynamodb.Table(this, "ImportJobsTable", {
      tableName: this.prefixed("metric-import-jobs"),
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "SK", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.AWS_MANAGED,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
      removalPolicy: importJobsRetention.removalPolicy,
      deletionProtection: importJobsRetention.templateDeletionProtection,
      timeToLiveAttribute: "ttl",
    });

    // ── SQS: Import queue + DLQ ────────────────────────────────────
    const importDlq = new sqs.Queue(this, "ImportDLQ", {
      queueName: this.prefixed("metric-import-dlq"),
      retentionPeriod: cdk.Duration.days(14),
      // Lambda's SQS guidance requires at least 6x the 30-second
      // recovery timeout to avoid concurrent delivery while throttled.
      visibilityTimeout: cdk.Duration.minutes(3),
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
    });

    const importQueue = new sqs.Queue(this, "ImportQueue", {
      queueName: this.prefixed("metric-import-queue"),
      visibilityTimeout: cdk.Duration.minutes(15),
      retentionPeriod: cdk.Duration.days(4),
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
      deadLetterQueue: {
        queue: importDlq,
        maxReceiveCount: 6,
      },
    });

    // ── Import Worker Lambda ───────────────────────────────────────
    const importWorkerFn = new lambda.Function(this, "ImportWorkerFn", {
      functionName: this.prefixed("metric-import-worker"),
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "coa_metrics.api.import_worker.handler",
      code: lambdaCode,
      timeout: cdk.Duration.minutes(15),
      memorySize: 512,
      vpc: props.vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [props.lambdaSecurityGroup],
      environment: {
        NEPTUNE_ENDPOINT: `https://${props.neptuneEndpoint}:8182`,
        NDB_GRAPH_URI_BASE: DEFAULT_GRAPH_URI_BASE,
        OPENSEARCH_ENDPOINT: opensearchEndpoint,
        OSS_INDEX_PREFIX: opensearchCollectionName,
        BEDROCK_MODEL_ID: bedrockModelId,
        ...modelEnvironment,
        BEDROCK_REGION: this.region,
        OSI_BUCKET_NAME: osiBucket.bucketName,
        IMPORT_QUEUE_URL: importQueue.queueUrl,
        IMPORT_JOBS_TABLE: importJobsTable.tableName,
        // Longer than the 15-minute worker timeout, so a timed-out owner
        // cannot overlap Neptune writes with a retrying delivery.
        IMPORT_OFFSET_LEASE_SECONDS: "960",
        // Catalog access — dataset resolution during async import.
        // Without these the worker's data source lookup cannot initialize and
        // the job fails closed.
        DATA_SOURCES_TABLE: sourcesTableName,
        NAMESPACES_TABLE: namespacesTableName,
        ...catalogEnvironment,
      },
    });

    // Worker triggered by SQS (batch size 1 — each message is one chunk)
    importWorkerFn.addEventSource(
      new lambdaEventSources.SqsEventSource(importQueue, {
        batchSize: 1,
      }),
    );

    // DLQ recovery deliberately stays outside the VPC: it only accesses SQS
    // and DynamoDB, and must not share the worker's ENI cold-start failure mode.
    const importDlqRecoveryFn = new lambda.Function(
      this,
      "ImportDlqRecoveryFn",
      {
        functionName: this.prefixed("metric-import-dlq-recovery"),
        runtime: lambda.Runtime.PYTHON_3_12,
        handler: "coa_metrics.api.import_dlq_handler.handler",
        code: lambdaCode,
        timeout: cdk.Duration.seconds(30),
        memorySize: 256,
        environment: {
          IMPORT_QUEUE_URL: importQueue.queueUrl,
          IMPORT_JOBS_TABLE: importJobsTable.tableName,
          IMPORT_REDRIVE_DELAY_SECONDS: "60",
        },
      },
    );
    importDlqRecoveryFn.addEventSource(
      new lambdaEventSources.SqsEventSource(importDlq, {
        batchSize: 1,
      }),
    );

    // ── IAM: Worker permissions ────────────────────────────────────
    importJobsTable.grantReadWriteData(importWorkerFn);
    importQueue.grantSendMessages(importWorkerFn);
    // Read only namespace-scoped import sources and checkpoints. The broader
    // imports prefix is retained for in-flight legacy jobs whose source keys
    // predate the dedicated imports/jobs sub-prefix.
    importWorkerFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["s3:GetObject", "s3:GetObjectVersion"],
        resources: [`${osiBucket.bucketArn}/*/imports/*`],
      }),
    );
    importWorkerFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["s3:PutObject"],
        resources: [`${osiBucket.bucketArn}/*/imports/checkpoints/*`],
      }),
    );
    // That key pattern starts with a wildcard segment, so it also matches keys
    // under the download-ticket prefix. Only the minters and the entry may
    // write there (docs/cn/interfaces/api-auth.md §6.4): take the prefix out.
    importWorkerFn.addToRolePolicy(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY,
        actions: ["s3:PutObject", "s3:DeleteObject"],
        resources: [`${osiBucket.bucketArn}/${DOWNLOAD_TICKET_PREFIX}*`],
      }),
    );
    importDlqRecoveryFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:GetItem", "dynamodb:UpdateItem"],
        resources: [importJobsTable.tableArn],
      }),
    );
    importQueue.grantSendMessages(importDlqRecoveryFn);

    // Catalog access — same grants as the API Lambda
    sourcesTable.grantReadData(importWorkerFn);
    namespacesTable.grantReadData(importWorkerFn);
    grantMetadataStoreRead(metadataTable, importWorkerFn);

    importWorkerFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "neptune-db:ReadDataViaQuery",
          "neptune-db:WriteDataViaQuery",
          "neptune-db:DeleteDataViaQuery",
          "neptune-db:connect",
        ],
        resources: [props.neptuneClusterArn],
      }),
    );

    grantVectorIndexAccess(importWorkerFn, {
      domainArn: opensearchCollectionArn,
      access: "readWrite",
      indexPatterns: [`${opensearchCollectionName}-*`],
    });

    this.modelProvider.grantKeyRead(importWorkerFn);

    // ── IAM: API Lambda needs DynamoDB + SQS for async imports ─────
    importJobsTable.grantReadWriteData(this.metricApiFn);
    importQueue.grantSendMessages(this.metricApiFn);

    // Add env vars to API Lambda for async import
    this.metricApiFn.addEnvironment("IMPORT_QUEUE_URL", importQueue.queueUrl);
    this.metricApiFn.addEnvironment(
      "IMPORT_JOBS_TABLE",
      importJobsTable.tableName,
    );

    // ================================================================
    // OE monitoring (cdk-monitoring-constructs)
    // ================================================================
    new SclMonitoring(this, "Monitoring", {
      alarmNamePrefix: this.prefixed("metric-service"),
      alarmAction: props.alarmAction,
    })
      .monitorLambda(this.metricApiFn)
      .monitorLambda(importWorkerFn)
      .monitorLambda(importDlqRecoveryFn)
      .monitorQueueWithDlq(importQueue, importDlq)
      .monitorTable(importJobsTable);

    // ── Outputs ────────────────────────────────────────────────────
    new cdk.CfnOutput(this, "MetricApiFnArn", {
      value: this.metricApiFn.functionArn,
      description: "Metric API Lambda function ARN",
    });
  }
}
