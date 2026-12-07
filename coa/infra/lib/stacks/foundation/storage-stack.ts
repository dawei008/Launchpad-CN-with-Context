// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as neptune from "aws-cdk-lib/aws-neptune";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { Construct } from "constructs";

import { SCLStack } from "../../constructs/scl-stack";
import { AccessLogsBucket } from "../../constructs";
import { OpenSearchDomain } from "../../constructs/cn/opensearch-domain";
import { resolveContext } from "../../context";
import {
  bucketRetention,
  resolveDataRetention,
} from "../../utils/environment-policy";
import { NetworkStack } from "./network-stack";
import {
  entryDownloadStoreStatements,
  registerEntryBackends,
} from "../../constructs/cn/entry";
import {
  EntryRole,
  addDownloadTicketLifecycle,
  grantToEntryRole,
} from "../entry-wiring";
import { requireUploadOrigin } from "../../utils/upload-origin";
import { watchUploads } from "../../utils/upload-watch";

/**
 * Foundation stack: Neptune graph database and the vector store, shared by
 * all SemanticContext services.
 *
 * Neptune uses L1 (Cfn) constructs with IAM authentication enabled.
 * The vector store is an OpenSearch Service domain inside the VPC; the three
 * `/opensearch/*` SSM parameters hold the domain's values
 * (docs/cn/interfaces/vector-store.md).
 */

export interface StorageStackProps extends cdk.StackProps {
  /** The NetworkStack that provides VPC, subnets, and security groups. */
  network: NetworkStack;

  /**
   * Browser origin allowed to PUT directly to the ontology-artifacts bucket
   * via presigned URLs (custom-ontology upload): one origin,
   * `https://host[:port]`. Required, no default and no wildcard
   * (`requireUploadOrigin`). Without a CORS rule the browser blocks the
   * presigned PUT with a NetworkError, even though server-side (curl) uploads
   * succeed.
   */
  allowedOrigin: string;

  /**
   * The entry's task role: it redeems download tickets from the ontology
   * artifacts bucket.
   */
  entryRole?: EntryRole;
}

export class StorageStack extends SCLStack {
  /** Neptune cluster writer endpoint (host reachable from VPC). */
  public readonly neptuneClusterEndpoint: string;

  /** Neptune cluster identifier: graph-verify refuses this cluster's endpoints as a graph source. */
  public readonly neptuneClusterIdentifier: string;

  /** Neptune Gremlin/SPARQL port. */
  public readonly neptunePort: number;

  /** Neptune cluster resource ARN (for IAM policies). */
  public readonly neptuneClusterArn: string;

  /** Vector store endpoint: the OpenSearch Service domain's endpoint. */
  public readonly opensearchEndpoint: string;

  /** Vector store index prefix: the OpenSearch Service domain's name. */
  public readonly opensearchCollectionName: string;

  /** Vector store ARN (for IAM policies): the OpenSearch Service domain's ARN. */
  public readonly opensearchCollectionArn: string;

  /** S3 bucket for Athena query results. */
  public readonly athenaResultsBucket: s3.Bucket;

  /** S3 bucket for Athena federated connector spill data. */
  public readonly athenaSpillBucket: s3.Bucket;

  /** S3 bucket for ontology artifacts (induced ontologies, R2RML mappings, proposal Turtle). */
  public readonly ontologyArtifactsBucket: s3.Bucket;

  constructor(scope: Construct, id: string, props: StorageStackProps) {
    super(scope, id, props);
    this.addComponentTag("foundation");

    const { network } = props;

    // ── Resolve private subnets ──────────────────────────────────────
    const privateSubnets = network.vpc.selectSubnets({
      subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS,
    });

    // =====================================================================
    //  Neptune Cluster  (L1 - CfnDBSubnetGroup + CfnDBCluster + CfnDBInstance)
    //
    //  IAM auth enabled - callers must use SigV4 signing.
    //  Automated backups: 7-day retention. Increase to 35 days if longer
    //  point-in-time recovery is needed.
    //
    //  The cluster holds the graph. Unless the deployment is declared
    //  ephemeral (`data_retention`), it is kept when the stack is deleted
    //  (its deletion protection is turned on after the stack is created, not
    //  here: a failed first creation must be able to roll back), together
    //  with its instance and its subnet
    //  group: a retained graph stays reachable, and the subnet group cannot be
    //  deleted while the cluster uses it.
    // =====================================================================
    const retention = resolveDataRetention(this.node);

    const neptuneSubnetGroup = new neptune.CfnDBSubnetGroup(
      this,
      "NeptuneSubnetGroup",
      {
        dbSubnetGroupName: this.prefixed("neptune-subnet-group"),
        dbSubnetGroupDescription:
          "Private subnets for the SemanticContext Neptune cluster",
        subnetIds: privateSubnets.subnetIds,
      },
    );
    if (retention.retain) {
      neptuneSubnetGroup.applyRemovalPolicy(retention.removalPolicy);
    }

    const neptuneCluster = new neptune.CfnDBCluster(this, "NeptuneCluster", {
      dbClusterIdentifier: this.prefixed("neptune"),
      engineVersion: "1.4.7.0",
      dbSubnetGroupName: neptuneSubnetGroup.dbSubnetGroupName!,
      vpcSecurityGroupIds: [network.neptuneSecurityGroup.securityGroupId],
      iamAuthEnabled: true, // SigV4 auth - recommended for multi-component access
      storageEncrypted: true,
      deletionProtection: retention.templateDeletionProtection,
      backupRetentionPeriod: 7,
    });
    neptuneCluster.addDependency(neptuneSubnetGroup);
    neptuneCluster.applyRemovalPolicy(retention.removalPolicy);

    const neptuneInstance = new neptune.CfnDBInstance(
      this,
      "NeptunePrimaryInstance",
      {
        dbInstanceIdentifier: this.prefixed("neptune-primary"),
        // Overridable via `--context neptune_instance_class=...` (local:
        // `SCL_NEPTUNE_INSTANCE_CLASS`). The default is db.r8g.large, or
        // db.r7g.large in the China partition, which offers no r8g
        // (lib/utils/deployment-switches.ts).
        dbInstanceClass: this.switches.neptuneInstanceClass,
        dbClusterIdentifier: neptuneCluster.dbClusterIdentifier!,
      },
    );
    neptuneInstance.addDependency(neptuneCluster);
    neptuneInstance.applyRemovalPolicy(retention.removalPolicy);

    this.neptunePort = 8182;
    this.neptuneClusterEndpoint = neptuneCluster.attrEndpoint;
    this.neptuneClusterIdentifier = neptuneCluster.ref;
    // Kept whatever the graph-sources switch says: a sources stack deployed from an
    // earlier version imports it, and this stack is updated first.
    this.exportValue(neptuneCluster.ref);

    // Neptune IAM data-access ARN uses the cluster *resource* ID
    // (e.g. cluster-ABCD1234...), NOT the cluster identifier.
    // Format: arn:<partition>:neptune-db:{region}:{account}:{cluster-resource-id}/*
    this.neptuneClusterArn = this.formatArn({
      service: "neptune-db",
      resource: neptuneCluster.attrClusterResourceId,
      resourceName: "*",
      arnFormat: cdk.ArnFormat.SLASH_RESOURCE_NAME,
    });

    // Vector store: a managed OpenSearch Service domain in the VPC.
    const vectorStore = this.createVectorDomain(network);
    this.opensearchEndpoint = vectorStore.endpoint;
    this.opensearchCollectionName = vectorStore.name;
    this.opensearchCollectionArn = vectorStore.arn;
    // The parameter and output names say "collection"; their descriptions say
    // what they hold.
    const vectorStoreText = {
      endpoint: "Vector store endpoint (OpenSearch Service domain)",
      name: "Vector store index prefix (the OpenSearch Service domain's name)",
      arn: "Vector store ARN (OpenSearch Service domain)",
    };

    // =====================================================================
    //  Athena Query Buckets
    // =====================================================================

    const { ssmPrefix } = resolveContext(this.node);

    // Shared server-access-log target for this stack's buckets.
    const accessLogs = new AccessLogsBucket(this, "AccessLogs", {
      nameSuffix: "storage-logs",
    });

    this.athenaResultsBucket = new s3.Bucket(this, "AthenaResultsBucket", {
      bucketName: this.prefixed(`athena-results-${this.account}`),
      encryption: s3.BucketEncryption.S3_MANAGED,
      serverAccessLogsBucket: accessLogs.bucket,
      serverAccessLogsPrefix: "athena-results/",
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      versioned: false,
      lifecycleRules: [
        {
          id: "expire-results",
          expiration: cdk.Duration.days(7),
          enabled: true,
        },
      ],
      ...bucketRetention(this.node),
    });

    this.athenaSpillBucket = new s3.Bucket(this, "AthenaSpillBucket", {
      bucketName: this.prefixed(`athena-spill-${this.account}`),
      encryption: s3.BucketEncryption.S3_MANAGED,
      serverAccessLogsBucket: accessLogs.bucket,
      serverAccessLogsPrefix: "athena-spill/",
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      enforceSSL: true,
      versioned: false,
      lifecycleRules: [
        { id: "expire-spill", expiration: cdk.Duration.days(1), enabled: true },
      ],
      ...bucketRetention(this.node),
    });

    // Ontology artifacts bucket — accepted proposals (Turtle + R2RML), shared
    // by the ontology-engine (writer) and VKG/Serve stacks (readers). Bucket
    // name pattern: ${prefix}-${env}-ontology-artifacts-${account} matches the
    // hardcoded fallback in proposals.py / dynamo_store.py.
    this.ontologyArtifactsBucket = new s3.Bucket(
      this,
      "OntologyArtifactsBucket",
      {
        bucketName: this.prefixed(`ontology-artifacts-${this.account}`),
        encryption: s3.BucketEncryption.S3_MANAGED,
        serverAccessLogsBucket: accessLogs.bucket,
        serverAccessLogsPrefix: "ontology-artifacts/",
        blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
        enforceSSL: true,
        versioned: true,
        // Allow the web app to talk to S3 directly via presigned URLs: PUT for custom-ontology
        // uploads, GET/HEAD for Turtle too big to inline through the 6 MB API Gateway / Lambda
        // response limit. Without the matching method in allowedMethods, S3 omits
        // Access-Control-Allow-Origin. allowedHeaders must be "*": S3 only echoes
        // Access-Control-Allow-Origin when every requested header is allowed. exposedHeaders
        // lets the fetch read ETag/Content-Length/Content-Type off the response.
        cors: [
          {
            allowedOrigins: [
              requireUploadOrigin(props.allowedOrigin, "StorageStack"),
            ],
            allowedMethods: [
              s3.HttpMethods.GET,
              s3.HttpMethods.HEAD,
              s3.HttpMethods.PUT,
            ],
            allowedHeaders: ["*"],
            exposedHeaders: ["ETag", "Content-Length", "Content-Type"],
            maxAge: 3600,
          },
        ],
        ...bucketRetention(this.node),
      },
    );

    new ssm.StringParameter(this, "SsmAthenaResultsBucket", {
      parameterName: `${ssmPrefix}/query/athena-results-bucket`,
      stringValue: this.athenaResultsBucket.bucketName,
      description: "Athena query results S3 bucket name",
    });

    new ssm.StringParameter(this, "SsmAthenaSpillBucket", {
      parameterName: `${ssmPrefix}/query/athena-spill-bucket`,
      stringValue: this.athenaSpillBucket.bucketName,
      description: "Athena federated connector spill S3 bucket name",
    });

    new ssm.StringParameter(this, "SsmOpensearchEndpoint", {
      parameterName: `${ssmPrefix}/opensearch/endpoint`,
      stringValue: this.opensearchEndpoint,
      description: vectorStoreText.endpoint,
    });

    new ssm.StringParameter(this, "SsmOpensearchCollectionName", {
      parameterName: `${ssmPrefix}/opensearch/collection-name`,
      stringValue: this.opensearchCollectionName,
      description: vectorStoreText.name,
    });

    new ssm.StringParameter(this, "SsmOpensearchCollectionArn", {
      parameterName: `${ssmPrefix}/opensearch/collection-arn`,
      stringValue: this.opensearchCollectionArn,
      description: vectorStoreText.arn,
    });

    // ── Downloads through the entry ─────────────────────────────────
    // The ontology engine hands out one-time download tickets, written under
    // download-tickets/ in this bucket and redeemed by the entry
    // (docs/cn/interfaces/api-auth.md §7).
    const artifacts = this.ontologyArtifactsBucket as s3.Bucket;
    addDownloadTicketLifecycle(artifacts);
    // Pages upload into this bucket with presigned URLs, which carry no size
    // limit. A custom ontology is staged under ontology-uploads/ and read once,
    // right after the upload, by the ingest; a week later nothing needs it.
    watchUploads(this, "OntologyUploadsStoredAlarm", {
      bucket: artifacts,
      alarmName: this.prefixed("ontology-artifacts-stored-size"),
      storedGibThreshold: 50,
      staging: { prefix: "ontology-uploads/", days: 7 },
    });
    // The entry's permissions and parameter, when the entry's role is known
    // (always, in the app; a stack built alone in a test has none).
    if (props.entryRole) {
      grantToEntryRole(
        this,
        "EntryOntologyDownloads",
        props.entryRole,
        entryDownloadStoreStatements("ontology", artifacts.bucketArn),
      );
      registerEntryBackends(this, "EntryBackends", {
        downloadBucketOntology: artifacts.bucketName,
      });
    }

    // ── CfnOutputs ──────────────────────────────────────────────────
    new cdk.CfnOutput(this, "NeptuneClusterEndpointOutput", {
      value: this.neptuneClusterEndpoint,
      description: "Neptune cluster writer endpoint",
    });

    new cdk.CfnOutput(this, "NeptunePortOutput", {
      value: String(this.neptunePort),
      description: "Neptune port",
    });

    new cdk.CfnOutput(this, "OpenSearchEndpointOutput", {
      value: this.opensearchEndpoint,
      description: vectorStoreText.endpoint,
    });

    new cdk.CfnOutput(this, "OpenSearchCollectionNameOutput", {
      value: this.opensearchCollectionName,
      description: vectorStoreText.name,
    });

    new cdk.CfnOutput(this, "AthenaResultsBucketOutput", {
      value: this.athenaResultsBucket.bucketName,
      description: "Athena query results bucket",
    });

    new cdk.CfnOutput(this, "AthenaSpillBucketOutput", {
      value: this.athenaSpillBucket.bucketName,
      description: "Athena federated connector spill bucket",
    });
  }

  /**
   * The managed OpenSearch Service domain.
   *
   * It sits behind the network stack's vector-store security group, which
   * already admits the three consumer groups (ECS tasks, Lambda functions, the
   * serve runtime), so no stack needs a new rule. Its resource policy denies
   * every principal outside this deployment; operators who must reach it from
   * inside the VPC are named with
   * `-c opensearch_operator_principal_arns=<arn>,<arn>`.
   */
  private createVectorDomain(network: NetworkStack): {
    endpoint: string;
    name: string;
    arn: string;
  } {
    const operatorPrincipalArns = this.operatorPrincipalArns();
    // Both have a default in the construct. They can be set from context because
    // which values a region accepts is only known when the domain is created
    // (docs/cn/interfaces/vector-store.md §9 item 2).
    const tlsSecurityPolicy = this.contextMatching(
      "opensearch_tls_security_policy",
      /^Policy-Min-TLS-1-2-[A-Za-z0-9-]+$/,
      "a TLS 1.2 (or later) security policy name, such as Policy-Min-TLS-1-2-2019-07",
    );
    const engineVersion = this.contextMatching(
      "opensearch_engine_version",
      /^OpenSearch_\d+\.\d+$/,
      "an engine version such as OpenSearch_2.19",
    );
    const domain = new OpenSearchDomain(this, "VectorDomain", {
      vpc: network.vpc,
      securityGroup: network.aossSecurityGroup,
      ...(tlsSecurityPolicy && { tlsSecurityPolicy }),
      ...(engineVersion && { engineVersion }),
      ...(operatorPrincipalArns.length > 0 && {
        principalRestriction: { operatorPrincipalArns },
      }),
    });
    return {
      endpoint: domain.endpoint,
      name: domain.indexPrefix,
      arn: domain.domainArn,
    };
  }

  /** A context value that must match `pattern`; undefined when unset or blank. */
  private contextMatching(
    key: string,
    pattern: RegExp,
    expected: string,
  ): string | undefined {
    const raw: unknown = this.node.tryGetContext(key);
    const value = raw === undefined || raw === null ? "" : String(raw).trim();
    if (value === "") return undefined;
    if (!pattern.test(value)) {
      throw new Error(`${key} must be ${expected}, got "${value}"`);
    }
    return value;
  }

  /** `opensearch_operator_principal_arns`: comma-separated IAM role or user ARNs (patterns allowed). */
  private operatorPrincipalArns(): string[] {
    const raw: unknown = this.node.tryGetContext(
      "opensearch_operator_principal_arns",
    );
    const arns = String(raw ?? "")
      .split(",")
      .map((arn) => arn.trim())
      .filter((arn) => arn.length > 0);
    // The list goes into the domain policy's ArnNotLike on aws:PrincipalArn
    // (which is the role or user ARN, never a session ARN). An entry that
    // matches every principal would make the Deny exclude nobody, so each must
    // name a role or a user of one account in this partition, and may not
    // start its name with a wildcard.
    const pattern = new RegExp(
      `^arn:${this.switches.partition}:iam::\\d{12}:(role|user)/[^*?\\s][^\\s]*$`,
    );
    for (const arn of arns) {
      if (!pattern.test(arn)) {
        throw new Error(
          "opensearch_operator_principal_arns must be a comma-separated list of role or user ARNs " +
            `(arn:${this.switches.partition}:iam::<12-digit account>:role/<name> or :user/<name>, ` +
            `the name not starting with a wildcard), got "${arn}"`,
        );
      }
    }
    return arns;
  }
}
