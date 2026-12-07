// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The vector store: an Amazon OpenSearch Service domain inside the VPC.
 *
 * What the construct fixes, so no caller can get it wrong:
 *
 *  - VPC access only. A VPC domain has no public endpoint and cannot be given
 *    one later; the subnets must be private.
 *  - Encryption at rest and between nodes; HTTPS only, TLS 1.2+ with forward
 *    secrecy.
 *  - Access by IAM only. The domain policy allows `es:ESHttp*` to principals of
 *    this account, which makes the domain reject unsigned requests, and denies
 *    every principal that is not one of the deployment's roles or a listed
 *    operator. What a role may do is decided by its own identity policy (the
 *    `grant*` helpers below): HTTP methods on its own index patterns, never a
 *    cluster-administration path. No fine-grained access control, no internal
 *    users.
 *  - A security group that admits only the consumers it is told about, on 443.
 *
 * It is an L1 `CfnDomain` on purpose. The L2 `Domain` applies access policies
 * through a custom-resource Lambda; with an explicit domain name the policy's
 * resource ARN is known up front, so the L1 needs no custom resource.
 *
 * Interface for the stacks that wire it in: docs/cn/interfaces/vector-store.md.
 */

import { createHash } from "crypto";
import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as kms from "aws-cdk-lib/aws-kms";
import * as logs from "aws-cdk-lib/aws-logs";
import * as opensearch from "aws-cdk-lib/aws-opensearchservice";
import { Construct, Node } from "constructs";
import { prefixed, resolveContext } from "../../context";
import { resolveDataRetention } from "../../utils/environment-policy";
import { partitionOf } from "../../utils/partition";

/** Longest and shortest name OpenSearch Service accepts for a domain. */
export const OPENSEARCH_DOMAIN_NAME_MAX_LENGTH = 28;
const DOMAIN_NAME_PATTERN = /^[a-z][a-z0-9-]{2,27}$/;

/** Highest OpenSearch version offered in cn-northwest-1. */
export const DEFAULT_ENGINE_VERSION = "OpenSearch_3.9";
/**
 * One small node for evaluation. 4 GiB of RAM: a 2 GiB heap and room for about
 * 231,000 1024-dimension HNSW vectors (see `estimateHnswVectorCapacity`).
 * `t3.small.search` halves both and leaves a 1 GiB heap for bulk writes.
 */
export const DEFAULT_DATA_NODE_INSTANCE_TYPE = "t3.medium.search";
export const DEFAULT_VOLUME_SIZE_GIB = 20;
/** TLS 1.2 to 1.3 with perfect-forward-secrecy cipher suites. */
export const DEFAULT_TLS_SECURITY_POLICY = "Policy-Min-TLS-1-2-PFS-2023-10";

const HTTPS_PORT = 443;
/** Index families the GraphRAG document path creates per tenant. */
export const GRAPHRAG_INDEX_PATTERNS = ["chunk_*", "topic_*", "statement_*"];

/**
 * `prefixed(name)` as a domain name: lowercase, at most 28 characters. A name
 * that fits is returned unchanged; a longer one keeps its leading characters
 * and ends in a short hash of the full name, so it stays unique and stable per
 * deployment.
 */
export function opensearchDomainName(node: Node, name: string): string {
  const full = prefixed(node, name).toLowerCase();
  if (full.length <= OPENSEARCH_DOMAIN_NAME_MAX_LENGTH) {
    return full;
  }
  const hash = createHash("sha256").update(full).digest("hex").slice(0, 6);
  const head = full
    .slice(0, OPENSEARCH_DOMAIN_NAME_MAX_LENGTH - hash.length - 1)
    .replace(/-+$/, "");
  return `${head}-${hash}`;
}

/**
 * How many vectors a data node can hold in native HNSW graphs.
 *
 * OpenSearch documents `1.1 * (4 * dimension + 8 * m)` bytes per vector.
 * OpenSearch Service gives half of the RAM to the JVM heap (at most 32 GiB)
 * and lets k-NN use `knn.memory.circuit_breaker.limit` (50 %) of the rest. A
 * replica holds a second copy of every graph.
 */
export function estimateHnswVectorCapacity(
  ramGiB: number,
  options: {
    dimension?: number;
    m?: number;
    replicas?: number;
    circuitBreakerLimit?: number;
  } = {},
): number {
  const {
    dimension = 1024,
    m = 16,
    replicas = 0,
    circuitBreakerLimit = 0.5,
  } = options;
  const ramBytes = ramGiB * 1024 ** 3;
  const heapBytes = Math.min(ramBytes / 2, 32 * 1024 ** 3);
  const graphBytes = (ramBytes - heapBytes) * circuitBreakerLimit;
  const bytesPerVector = 1.1 * (4 * dimension + 8 * m);
  return Math.floor(graphBytes / bytesPerVector / (1 + replicas));
}

/**
 * What a principal may do on the domain. Every kind is limited to the index
 * patterns given; none includes a cluster-administration path.
 *
 *  - `read`: search and describe. `GET`/`HEAD` on the indexes, `POST` only to
 *    `<index>/_search`, `GET /` (cluster name and version; the search proxy's
 *    health check).
 *  - `readWrite`: `read` plus create/delete index and write/delete documents on
 *    the indexes, `POST /_bulk` and `GET /_cat/indices` (kg-build's health
 *    check). `_bulk` names its indexes in the request body, so IAM cannot hold
 *    a bulk writer to its patterns; that is the one known gap.
 *  - `deleteIndex`: `HEAD` and `DELETE` on the index itself, nothing below it
 *    (namespace deletion).
 *  - `health`: `GET /_cluster/health` (the system-health Lambda).
 *
 * The cluster-level paths COA's code needs are exactly: `GET /`, `POST /_bulk`,
 * `GET /_cat/indices`, `GET /_cluster/health`.
 */
export type VectorIndexAccess = "read" | "readWrite" | "deleteIndex" | "health";

export interface VectorIndexGrant {
  /** ARN of the domain (`arn:<partition>:es:<region>:<account>:domain/<name>`). */
  readonly domainArn: string;
  readonly access: VectorIndexAccess;
  /**
   * Index names or prefix patterns (`chunk_*`, `<indexPrefix>-*`). Required
   * for every access but `health`. A pattern starts with a letter or digit, so
   * it can never cover a `_`-prefixed cluster path, and may end in one `*`.
   */
  readonly indexPatterns?: string[];
}

/** `name` or `name*`: no leading `_` or `*`, no `/`, no `,`, one trailing wildcard at most. */
const INDEX_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_.-]*\*?$/;

/**
 * Request paths that would let a permitted pattern reach another index:
 * OpenSearch accepts comma-separated lists and wildcards as the index part of
 * a path (`DELETE /chunk_a,other-index`, `DELETE /chunk_*`), and an IAM `*`
 * matches both. COA addresses exactly one concrete index per request, so every
 * grant carries a `Deny` for any path that contains a comma or an asterisk,
 * plain or percent-encoded. `${*}` is IAM's spelling of a literal asterisk.
 */
function multiIndexExpressionResources(domainArn: string): string[] {
  return ["*,*", "*%2C*", "*%2c*", "*${*}*", "*%2A*", "*%2a*"].map(
    (expression) => `${domainArn}/${expression}`,
  );
}

function indexResources(domainArn: string, patterns: string[]): string[] {
  return patterns.flatMap((pattern) =>
    // An IAM `*` also matches `/`, so `chunk_*` covers `chunk_x/_mapping`; an
    // exact name needs its sub-paths spelled out.
    pattern.endsWith("*")
      ? [`${domainArn}/${pattern}`]
      : [`${domainArn}/${pattern}`, `${domainArn}/${pattern}/*`],
  );
}

/** The identity-policy statements for one kind of access to the domain. */
export function vectorIndexPolicyStatements(
  grant: VectorIndexGrant,
): iam.PolicyStatement[] {
  const { domainArn, access } = grant;
  const allow = (actions: string[], resources: string[]) =>
    new iam.PolicyStatement({ effect: iam.Effect.ALLOW, actions, resources });
  const deny = (resources: string[]) =>
    new iam.PolicyStatement({
      effect: iam.Effect.DENY,
      actions: ["es:ESHttp*"],
      resources,
    });

  if (access === "health") {
    return [allow(["es:ESHttpGet"], [`${domainArn}/_cluster/health`])];
  }

  const patterns = grant.indexPatterns ?? [];
  if (patterns.length === 0) {
    throw new Error(
      `A "${access}" grant needs at least one index pattern, such as "chunk_*"; there is no grant on every index`,
    );
  }
  for (const pattern of patterns) {
    // A pattern built from a deploy-time value (the index prefix read from
    // SSM) cannot be checked at synth.
    if (!cdk.Token.isUnresolved(pattern) && !INDEX_PATTERN.test(pattern)) {
      throw new Error(
        `Invalid index pattern ${JSON.stringify(pattern)}: use an index name or a prefix pattern such as "chunk_*"`,
      );
    }
  }
  const indexes = indexResources(domainArn, patterns);
  // `GET /`. The path after the domain name is appended to the ARN; both
  // spellings of the empty path are listed.
  const root = [domainArn, `${domainArn}/`];
  const oneIndexPerRequest = deny(multiIndexExpressionResources(domainArn));

  switch (access) {
    case "read":
      return [
        allow(["es:ESHttpGet", "es:ESHttpHead"], [...root, ...indexes]),
        allow(
          ["es:ESHttpPost"],
          patterns.map((pattern) => `${domainArn}/${pattern}/_search`),
        ),
        oneIndexPerRequest,
      ];
    case "readWrite":
      return [
        allow(
          [
            "es:ESHttpGet",
            "es:ESHttpHead",
            "es:ESHttpPost",
            "es:ESHttpPut",
            "es:ESHttpDelete",
          ],
          indexes,
        ),
        allow(["es:ESHttpPost"], [`${domainArn}/_bulk`]),
        allow(["es:ESHttpGet"], [...root, `${domainArn}/_cat/indices`]),
        oneIndexPerRequest,
      ];
    case "deleteIndex":
      return [
        allow(
          ["es:ESHttpHead", "es:ESHttpDelete"],
          patterns.map((pattern) => `${domainArn}/${pattern}`),
        ),
        // Whole indexes only: nothing below an index (documents, settings),
        // and no list or wildcard that could name a second index.
        deny([`${domainArn}/*/*`, ...multiIndexExpressionResources(domainArn)]),
      ];
  }
}

/** Attach `vectorIndexPolicyStatements(grant)` to a role, function or task. */
export function grantVectorIndexAccess(
  grantee: iam.IGrantable,
  grant: VectorIndexGrant,
): void {
  for (const statement of vectorIndexPolicyStatements(grant)) {
    grantee.grantPrincipal.addToPrincipalPolicy(statement);
  }
}

/**
 * Which principals may use the domain at all. In one account an identity
 * policy alone can allow `es:ESHttp*`, so without this any role that holds
 * `es:*` (an administrator, another team's workload) and can reach the domain
 * through its security group can read and write it. With it the domain policy
 * carries an explicit `Deny` for every principal that is neither one of the
 * deployment's roles nor a listed operator, which restores the "named
 * principals only" property of OpenSearch Serverless data-access policies.
 */
export interface PrincipalRestriction {
  /**
   * Default `true`. Set `false` only in an account that holds nothing but
   * this deployment.
   */
  readonly enabled?: boolean;
  /**
   * Role-name patterns of the deployment's own roles. Default
   * `["<prefix>-<env>-*"]`: every role the stacks create, named by
   * CloudFormation after its stack (`<prefix>-<env>-<stack>-…`) or by
   * `prefixed()`.
   */
  readonly roleNamePatterns?: string[];
  /**
   * Principals outside the deployment that may still use the domain: full
   * ARNs or ARN patterns of roles or users (for example the role an operator
   * assumes to inspect an index from a host inside the VPC). Default none.
   */
  readonly operatorPrincipalArns?: string[];
}

/** CloudWatch log groups the domain publishes to; each is optional. */
export interface OpenSearchLogPublishing {
  /** Error logs of the OpenSearch application (`ES_APPLICATION_LOGS`). */
  readonly applicationLogGroup?: logs.ILogGroup;
  /** Search slow logs (`SEARCH_SLOW_LOGS`). */
  readonly searchSlowLogGroup?: logs.ILogGroup;
  /** Indexing slow logs (`INDEX_SLOW_LOGS`). */
  readonly indexSlowLogGroup?: logs.ILogGroup;
}

export interface OpenSearchDomainProps {
  /** VPC the domain lives in. */
  readonly vpc: ec2.IVpc;
  /**
   * Subnets for the domain's network interfaces; one per Availability Zone in
   * use is taken. Must be private. Default: the VPC's private subnets with
   * egress.
   */
  readonly vpcSubnets?: ec2.SubnetSelection;
  /**
   * Domain name, 3–28 characters, lowercase letters, digits and hyphens,
   * starting with a letter. Also the index prefix handed to consumers.
   * Default: `opensearchDomainName(node, "vector-store")`.
   */
  readonly domainName?: string;
  /**
   * Security group to attach instead of creating one, e.g. the network stack's
   * existing vector-store group, whose ingress rules then apply as they are.
   */
  readonly securityGroup?: ec2.ISecurityGroup;
  /** Security groups allowed to reach the domain on 443. */
  readonly consumerSecurityGroups?: ec2.ISecurityGroup[];
  /** `OpenSearch_<major>.<minor>`. Default `DEFAULT_ENGINE_VERSION`. */
  readonly engineVersion?: string;
  /** Data node instance type, `*.search`. Default `DEFAULT_DATA_NODE_INSTANCE_TYPE`. */
  readonly dataNodeInstanceType?: string;
  /** Number of data nodes. Default 1. */
  readonly dataNodeCount?: number;
  /**
   * Availability Zones to spread the data nodes over (1–3). Default 1 for a
   * single node, otherwise 2. The node count must be a multiple of it.
   */
  readonly availabilityZoneCount?: number;
  /** gp3 volume per data node, GiB. Default `DEFAULT_VOLUME_SIZE_GIB`. */
  readonly volumeSizeGiB?: number;
  /** Customer-managed key for encryption at rest. Default: the AWS-owned service key. */
  readonly encryptionKey?: kms.IKey;
  /** Default `DEFAULT_TLS_SECURITY_POLICY`. */
  readonly tlsSecurityPolicy?: string;
  /** Default: the deployment's `data_retention` (kept unless the deployment is declared ephemeral). */
  readonly removalPolicy?: cdk.RemovalPolicy;
  /**
   * Explicit `Deny` for principals outside the deployment. On by default.
   */
  readonly principalRestriction?: PrincipalRestriction;
  /**
   * Publish domain logs to CloudWatch Logs. Off by default. The construct
   * does not create the CloudWatch Logs resource policy that lets
   * the OpenSearch Service principal write to these groups: an account has ten such
   * policies per region, shared by every team in it, so the caller decides
   * whether to add one or extend an existing one. Without it domain creation
   * fails with a message naming the log group.
   */
  readonly logPublishing?: OpenSearchLogPublishing;
}

export class OpenSearchDomain extends Construct {
  public readonly domain: opensearch.CfnDomain;
  public readonly domainName: string;
  /** `arn:<partition>:es:<region>:<account>:domain/<name>`. */
  public readonly domainArn: string;
  /** `https://<vpc endpoint host>`, the shape of a collection's endpoint. */
  public readonly endpoint: string;
  /** Prefix of the ontology and metric index names; equals the domain name. */
  public readonly indexPrefix: string;
  /** `<indexPrefix>-*`: the per-namespace ontology and metric indexes. */
  public readonly namespaceIndexPattern: string;
  public readonly securityGroup: ec2.ISecurityGroup;

  constructor(scope: Construct, id: string, props: OpenSearchDomainProps) {
    super(scope, id);
    const stack = cdk.Stack.of(this);

    this.domainName =
      props.domainName ?? opensearchDomainName(this.node, "vector-store");
    if (!DOMAIN_NAME_PATTERN.test(this.domainName)) {
      throw new Error(
        `domainName ${JSON.stringify(this.domainName)} is not a valid OpenSearch Service domain name: ` +
          "3-28 characters, lowercase letters, digits and hyphens, starting with a letter",
      );
    }
    this.indexPrefix = this.domainName;
    this.namespaceIndexPattern = `${this.indexPrefix}-*`;

    const engineVersion = props.engineVersion ?? DEFAULT_ENGINE_VERSION;
    if (!/^OpenSearch_\d+\.\d+$/.test(engineVersion)) {
      throw new Error(
        `engineVersion ${JSON.stringify(engineVersion)} must look like "OpenSearch_3.9"`,
      );
    }
    const instanceType =
      props.dataNodeInstanceType ?? DEFAULT_DATA_NODE_INSTANCE_TYPE;
    if (!/^[a-z0-9]+\.[a-z0-9]+\.search$/.test(instanceType)) {
      throw new Error(
        `dataNodeInstanceType ${JSON.stringify(instanceType)} must be an OpenSearch Service instance type such as "t3.medium.search"`,
      );
    }
    const nodeCount = props.dataNodeCount ?? 1;
    if (!Number.isInteger(nodeCount) || nodeCount < 1) {
      throw new Error(
        `dataNodeCount must be a positive integer, got ${nodeCount}`,
      );
    }
    const zoneCount = props.availabilityZoneCount ?? (nodeCount >= 2 ? 2 : 1);
    if (![1, 2, 3].includes(zoneCount)) {
      throw new Error(
        `availabilityZoneCount must be 1, 2 or 3, got ${zoneCount}`,
      );
    }
    if (nodeCount % zoneCount !== 0) {
      throw new Error(
        `dataNodeCount (${nodeCount}) must be a multiple of the ${zoneCount} Availability Zones it is spread over`,
      );
    }
    const volumeSize = props.volumeSizeGiB ?? DEFAULT_VOLUME_SIZE_GIB;
    if (!Number.isInteger(volumeSize) || volumeSize < 10) {
      throw new Error(
        `volumeSizeGiB must be an integer of at least 10, got ${volumeSize}`,
      );
    }

    const subnets = this.pickSubnets(props, zoneCount);

    this.securityGroup =
      props.securityGroup ??
      new ec2.SecurityGroup(this, "SecurityGroup", {
        vpc: props.vpc,
        description: `OpenSearch vector store ${this.domainName} - HTTPS from authorized components only`,
        // The domain answers requests; it does not open connections.
        allowAllOutbound: false,
      });
    (props.consumerSecurityGroups ?? []).forEach((consumer, index) =>
      this.allowConnectionsFrom(this, `ConsumerIngress${index}`, consumer),
    );

    const partition = partitionOf(this);
    this.domainArn = `arn:${partition}:es:${stack.region}:${stack.account}:domain/${this.domainName}`;

    this.domain = new opensearch.CfnDomain(this, "Domain", {
      domainName: this.domainName,
      engineVersion,
      clusterConfig: {
        instanceType,
        instanceCount: nodeCount,
        dedicatedMasterEnabled: false,
        zoneAwarenessEnabled: zoneCount > 1,
        ...(zoneCount > 1
          ? { zoneAwarenessConfig: { availabilityZoneCount: zoneCount } }
          : {}),
        // T3 instances cannot run Multi-AZ with standby, and it needs three zones.
        multiAzWithStandbyEnabled: false,
      },
      ebsOptions: { ebsEnabled: true, volumeType: "gp3", volumeSize },
      vpcOptions: {
        subnetIds: subnets.map((subnet) => subnet.subnetId),
        securityGroupIds: [this.securityGroup.securityGroupId],
      },
      encryptionAtRestOptions: {
        enabled: true,
        ...(props.encryptionKey ? { kmsKeyId: props.encryptionKey.keyId } : {}),
      },
      nodeToNodeEncryptionOptions: { enabled: true },
      domainEndpointOptions: {
        enforceHttps: true,
        tlsSecurityPolicy:
          props.tlsSecurityPolicy ?? DEFAULT_TLS_SECURITY_POLICY,
      },
      // Naming an IAM principal (not "*") is what makes the domain require a
      // SigV4 signature. The account is named rather than each consumer role so
      // that this stack does not depend on the stacks that create those roles;
      // an account principal delegates the decision to identity policies.
      accessPolicies: {
        Version: "2012-10-17",
        Statement: [
          {
            Effect: "Allow",
            Principal: { AWS: `arn:${partition}:iam::${stack.account}:root` },
            Action: "es:ESHttp*",
            Resource: `${this.domainArn}/*`,
          },
          ...this.principalRestrictionStatements(props, partition),
        ],
      },
      ...this.logPublishingOptions(props.logPublishing),
    });

    this.domain.applyRemovalPolicy(
      props.removalPolicy ?? resolveDataRetention(this.node).removalPolicy,
    );

    this.endpoint = `https://${this.domain.attrDomainEndpoint}`;
  }

  /**
   * The `Deny` for principals outside the deployment. `ArnNotLike` on
   * `aws:PrincipalArn` is also true for a request with no principal at all,
   * so an unsigned request is denied by this statement as well.
   */
  private principalRestrictionStatements(
    props: OpenSearchDomainProps,
    partition: string,
  ): object[] {
    const restriction = props.principalRestriction ?? {};
    if (restriction.enabled === false) {
      return [];
    }
    const stack = cdk.Stack.of(this);
    const { prefix, envName } = resolveContext(this.node);
    const rolePatterns = restriction.roleNamePatterns ?? [
      `${prefix}-${envName}-*`,
    ];
    if (rolePatterns.length === 0) {
      throw new Error(
        "principalRestriction.roleNamePatterns must name at least one pattern; an empty list would deny every consumer",
      );
    }
    for (const pattern of rolePatterns) {
      if (!/^[A-Za-z0-9+=,.@_-]+\*?$/.test(pattern) || pattern === "*") {
        throw new Error(
          `Invalid role-name pattern ${JSON.stringify(pattern)}: use a role name or a prefix ending in "*"`,
        );
      }
    }
    return [
      {
        Sid: "DenyPrincipalsOutsideTheDeployment",
        Effect: "Deny",
        Principal: { AWS: "*" },
        Action: "es:ESHttp*",
        Resource: `${this.domainArn}/*`,
        Condition: {
          ArnNotLike: {
            "aws:PrincipalArn": [
              ...rolePatterns.map(
                (pattern) =>
                  `arn:${partition}:iam::${stack.account}:role/${pattern}`,
              ),
              ...(restriction.operatorPrincipalArns ?? []),
            ],
          },
        },
      },
    ];
  }

  private logPublishingOptions(
    publishing: OpenSearchLogPublishing | undefined,
  ): { logPublishingOptions?: Record<string, object> } {
    const groups: Array<[string, logs.ILogGroup | undefined]> = [
      ["ES_APPLICATION_LOGS", publishing?.applicationLogGroup],
      ["SEARCH_SLOW_LOGS", publishing?.searchSlowLogGroup],
      ["INDEX_SLOW_LOGS", publishing?.indexSlowLogGroup],
    ];
    const options: Record<string, object> = {};
    for (const [logType, group] of groups) {
      if (group) {
        options[logType] = {
          enabled: true,
          cloudWatchLogsLogGroupArn: group.logGroupArn,
        };
      }
    }
    return Object.keys(options).length > 0
      ? { logPublishingOptions: options }
      : {};
  }

  /** One private subnet per Availability Zone, `zoneCount` of them. */
  private pickSubnets(
    props: OpenSearchDomainProps,
    zoneCount: number,
  ): ec2.ISubnet[] {
    const selected = props.vpc.selectSubnets(
      props.vpcSubnets ?? { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
    ).subnets;
    const publicIds = new Set(props.vpc.publicSubnets.map((s) => s.subnetId));
    const zones = new Set<string>();
    const picked: ec2.ISubnet[] = [];
    for (const subnet of selected) {
      if (publicIds.has(subnet.subnetId)) {
        throw new Error(
          "The vector-store domain must not be placed in a public subnet; select private subnets",
        );
      }
      if (picked.length < zoneCount && !zones.has(subnet.availabilityZone)) {
        zones.add(subnet.availabilityZone);
        picked.push(subnet);
      }
    }
    if (picked.length < zoneCount) {
      throw new Error(
        `The vector-store domain needs ${zoneCount} subnets in different Availability Zones, the selection has ${picked.length}`,
      );
    }
    return picked;
  }

  /**
   * Admit `peer` on 443. The rule is an L1 resource created in `scope`, so a
   * consumer stack can add its own group without the domain's stack depending
   * on it. The peer needs its own egress to the VPC on 443, which every
   * current consumer already has.
   */
  public allowConnectionsFrom(
    scope: Construct,
    id: string,
    peer: ec2.ISecurityGroup,
    description = "HTTPS to the OpenSearch vector store",
  ): ec2.CfnSecurityGroupIngress {
    return new ec2.CfnSecurityGroupIngress(scope, id, {
      groupId: this.securityGroup.securityGroupId,
      ipProtocol: "tcp",
      fromPort: HTTPS_PORT,
      toPort: HTTPS_PORT,
      sourceSecurityGroupId: peer.securityGroupId,
      description,
    });
  }

  /** Search and describe (the search proxy, the serve runtime). */
  public grantIndexRead(
    grantee: iam.IGrantable,
    ...indexPatterns: string[]
  ): void {
    this.grant(grantee, "read", indexPatterns);
  }

  /** Create, write, search, delete (ontology engine, metric service, kg-build). */
  public grantIndexReadWrite(
    grantee: iam.IGrantable,
    ...indexPatterns: string[]
  ): void {
    this.grant(grantee, "readWrite", indexPatterns);
  }

  /** Delete whole indexes (namespace deletion). */
  public grantIndexDelete(
    grantee: iam.IGrantable,
    ...indexPatterns: string[]
  ): void {
    this.grant(grantee, "deleteIndex", indexPatterns);
  }

  /** `GET /_cluster/health` (the system-health Lambda). */
  public grantHealthCheck(grantee: iam.IGrantable): void {
    this.grant(grantee, "health", []);
  }

  private grant(
    grantee: iam.IGrantable,
    access: VectorIndexAccess,
    indexPatterns: string[],
  ): void {
    grantVectorIndexAccess(grantee, {
      domainArn: this.domainArn,
      access,
      indexPatterns,
    });
  }
}
