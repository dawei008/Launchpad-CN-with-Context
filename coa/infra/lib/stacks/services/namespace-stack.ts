// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { Construct } from "constructs";
import { SCLStack } from "../../constructs/scl-stack";
import { DynamoDBTable } from "../../constructs/dynamodb-table";
import { MetadataTable } from "../../constructs/cn/metadata-table";
import { Paths, fromRoot } from "../../paths";
import { resolveContext } from "../../context";
import { bundlePython } from "../../utils/python-bundling";
import { grantIdempotencyTable } from "../../utils/idempotency";
import { ACCOUNT_GRANTS_FUNCTION } from "../../utils/account-grants";
import { grantAdvanceCacheVersion } from "../../utils/cache-version";
import { NamespaceDeletionPipeline } from "./namespace-deletion-pipeline";
import { METRIC_API_FUNCTION_NAME } from "./metric-service-stack";
import { TABLE_NAMES } from "@coa/shared";
import { partitionOf } from "../../utils/partition";
import { QUERY_TRACES_TABLE_NAME } from "../../utils/deployment-switches";
import { EntryRole, apiIntegrationHandler } from "../entry-wiring";

export interface NamespaceStackProps extends cdk.StackProps {
  /** VPC for Lambda placement. */
  readonly vpc: ec2.IVpc;
  /** Shared Lambda security group (allows egress + recognized by ECS ingress rules). */
  readonly lambdaSecurityGroup: ec2.ISecurityGroup;
  /** Roles table from AuthnzStack. */
  readonly rolesTable: dynamodb.ITable;
  /** ResourceRoleMappings table from AuthnzStack. */
  readonly resourceRoleMappingsTable: dynamodb.ITable;
  /**
   * CacheInvalidation table from AuthnzStack: the version counter the API
   * authorizer reads on every request. The functions that write or remove a
   * grant advance it before they answer, so the grant is in force (or no
   * longer in force) on its principal's next request.
   */
  readonly cacheInvalidationTable: dynamodb.ITable;
  /** CORS allowed origin (e.g. `https://myapp.example.com` or `*`). */
  readonly allowedOrigin?: string;
  /** VKG ECS cluster ARN (for teardown on namespace delete). */
  readonly vkgClusterArn?: string;
  /** Cloud Map namespace ID (for teardown on namespace delete). */
  readonly cloudMapNamespaceId?: string;
  /** Ontology S3 bucket name (for artifact cleanup on namespace delete). */
  readonly ontologyBucketName?: string;
  /**
   * Ontology-engine HTTP endpoint (Cloud Map DNS, e.g.
   * http://ontology-engine.<prefix>-services.local:8001). Used by both
   * namespaceApiFn (to check active induction jobs before deletion) and
   * the deletion pipeline's DeleteOntology step (to purge ontology data:
   * Neptune graphs, OpenSearch vector index, DynamoDB records).
   */
  readonly ontologyEngineEndpoint?: string;

  /**
   * The entry's task role: the only caller the integration Lambdas of this
   * stack accept through API Gateway.
   */
  readonly entryRole?: EntryRole;
}

/**
 * Service stack: Namespace management infrastructure.
 *
 * Provisions:
 *   - Namespaces DynamoDB table with NameByIndex GSI
 *   - The metadata table: the catalog of namespace projects and data assets
 *     (docs/cn/interfaces/metadata-store.md)
 *   - The namespace, roles and grants API Lambdas and the namespace deletion
 *     pipeline
 */
export class NamespaceStack extends SCLStack {
  /** Namespaces table. */
  public readonly namespacesTable: dynamodb.Table;

  /** Namespace API Lambda — handles create + list. */
  public readonly namespaceApiFn: lambda.IFunction;

  /** Roles API Lambda — handles list/get namespace roles. */
  public readonly rolesApiFn: lambda.IFunction;

  /** Platform Roles API Lambda — handles list platform roles. */
  public readonly platformRolesApiFn: lambda.IFunction;

  /** Grants API Lambda — handles grant CRUD operations. */
  public readonly grantsApiFn: lambda.IFunction;
  /** Takes a person's grants back when their account ends; on no API route. */
  public readonly accountGrantsFn: lambda.IFunction;

  constructor(scope: Construct, id: string, props: NamespaceStackProps) {
    super(scope, id, props);
    this.addComponentTag("namespace");

    const { ssmPrefix } = resolveContext(this.node);
    const allowedOrigin = props.allowedOrigin ?? "*";

    const PK = { name: "PK", type: dynamodb.AttributeType.STRING };
    const SK = { name: "SK", type: dynamodb.AttributeType.STRING };

    // ── Namespaces table ─────────────────────────────────────────
    const namespaces = new DynamoDBTable(this, "NamespacesTable", {
      tableName: TABLE_NAMES.NAMESPACES,
      partitionKey: PK,
      sortKey: SK,
      timeToLiveAttribute: "ttl",
    });
    namespaces.addGlobalSecondaryIndex({
      indexName: "NameByIndex",
      partitionKey: { name: "name", type: dynamodb.AttributeType.STRING },
      projectionType: dynamodb.ProjectionType.ALL,
    });
    this.namespacesTable = namespaces.table;

    // ── Catalog of projects and data assets ──────────────────────
    // One DynamoDB table (docs/cn/interfaces/metadata-store.md §6).
    const metadataStore = new MetadataTable(this, "MetadataStore");

    const grantsApiHandler = apiIntegrationHandler(
      props.entryRole,
      "coa_control_plane.grants.grants_handler.handler",
      "deny",
    );
    const platformRolesApiHandler = apiIntegrationHandler(
      props.entryRole,
      "coa_control_plane.roles.list_platform_roles_handler.handler",
      "deny",
    );
    const rolesApiHandler = apiIntegrationHandler(
      props.entryRole,
      "coa_control_plane.roles.namespace_roles_handler.handler",
      "deny",
    );
    const namespaceApiHandler = apiIntegrationHandler(
      props.entryRole,
      "coa_control_plane.namespace.namespace_api_handler.handler",
      "deny",
    );
    // ── Shared Lambda code bundle ─────────────────────────────────
    const lambdaCode = bundlePython({
      srcDirs: [
        Paths.controlPlaneSrc,
        Paths.commonLib,
        Paths.smithyGeneratedControlPlanePythonServer,
      ],
      requirementsFile: fromRoot(
        "packages/control-plane/requirements.lock.txt",
      ),
    });

    // ── Namespace API Lambda (combined create + list + delete-trigger) ──
    // DELETION_STATE_MACHINE_ARN is a Lazy token since the pipeline is
    // constructed after this Lambda but this Lambda's environment needs the
    // pipeline's ARN; CDK resolves Lazy values at synth time once every
    // construct has been created, so the circular-looking reference is safe.
    const namespaceApiFn: lambda.Function = new lambda.Function(
      this,
      "NamespaceApiFn",
      {
        functionName: this.prefixed("namespace-api"),
        runtime: lambda.Runtime.PYTHON_3_12,
        handler: namespaceApiHandler.handler,
        code: lambdaCode,
        timeout: cdk.Duration.seconds(15),
        memorySize: 256,
        vpc: props.vpc,
        vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
        securityGroups: [props.lambdaSecurityGroup],
        environment: {
          // API authentication through the entry.
          ...namespaceApiHandler.environment,
          NAMESPACES_TABLE: namespaces.table.tableName,
          ROLES_TABLE: props.rolesTable.tableName,
          RESOURCE_ROLE_MAPPINGS_TABLE:
            props.resourceRoleMappingsTable.tableName,
          // CreateNamespace writes the owner's grant.
          CACHE_INVALIDATION_TABLE_NAME: props.cacheInvalidationTable.tableName,
          SOURCES_TABLE: this.prefixed(TABLE_NAMES.SOURCES),
          METRIC_IMPORT_JOBS_TABLE: this.prefixed(
            TABLE_NAMES.METRIC_IMPORT_JOBS,
          ),
          ALLOWED_ORIGIN: allowedOrigin,
          ATHENA_RESULTS_BUCKET_SSM: `${ssmPrefix}/query/athena-results-bucket`,
          RESOURCE_PREFIX: this.prefixed(""),
          TAG_PREFIX: resolveContext(this.node).prefix,
          DELETION_STATE_MACHINE_ARN: cdk.Lazy.string({
            produce: (): string =>
              deletionPipeline.stateMachine.stateMachineArn,
          }),
          ...(props.ontologyEngineEndpoint && {
            ONTOLOGY_ENGINE_ENDPOINT: props.ontologyEngineEndpoint,
          }),
          // Lets get_handler resolve VKG service health from ECS
          // (resolve_vkg_health). Absent this var the resolver short-circuits
          // to UNKNOWN for every namespace.
          ...(props.vkgClusterArn && {
            VKG_CLUSTER_ARN: props.vkgClusterArn,
          }),
          // The catalog: backend, table name, and the sentinel domain id the
          // run-time gates expect.
          ...metadataStore.environment(),
        },
      },
    );
    metadataStore.grantReadWrite(namespaceApiFn);

    namespaces.table.grantReadWriteData(namespaceApiFn);
    // CreateNamespace is retry-safe with a caller-supplied clientToken.
    grantIdempotencyTable(this, namespaceApiFn);
    props.rolesTable.grantReadWriteData(namespaceApiFn);
    props.resourceRoleMappingsTable.grantReadWriteData(namespaceApiFn);
    grantAdvanceCacheVersion(props.cacheInvalidationTable, namespaceApiFn);

    // Precondition checks for delete: read-only queries to detect active
    // operations that could race with the deletion pipeline's cleanup.
    // - SOURCES_TABLE ByNamespace GSI: sources actively scanning/enriching.
    // - METRIC_IMPORT_JOBS_TABLE: IN_PROGRESS import jobs (completed/
    //   failed jobs no longer block deletion).
    // Ontology induction jobs are checked via an HTTP call to the
    // ontology-engine (see delete_handler._check_active_induction_jobs) —
    // no DynamoDB grant needed for that check.
    namespaceApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:Query"],
        resources: [
          `arn:${partitionOf(this)}:dynamodb:${this.region}:${this.account}:table/${this.prefixed(TABLE_NAMES.SOURCES)}/index/ByNamespace`,
          `arn:${partitionOf(this)}:dynamodb:${this.region}:${this.account}:table/${this.prefixed(TABLE_NAMES.METRIC_IMPORT_JOBS)}`,
        ],
      }),
    );

    namespaceApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:TransactWriteItems"],
        resources: [
          namespaces.table.tableArn,
          props.rolesTable.tableArn,
          props.resourceRoleMappingsTable.tableArn,
        ],
      }),
    );
    namespaceApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["iam:GetRole"],
        resources: [
          `arn:${partitionOf(this)}:iam::${this.account}:role/${this.prefixed("*")}`,
        ],
      }),
    );
    namespaceApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["ssm:GetParameter"],
        resources: [
          `arn:${partitionOf(this)}:ssm:${this.region}:${this.account}:parameter${ssmPrefix}/query/*`,
        ],
      }),
    );

    // Athena workgroup creation (deletion moved to the deletion pipeline's
    // DeletePlatform step — see namespace-deletion-pipeline.ts).
    namespaceApiFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "athena:CreateWorkGroup",
          "athena:GetWorkGroup",
          "athena:TagResource",
        ],
        resources: [
          `arn:${partitionOf(this)}:athena:${this.region}:${this.account}:workgroup/${this.prefixed("*")}`,
        ],
      }),
    );

    // Read-time VKG health resolution (GetNamespace -> resolve_vkg_health)
    // calls ecs:DescribeServices, then ecs:ListTasks + ecs:DescribeTasks to
    // read the container's functional-probe healthStatus (a running task is not
    // necessarily able to translate). All scoped to the VKG cluster via
    // the ecs:cluster condition, mirroring the deletion pipeline grant.
    if (props.vkgClusterArn) {
      namespaceApiFn.addToRolePolicy(
        new iam.PolicyStatement({
          actions: [
            "ecs:DescribeServices",
            "ecs:ListTasks",
            "ecs:DescribeTasks",
          ],
          resources: ["*"],
          conditions: { ArnLike: { "ecs:cluster": props.vkgClusterArn } },
        }),
      );
    }

    this.namespaceApiFn = namespaceApiFn;

    // ── Namespace deletion Step Functions pipeline ──────────────────
    // sources-api / metric-api function names are constructed by naming
    // convention (this.prefixed(...)), not a CDK cross-stack reference,
    // because SourcesStack/MetricServiceStack deploy *after* NamespaceStack
    // (see bin/app.ts) — the same pattern OntologyStack already uses to
    // invoke sources-api (see ontology-stack.ts).
    // GraphRAG doc-KG index teardown needs the OpenSearch domain's endpoint and
    // ARN. Both params are written by the storage stack; the read requires an
    // explicit addDependency() in bin/app.ts because CDK cannot infer ordering
    // from valueForStringParameter.
    const opensearchEndpoint = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/opensearch/endpoint`,
    );
    const opensearchDomainArn = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/opensearch/collection-arn`,
    );

    const deletionPipeline: NamespaceDeletionPipeline =
      new NamespaceDeletionPipeline(this, "DeletionPipeline", {
        prefixed: (name: string) => this.prefixed(name),
        lambdaCode,
        vpc: props.vpc,
        vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
        securityGroups: [props.lambdaSecurityGroup],
        namespacesTable: namespaces.table,
        resourceRoleMappingsTable: props.resourceRoleMappingsTable,
        rolesTable: props.rolesTable,
        cacheInvalidationTable: props.cacheInvalidationTable,
        sourcesApiFnName: this.prefixed("sources-api"),
        metricApiFnName: this.prefixed(METRIC_API_FUNCTION_NAME),
        vkgClusterArn: props.vkgClusterArn,
        cloudMapNamespaceId: props.cloudMapNamespaceId,
        ontologyBucketName: props.ontologyBucketName,
        ontologyEngineEndpoint: props.ontologyEngineEndpoint,
        // For dropping the namespace's GraphRAG doc-KG indexes on teardown.
        opensearchEndpoint,
        opensearchDomainArn,
        resourcePrefix: this.prefixed(""),
        // The serve stack's table, by name: that stack is created after this one.
        ...(this.switches.queryTraceHistory && {
          queryTracesTableName: this.prefixed(QUERY_TRACES_TABLE_NAME),
        }),
      });

    // Start the deletion pipeline's Step Functions execution.
    deletionPipeline.stateMachine.grantStartExecution(namespaceApiFn);

    // DeletePlatform deletes the namespace's project and its assets from the
    // catalog itself. No role is assumed; access is IAM on the table.
    for (const [name, value] of Object.entries(metadataStore.environment())) {
      deletionPipeline.deletePlatformFn.addEnvironment(name, value);
    }
    metadataStore.grantReadWrite(deletionPipeline.deletePlatformFn);

    // ── Roles API Lambda (list platform roles + list/get namespace roles) ──
    const rolesApiFn = new lambda.Function(this, "RolesApiFn", {
      functionName: this.prefixed("roles-api"),
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: rolesApiHandler.handler,
      code: lambdaCode,
      timeout: cdk.Duration.seconds(10),
      memorySize: 256,
      vpc: props.vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      // Shared platform Lambda SG (also on the two Lambdas below): a per-function
      // auto SG is a new Hyperplane ENI combination, which costs ~228 s on first create.
      securityGroups: [props.lambdaSecurityGroup],
      environment: {
        // API authentication through the entry.
        ...rolesApiHandler.environment,
        ROLES_TABLE: props.rolesTable.tableName,
        ALLOWED_ORIGIN: allowedOrigin,
      },
    });
    props.rolesTable.grantReadData(rolesApiFn);

    const platformRolesApiFn = new lambda.Function(this, "PlatformRolesApiFn", {
      functionName: this.prefixed("platform-roles-api"),
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: platformRolesApiHandler.handler,
      code: lambdaCode,
      timeout: cdk.Duration.seconds(5),
      memorySize: 256,
      vpc: props.vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [props.lambdaSecurityGroup],
      environment: {
        // API authentication through the entry.
        ...platformRolesApiHandler.environment,
        ROLES_TABLE: props.rolesTable.tableName,
        ALLOWED_ORIGIN: allowedOrigin,
      },
    });
    props.rolesTable.grantReadData(platformRolesApiFn);

    this.rolesApiFn = rolesApiFn;
    this.platformRolesApiFn = platformRolesApiFn;

    // ── Grants API Lambda (CRUD for grants) ──────────────────────────
    const grantsApiFn = new lambda.Function(this, "GrantsApiFn", {
      functionName: this.prefixed("grants-api"),
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: grantsApiHandler.handler,
      code: lambdaCode,
      timeout: cdk.Duration.seconds(10),
      memorySize: 256,
      vpc: props.vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [props.lambdaSecurityGroup],
      environment: {
        // API authentication through the entry.
        ...grantsApiHandler.environment,
        ROLES_TABLE: props.rolesTable.tableName,
        RESOURCE_ROLE_MAPPINGS_TABLE: props.resourceRoleMappingsTable.tableName,
        CACHE_INVALIDATION_TABLE_NAME: props.cacheInvalidationTable.tableName,
        ALLOWED_ORIGIN: allowedOrigin,
      },
    });
    props.rolesTable.grantReadData(grantsApiFn);
    props.resourceRoleMappingsTable.grantReadWriteData(grantsApiFn);
    grantAdvanceCacheVersion(props.cacheInvalidationTable, grantsApiFn);
    // CreateGrant / CreatePlatformGrant are retry-safe with a clientToken.
    grantIdempotencyTable(this, grantsApiFn);

    this.grantsApiFn = grantsApiFn;

    // ── Account grants: a person's grants end with their account ──────
    // The identity stack's functions end accounts and give out addresses, and
    // a grant names a person by address: before either, they have every grant
    // made to that account or address taken back here (idp/init/grants.py,
    // coa_control_plane.grants.account_grants). Not an integration of the
    // API: no route leads to this function and it does not run behind the
    // entry's authentication wrapper — the grants API's function keeps
    // refusing a direct invocation. It is invoked directly, by name
    // (utils/account-grants.ts), and can do two things to the grants table:
    // read it, and remove a grant the way the API's DELETE routes do.
    const accountGrantsFn = new lambda.Function(this, "AccountGrantsFn", {
      functionName: this.prefixed(ACCOUNT_GRANTS_FUNCTION),
      description:
        "Takes a person's grants back before their account is deleted or its address is given out; lists every person's grants. Invoked by the identity stack's functions, on no API route",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "coa_control_plane.grants.account_grants.handler",
      code: lambdaCode,
      timeout: cdk.Duration.seconds(30),
      memorySize: 256,
      vpc: props.vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [props.lambdaSecurityGroup],
      environment: {
        RESOURCE_ROLE_MAPPINGS_TABLE: props.resourceRoleMappingsTable.tableName,
        // Each removal advances the authorizer's version counter, as a
        // revocation through the API does.
        CACHE_INVALIDATION_TABLE_NAME: props.cacheInvalidationTable.tableName,
        // Read by the delete handlers' answers, which this function discards.
        ALLOWED_ORIGIN: allowedOrigin,
      },
    });
    props.resourceRoleMappingsTable.grant(
      accountGrantsFn,
      "dynamodb:Query",
      "dynamodb:Scan",
      "dynamodb:GetItem",
      "dynamodb:DeleteItem",
    );
    grantAdvanceCacheVersion(props.cacheInvalidationTable, accountGrantsFn);
    this.accountGrantsFn = accountGrantsFn;

    new ssm.StringParameter(this, "SsmNamespacesTableName", {
      parameterName: `${ssmPrefix}/namespace/namespaces-table-name`,
      stringValue: this.namespacesTable.tableName,
      description: "Namespaces DynamoDB table name",
    });

    new ssm.StringParameter(this, "SsmNamespaceApiFnArn", {
      parameterName: `${ssmPrefix}/namespace/api-fn-arn`,
      stringValue: namespaceApiFn.functionArn,
      description: "Namespace API Lambda ARN",
    });

    new ssm.StringParameter(this, "SsmRolesApiFnArn", {
      parameterName: `${ssmPrefix}/namespace/roles-api-fn-arn`,
      stringValue: rolesApiFn.functionArn,
      description: "Roles API Lambda ARN",
    });

    new ssm.StringParameter(this, "SsmPlatformRolesApiFnArn", {
      parameterName: `${ssmPrefix}/namespace/platform-roles-api-fn-arn`,
      stringValue: platformRolesApiFn.functionArn,
      description: "Platform Roles API Lambda ARN",
    });

    new ssm.StringParameter(this, "SsmGrantsApiFnArn", {
      parameterName: `${ssmPrefix}/namespace/grants-api-fn-arn`,
      stringValue: grantsApiFn.functionArn,
      description: "Grants API Lambda ARN",
    });
  }
}
