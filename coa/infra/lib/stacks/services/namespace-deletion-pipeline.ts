// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/**
 * Namespace deletion Step Functions pipeline.
 *
 * Runs the cascading namespace cleanup asynchronously so the DELETE
 * /namespaces/{id} API call can return 202 immediately instead of blocking
 * on cleanup that can exceed API Gateway's 29s integration timeout.
 *
 * Pipeline:
 *   DeleteSources -> DeleteMetrics -> DeleteOntology -> DeletePlatform -> Finalize
 *   (any step's Catch -> MarkFailed -> Fail)
 *
 * DeleteSources/DeleteMetrics/DeletePlatform are safe to retry: source/metric
 * deletes are idempotent against a 404, and the platform teardown in
 * cleanup.py (VKG service, Athena workgroup, catalog project) raises on
 * failure but treats already-deleted as done. Each step gets 3 retries with
 * backoff before the chain proceeds to MarkFailed.
 *
 * DeleteOntology and Finalize must succeed. DeleteOntology owns the
 * namespace's vector index; Finalize deletes the namespace record, so an
 * ontology teardown that continued past a failure would orphan the index,
 * since nothing can target a deleted namespace. delete_all_ontologies therefore raises, and on
 * exhaustion the Catch lands DELETE_FAILED, which is recoverable. Finalize
 * (namespace record + name reservation) likewise stays retryable via
 * DELETE_FAILED.
 */
import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as sfn from "aws-cdk-lib/aws-stepfunctions";
import * as tasks from "aws-cdk-lib/aws-stepfunctions-tasks";
import { Construct } from "constructs";
import {
  GRAPHRAG_INDEX_PATTERNS,
  grantVectorIndexAccess,
} from "../../constructs/cn/opensearch-domain";
import { partitionOf } from "../../utils/partition";
import { grantAdvanceCacheVersion } from "../../utils/cache-version";

export interface NamespaceDeletionPipelineProps {
  /** Prefixed name helper from SCLStack. */
  readonly prefixed: (name: string) => string;
  /** Bundled Python Lambda code (shared with the other namespace Lambdas). */
  readonly lambdaCode: lambda.Code;
  readonly vpc: ec2.IVpc;
  readonly vpcSubnets: ec2.SubnetSelection;
  /** Shared Lambda security group (allows egress + recognized by ECS ingress rules). */
  readonly securityGroups?: ec2.ISecurityGroup[];

  /** Namespaces table — read/write for finalize + mark-failed. */
  readonly namespacesTable: dynamodb.ITable;
  /** Resource-role-mappings table — delete-all for the namespace's grants. */
  readonly resourceRoleMappingsTable: dynamodb.ITable;
  /** Roles table — delete-all for the namespace's Cedar policies. */
  readonly rolesTable: dynamodb.ITable;
  /** CacheInvalidation table — the authorizer's version counter, advanced once the grants are removed. */
  readonly cacheInvalidationTable: dynamodb.ITable;

  /** sources-api Lambda function name (cross-Lambda invoke target). */
  readonly sourcesApiFnName: string;
  /** metric-api Lambda function name (cross-Lambda invoke target). */
  readonly metricApiFnName: string;

  /**
   * Endpoint of the OpenSearch domain, for dropping the namespace's GraphRAG
   * doc-KG vector indexes (chunk, topic, and the legacy statement index).
   *
   * Those indexes are namespace-scoped — every doc source in a namespace shares
   * one GraphRAG tenant id — so they become garbage only when the namespace is
   * deleted, and DeleteSources is where "no sources remain" becomes true.
   *
   * Optional; the cleanup no-ops when OSS_ENDPOINT is unset. When set,
   * `opensearchDomainArn` is required: DeleteSources gets a delete-index grant
   * on the GraphRAG index families of that domain.
   */
  readonly opensearchEndpoint?: string;
  /** ARN of the OpenSearch domain behind `opensearchEndpoint`. */
  readonly opensearchDomainArn?: string;

  readonly vkgClusterArn?: string;
  readonly cloudMapNamespaceId?: string;
  readonly ontologyBucketName?: string;
  readonly ontologyEngineEndpoint?: string;
  readonly resourcePrefix: string;
  /**
   * Name of the query trace table (`query_trace_history`), which the serve
   * stack creates later than this one: passed as a name, by the naming
   * convention, not as a reference. Set: DeletePlatform also deletes the
   * namespace's traces. Unset (the default): no variable, no statement.
   */
  readonly queryTracesTableName?: string;
}

export class NamespaceDeletionPipeline extends Construct {
  public readonly stateMachine: sfn.StateMachine;
  /** DeletePlatform's Lambda — exposed so NamespaceStack can give it the
   * catalog's variables and access to the metadata table. */
  public readonly deletePlatformFn: lambda.Function;

  constructor(
    scope: Construct,
    id: string,
    props: NamespaceDeletionPipelineProps,
  ) {
    super(scope, id);

    const region = cdk.Stack.of(this).region;
    const account = cdk.Stack.of(this).account;

    const commonLambdaProps = {
      runtime: lambda.Runtime.PYTHON_3_12,
      code: props.lambdaCode,
      vpc: props.vpc,
      vpcSubnets: props.vpcSubnets,
      ...(props.securityGroups && { securityGroups: props.securityGroups }),
      memorySize: 256,
    };

    if (props.opensearchEndpoint && !props.opensearchDomainArn) {
      throw new Error(
        "NamespaceDeletionPipeline: opensearchEndpoint needs opensearchDomainArn",
      );
    }

    // ── DeleteSources ────────────────────────────────────────────────
    const deleteSourcesFn = new lambda.Function(this, "DeleteSourcesFn", {
      ...commonLambdaProps,
      functionName: props.prefixed("ns-deletion-sources"),
      handler:
        "coa_control_plane.namespace.deletion_pipeline.delete_sources.handler",
      timeout: cdk.Duration.minutes(10),
      environment: {
        SOURCES_API_FN_NAME: props.sourcesApiFnName,
        ...(props.opensearchEndpoint && {
          OSS_ENDPOINT: props.opensearchEndpoint,
        }),
      },
    });
    deleteSourcesFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["lambda:InvokeFunction"],
        resources: [
          `arn:${partitionOf(this)}:lambda:${region}:${account}:function:${props.sourcesApiFnName}`,
        ],
      }),
    );

    // Drop the namespace's GraphRAG doc-KG indexes after its sources are gone:
    // HEAD and DELETE on one GraphRAG index at a time, and nothing below an
    // index. No other vector grant may be put on this role
    // (docs/cn/interfaces/vector-store.md §4).
    if (props.opensearchDomainArn) {
      grantVectorIndexAccess(deleteSourcesFn, {
        domainArn: props.opensearchDomainArn,
        access: "deleteIndex",
        indexPatterns: GRAPHRAG_INDEX_PATTERNS,
      });
    }

    // ── DeleteMetrics ────────────────────────────────────────────────
    const deleteMetricsFn = new lambda.Function(this, "DeleteMetricsFn", {
      ...commonLambdaProps,
      functionName: props.prefixed("ns-deletion-metrics"),
      handler:
        "coa_control_plane.namespace.deletion_pipeline.delete_metrics.handler",
      timeout: cdk.Duration.minutes(5),
      environment: { METRIC_API_FN_NAME: props.metricApiFnName },
    });
    deleteMetricsFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["lambda:InvokeFunction"],
        resources: [
          `arn:${partitionOf(this)}:lambda:${region}:${account}:function:${props.metricApiFnName}`,
        ],
      }),
    );

    // ── DeleteOntology ───────────────────────────────────────────────
    const deleteOntologyFn = new lambda.Function(this, "DeleteOntologyFn", {
      ...commonLambdaProps,
      functionName: props.prefixed("ns-deletion-ontology"),
      handler:
        "coa_control_plane.namespace.deletion_pipeline.delete_ontology.handler",
      // ontology-engine's own HTTP call has a 120s client timeout; give the
      // Lambda enough headroom above that plus the S3 sweep.
      timeout: cdk.Duration.minutes(4),
      environment: {
        ...(props.ontologyBucketName && {
          ONTOLOGY_BUCKET: props.ontologyBucketName,
        }),
        ...(props.ontologyEngineEndpoint && {
          ONTOLOGY_ENGINE_ENDPOINT: props.ontologyEngineEndpoint,
        }),
      },
    });
    if (props.ontologyBucketName) {
      deleteOntologyFn.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["s3:DeleteObject", "s3:ListBucket"],
          resources: [
            `arn:${partitionOf(this)}:s3:::${props.ontologyBucketName}`,
            `arn:${partitionOf(this)}:s3:::${props.ontologyBucketName}/ontologies/*`,
          ],
        }),
      );
    }

    // ── DeletePlatform (VKG, Athena, catalog project, role mappings, roles) ──
    const deletePlatformFn = new lambda.Function(this, "DeletePlatformFn", {
      ...commonLambdaProps,
      functionName: props.prefixed("ns-deletion-platform"),
      handler:
        "coa_control_plane.namespace.deletion_pipeline.delete_platform.handler",
      timeout: cdk.Duration.minutes(2),
      environment: {
        NAMESPACES_TABLE: props.namespacesTable.tableName,
        RESOURCE_ROLE_MAPPINGS_TABLE: props.resourceRoleMappingsTable.tableName,
        ROLES_TABLE: props.rolesTable.tableName,
        CACHE_INVALIDATION_TABLE_NAME: props.cacheInvalidationTable.tableName,
        RESOURCE_PREFIX: props.resourcePrefix,
        ...(props.vkgClusterArn && { VKG_CLUSTER_ARN: props.vkgClusterArn }),
        ...(props.cloudMapNamespaceId && {
          CLOUD_MAP_NAMESPACE_ID: props.cloudMapNamespaceId,
        }),
        ...(props.queryTracesTableName && {
          QUERY_TRACES_TABLE: props.queryTracesTableName,
        }),
      },
    });
    this.deletePlatformFn = deletePlatformFn;
    if (props.queryTracesTableName) {
      // The namespace's traces: list the keys of each day's partition and
      // delete them. Nothing else of the table (no read of an item's content
      // beyond its keys is needed, no write, no scan, no index).
      deletePlatformFn.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["dynamodb:Query", "dynamodb:BatchWriteItem"],
          resources: [
            `arn:${partitionOf(this)}:dynamodb:${region}:${account}:table/${props.queryTracesTableName}`,
          ],
        }),
      );
    }
    props.resourceRoleMappingsTable.grantReadWriteData(deletePlatformFn);
    props.rolesTable.grantReadWriteData(deletePlatformFn);
    grantAdvanceCacheVersion(props.cacheInvalidationTable, deletePlatformFn);
    // DeletePlatform acts only on a namespace whose record says DELETING, and takes
    // the workgroup and project ids from that record.
    deletePlatformFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:GetItem"],
        resources: [props.namespacesTable.tableArn],
      }),
    );
    deletePlatformFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["athena:DeleteWorkGroup", "athena:GetWorkGroup"],
        resources: [
          `arn:${partitionOf(this)}:athena:${region}:${account}:workgroup/*`,
        ],
      }),
    );
    if (props.vkgClusterArn) {
      deletePlatformFn.addToRolePolicy(
        new iam.PolicyStatement({
          actions: ["ecs:DeleteService", "ecs:DescribeServices"],
          resources: ["*"],
          conditions: { ArnLike: { "ecs:cluster": props.vkgClusterArn } },
        }),
      );
      deletePlatformFn.addToRolePolicy(
        new iam.PolicyStatement({
          // No resource type or cluster key: the handler deregisters only the
          // namespace's own `<prefix>-vkg-<ns>` family.
          actions: ["ecs:ListTaskDefinitions", "ecs:DeregisterTaskDefinition"],
          resources: ["*"],
        }),
      );
      deletePlatformFn.addToRolePolicy(
        new iam.PolicyStatement({
          // `/ecs/vkg-*` is the unprefixed legacy name, and IAM allows every such
          // group in the account. The handler deletes only `/ecs/vkg-<id>` of a
          // namespace in DELETING state. Remove it with the execution role's
          // legacy grant in vkg-stack.ts.
          actions: ["logs:DeleteLogGroup"],
          resources: [
            `arn:${partitionOf(this)}:logs:${region}:${account}:log-group:/ecs/${props.resourcePrefix.replace(/-+$/, "")}-vkg-*`,
            `arn:${partitionOf(this)}:logs:${region}:${account}:log-group:/ecs/vkg-*`,
          ],
        }),
      );
    }
    if (props.cloudMapNamespaceId) {
      deletePlatformFn.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "servicediscovery:DeleteService",
            "servicediscovery:ListServices",
            "servicediscovery:ListInstances",
            "servicediscovery:DeregisterInstance",
          ],
          resources: ["*"],
        }),
      );
    }

    // ── Finalize (must-succeed: namespace record + name reservation) ─
    const finalizeFn = new lambda.Function(this, "FinalizeFn", {
      ...commonLambdaProps,
      functionName: props.prefixed("ns-deletion-finalize"),
      handler: "coa_control_plane.namespace.deletion_pipeline.finalize.handler",
      timeout: cdk.Duration.seconds(30),
      environment: { NAMESPACES_TABLE: props.namespacesTable.tableName },
    });
    finalizeFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:TransactWriteItems", "dynamodb:DeleteItem"],
        resources: [props.namespacesTable.tableArn],
      }),
    );

    // ── MarkFailed (error path: status -> DELETE_FAILED) ─────────────
    const markFailedFn = new lambda.Function(this, "MarkFailedFn", {
      ...commonLambdaProps,
      functionName: props.prefixed("ns-deletion-mark-failed"),
      handler:
        "coa_control_plane.namespace.deletion_pipeline.mark_failed.handler",
      timeout: cdk.Duration.seconds(10),
      memorySize: 128,
      environment: { NAMESPACES_TABLE: props.namespacesTable.tableName },
    });
    props.namespacesTable.grantWriteData(markFailedFn);

    // ── Step Functions definition ─────────────────────────────────────
    const deleteSources = new tasks.LambdaInvoke(this, "DeleteSources", {
      lambdaFunction: deleteSourcesFn,
      resultPath: "$.sourcesResult",
      payloadResponseOnly: true,
    });
    deleteSources.addRetry({
      errors: ["States.ALL"],
      maxAttempts: 3,
      backoffRate: 2,
      interval: cdk.Duration.seconds(5),
    });

    const deleteMetrics = new tasks.LambdaInvoke(this, "DeleteMetrics", {
      lambdaFunction: deleteMetricsFn,
      resultPath: "$.metricsResult",
      payloadResponseOnly: true,
    });
    deleteMetrics.addRetry({
      errors: ["States.ALL"],
      maxAttempts: 3,
      backoffRate: 2,
      interval: cdk.Duration.seconds(5),
    });

    const deleteOntology = new tasks.LambdaInvoke(this, "DeleteOntology", {
      lambdaFunction: deleteOntologyFn,
      resultPath: "$.ontologyResult",
      payloadResponseOnly: true,
    });
    deleteOntology.addRetry({
      errors: ["States.ALL"],
      maxAttempts: 3,
      backoffRate: 2,
      interval: cdk.Duration.seconds(5),
    });

    const deletePlatform = new tasks.LambdaInvoke(this, "DeletePlatform", {
      lambdaFunction: deletePlatformFn,
      resultPath: "$.platformResult",
      payloadResponseOnly: true,
    });
    deletePlatform.addRetry({
      errors: ["States.ALL"],
      maxAttempts: 3,
      backoffRate: 2,
      interval: cdk.Duration.seconds(5),
    });

    const finalize = new tasks.LambdaInvoke(this, "Finalize", {
      lambdaFunction: finalizeFn,
      resultPath: "$.finalizeResult",
      payloadResponseOnly: true,
    });
    finalize.addRetry({
      errors: ["States.ALL"],
      maxAttempts: 3,
      backoffRate: 2,
      interval: cdk.Duration.seconds(5),
    });

    const markFailed = new tasks.LambdaInvoke(this, "MarkFailed", {
      lambdaFunction: markFailedFn,
      resultPath: "$.markFailedResult",
      payloadResponseOnly: true,
    });

    const deletionFailed = new sfn.Fail(this, "DeletionFailed", {
      cause: "Namespace deletion failed",
      error: "NamespaceDeletionError",
    });
    markFailed.next(deletionFailed);

    // Each step catches into MarkFailed after its retries are exhausted.
    deleteSources.addCatch(markFailed, { resultPath: "$.error" });
    deleteMetrics.addCatch(markFailed, { resultPath: "$.error" });
    deleteOntology.addCatch(markFailed, { resultPath: "$.error" });
    deletePlatform.addCatch(markFailed, { resultPath: "$.error" });
    finalize.addCatch(markFailed, { resultPath: "$.error" });

    const definition = deleteSources
      .next(deleteMetrics)
      .next(deleteOntology)
      .next(deletePlatform)
      .next(finalize);

    this.stateMachine = new sfn.StateMachine(this, "StateMachine", {
      stateMachineName: props.prefixed("namespace-deletion-pipeline"),
      definitionBody: sfn.DefinitionBody.fromChainable(definition),
      timeout: cdk.Duration.hours(1),
      tracingEnabled: true,
    });
  }
}
