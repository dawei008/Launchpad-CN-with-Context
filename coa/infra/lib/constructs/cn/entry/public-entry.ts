// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import { Platform } from "aws-cdk-lib/aws-ecr-assets";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as elbv2 from "aws-cdk-lib/aws-elasticloadbalancingv2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Construct } from "constructs";
import { resolvePreferIpv4BuildArgs } from "../../../context";
import { fromRoot } from "../../../paths";
import { grantGuardDutyAgentPull } from "../../../utils/guardduty-agent";
import { partitionOf } from "../../../utils/partition";
import { resolveDataRetention } from "../../../utils/environment-policy";
import { SCLConstruct } from "../../scl-construct";
import { assertJwksUri } from "../idp";
import { EntryAddress, isIpv4Address } from "./entry-address";
import {
  ENTRY_API_AUTH_ENV,
  EntryApiAuth,
  EntryDownloadStore,
  entryApiInvokeStatements,
  entryAuthorizerInvokeStatements,
  entryDownloadStoreStatements,
} from "./entry-api-auth";
import {
  AdditionalServerCertificate,
  EntryCertificate,
} from "./entry-certificate";
import { EntryParameterNames, entryParameterNames } from "./entry-contract";

/** Port the entry container listens on (TLS). Above 1024, so the process needs no privilege. */
export const ENTRY_CONTAINER_PORT = 8443;

/** Numeric user the entry process runs as (also in entry/Dockerfile). */
export const ENTRY_CONTAINER_USER = "10001";

/** Switches that exist for the entry's tests only. */
const FORBIDDEN_ENVIRONMENT = new Set([
  "ENTRY_ALLOW_PLAINTEXT",
  "ENTRY_ALLOW_INSECURE_BACKENDS",
]);
/** Variables the construct sets itself. */
const RESERVED_ENVIRONMENT = new Set([
  "ENTRY_PUBLIC_ORIGIN",
  "ENTRY_LISTEN_HOST",
  "ENTRY_LISTEN_PORT",
  "AWS_REGION",
  "ENTRY_TLS_SECRET_ARN",
  "ENTRY_TLS_CERT_FILE",
  "ENTRY_TLS_KEY_FILE",
  "ENTRY_TLS_CERTIFICATE_FINGERPRINT",
  "ENTRY_SSM_PREFIX",
  "ENTRY_CA_CERTIFICATE_PARAMETER",
  "ENTRY_SITE_BUCKET",
  "ENTRY_SITE_DIR",
  "ENTRY_SITE_LOCAL_DIR",
  "ENTRY_SHARED_ADDRESSES",
  "ENTRY_IDP_ORIGIN",
  "ENTRY_OIDC_ISSUER",
  "ENTRY_OIDC_MCP_AUDIENCES",
  "ENTRY_OIDC_CONSOLE_AUDIENCE",
  "ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES",
  "ENTRY_OIDC_CONSOLE_ADDRESSES",
  "ENTRY_OIDC_JWKS_URI",
  "ENTRY_OIDC_INTERNAL_JWKS_DOMAINS",
  "ENTRY_OIDC_USERINFO_URL",
  "ENTRY_OIDC_ONLINE_CHECK",
  "ENTRY_AGENTCORE_ENDPOINT",
  "ENTRY_API_AUTH",
  "ENTRY_LAMBDA_ENDPOINT",
  "ENTRY_API_CONNECT_URL",
]);

/**
 * The token of the user of a request the Launchpad console's host forwards: an
 * access token of the console's client with the console audience
 * (docs/cn/interfaces/entry.md).
 */
export interface EntryConsoleTokens {
  /** Audience such a token names in `aud` (`coa-console`). */
  readonly audience: string;
  /** Clients such a token may have been issued to (`azp`): the console's login client. */
  readonly authorizedParties: string[];
  /**
   * Addresses such a token may arrive from: the console host's own, as the entry
   * sees the peer. Empty: no console token is accepted (the host does not exist
   * yet). IPv4 literals.
   */
  readonly addresses: string[];
  /**
   * The identity provider's `userinfo` endpoint: every such token is confirmed
   * there (200 good, 401 not). Its address is given, not built: the bundled
   * provider's is `idp.internalUserinfoUrl`; another provider's is the
   * `userinfo_endpoint` of its discovery document. Required unless
   * `onlineCheck` is `false`.
   */
  readonly userinfoUrl?: string;
  /**
   * `false`: the provider is not asked, because its `userinfo` says nothing
   * about a disabled account. A token is then good until it expires (at most
   * fifteen minutes), and the entry says so when it starts. Default: asked.
   */
  readonly onlineCheck?: boolean;
}

/** Token verification settings of the entry (interfaces/entry.md §6). */
export interface EntryTokenVerification {
  /** Public issuer, exactly as the identity provider writes it into `iss`; compared as a string. */
  readonly issuerUrl: string;
  /**
   * Client ids accepted in `aud` on the MCP endpoint: the ID token a person's own
   * MCP client presents. Default: none (the endpoint answers 503).
   */
  readonly mcpClientIds?: string[];
  /**
   * What is accepted for the API, the question service and downloads. Default:
   * nothing (those routes answer 503 for a request that needs a user).
   */
  readonly console?: EntryConsoleTokens;
  /**
   * JWKS URL of the identity provider inside the VPC (`idp.internalJwksUri`, its
   * JWKS-only listener). One value; the entry needs `idp.allowJwksFrom(entry)` for
   * it, separately from `idp.allowFrom(entry)` for forwarding `/idp/…`.
   */
  readonly jwksUri: string;
  /**
   * Domain under which a plain-`http` `jwksUri` is accepted (`idp.internalJwksDomain`,
   * the Cloud Map namespace). Without it the entry accepts an `http` JWKS URL only
   * for a private address and refuses to start otherwise.
   */
  readonly internalJwksDomain?: string;
}

/**
 * The same rules the entry applies when it starts (`coa_entry.config`), at synth:
 * a mistake stops the synth instead of every task.
 */
function assertTokenVerification(
  verification: EntryTokenVerification | undefined,
): void {
  if (!verification) return;
  const mcp = verification.mcpClientIds ?? [];
  const console_ = verification.console;
  const word = (value: string) => /^[^\s,]+$/.test(value);
  if (mcp.length === 0 && !console_) {
    throw new Error(
      "PublicEntry.tokenVerification names neither an MCP client (mcpClientIds) nor the console's tokens (console)",
    );
  }
  if (!mcp.every(word)) {
    throw new Error(
      "PublicEntry.tokenVerification.mcpClientIds: a client id is one word without a comma",
    );
  }
  if (!console_) return;
  if (!word(console_.audience)) {
    throw new Error(
      "PublicEntry.tokenVerification.console.audience must be one word without a comma",
    );
  }
  if (
    console_.authorizedParties.length === 0 ||
    !console_.authorizedParties.every(word)
  ) {
    throw new Error(
      "PublicEntry.tokenVerification.console.authorizedParties must name at least one client: the audience " +
        "alone does not say which client's tokens are the console's",
    );
  }
  if (mcp.includes(console_.audience)) {
    throw new Error(
      `PublicEntry.tokenVerification: "${console_.audience}" is both the console's audience and an MCP client id; ` +
        "a person's MCP client would then be a console, and the reverse",
    );
  }
  for (const address of console_.addresses) {
    if (!cdk.Token.isUnresolved(address) && !isIpv4Address(address)) {
      throw new Error(
        `PublicEntry.tokenVerification.console.addresses must be IPv4 addresses, got "${address}"`,
      );
    }
  }
  const asked = console_.onlineCheck !== false;
  if (asked && !console_.userinfoUrl) {
    throw new Error(
      "PublicEntry.tokenVerification.console needs userinfoUrl: every console token is confirmed with the " +
        "identity provider. For a provider that cannot be asked, say so with onlineCheck: false",
    );
  }
  if (!asked && console_.userinfoUrl) {
    throw new Error(
      "PublicEntry.tokenVerification.console: userinfoUrl is given and onlineCheck is false; one of the two is a mistake",
    );
  }
}

/** Properties for {@link PublicEntry}. */
export interface PublicEntryProps {
  /** VPC with at least one public subnet and one private subnet with egress in the same availability zone. */
  readonly vpc: ec2.IVpc;
  /** The Elastic IP and origin of the entry. */
  readonly address: EntryAddress;
  /**
   * Availability zone of the load balancer and the task. The load balancer has a
   * single node (one Elastic IP), and a network load balancer only reaches targets
   * in its own zones. Default: the zone of the VPC's first public subnet.
   */
  readonly availabilityZone?: string;
  /**
   * Address of the identity provider inside the VPC, e.g. `http://idp.<namespace>:8080`
   * (`SelfHostedIdp.internalOrigin`, Keycloak's own port: the entry and the
   * initializer are the only callers admitted to it). Only a deployment that brings
   * its own identity provider has one; without it nothing exists under `/idp/` (404).
   */
  readonly idpOrigin?: string;
  /** Without it `/agentcore/…` answers 503 (fail closed). */
  readonly tokenVerification?: EntryTokenVerification;
  /**
   * Source addresses that carry many users at once: the Launchpad console's
   * host, which forwards every console user's request to the entry. The entry
   * lets such an address hold half of each total it otherwise shares out per
   * address (open connections, request-body bytes, writes without their
   * client) instead of one address's share; `entry/src/coa_entry/networks.py`.
   * IPv4 addresses as the entry sees the peer. Default: none.
   */
  readonly sharedAddresses?: string[];
  /** CIDR ranges that may reach the public port. Default: `0.0.0.0/0`. */
  readonly allowedCidrs?: string[];
  /** The certificate construct. Default: created here with the address's IP as subject alternative name. */
  readonly certificate?: EntryCertificate;
  /**
   * Generation of the server certificates (the entry's and the additional ones):
   * a changed value issues new ones from the same authority. Only with the
   * default `certificate`. Default: `1`.
   */
  readonly certificateGeneration?: string;
  /**
   * Generation of the authority: a changed value replaces it, and every client
   * must import the new CA certificate ({@link EntryCertificateProps.caGeneration}).
   * Only with the default `certificate`. Default: `1`.
   */
  readonly caGeneration?: string;
  /**
   * Server certificates for other endpoints, issued by the entry's authority
   * (see {@link AdditionalServerCertificate}). Only with the default
   * `certificate`. Default: none.
   */
  readonly additionalCertificates?: AdditionalServerCertificate[];
  /** ECS cluster. Default: a new cluster in `vpc`. */
  readonly cluster?: ecs.ICluster;
  /** Container image. Default: built from `entry/` as a Docker asset. */
  readonly image?: ecs.ContainerImage;
  /** CPU architecture of the task and of the default image. Default: X86_64 (no emulation on an x86 build host). */
  readonly cpuArchitecture?: ecs.CpuArchitecture;
  /**
   * Memory of the entry task in MiB. Default 4096,
   * the largest size Fargate offers for 512 CPU units: with the entry's
   * default limits the worst cases sum to about 2.8–2.9 GiB of resident
   * memory sustained and 3.2 GiB at their peak, measured
   * (interfaces/entry.md §14.6); 2000 TLS connections alone are about
   * 640 MiB. Must be 1024, 2048, 3072 or 4096, and not below 4096 unless
   * the connection cap or the body budgets are lowered with it
   * (`environment`). Nothing in the entry is sized from this value: more
   * memory is headroom, not more capacity.
   */
  readonly memoryLimitMiB?: number;
  /**
   * Additional plain environment variables for the entry container: the tuning
   * knobs of interfaces/entry.md §4. They cannot replace a variable this
   * construct sets, and the two test-only switches are refused.
   */
  readonly environment?: Record<string, string>;
  /**
   * How the task role may invoke runtimes.
   * - `"deployment-name-pattern"` (default): every runtime of this account and
   *   region whose name starts with `{prefix}_{env}_`. Needed while the entry is
   *   deployed before the runtimes exist; it also matches any other runtime with
   *   that name prefix.
   * - `"none"`: no grant here. The phase-two stack then calls
   *   {@link PublicEntry.grantInvokeRuntime} with the two exact ARNs; until it
   *   has, `/agentcore/…` answers 502.
   */
  readonly runtimeInvokeGrant?: "deployment-name-pattern" | "none";
  /**
   * How `/api/` is authenticated (docs/cn/interfaces/api-auth.md).
   * - `"passthrough"` (default): the API has its Lambda authorizer; the entry
   *   forwards the client's `Authorization`. Nothing below applies.
   * - `"entry-iam"`: the API's methods are `AWS_IAM`. The entry invokes the
   *   authorizer function, signs the API call and serves `/files/<ticket>`.
   *   It then needs three more SSM parameters ({@link registerEntryBackends}) and
   *   the grants {@link PublicEntry.grantInvokeAuthorizer},
   *   {@link PublicEntry.grantInvokeApi} and {@link PublicEntry.grantDownloadStore}.
   */
  readonly apiAuth?: EntryApiAuth;
  /**
   * What happens to the site bucket and the certificate secrets when the stack
   * is deleted. Default: the deployment's `data_retention` — kept unless the
   * deployment is declared ephemeral.
   */
  readonly removalPolicy?: cdk.RemovalPolicy;
}

/**
 * The unified public entry for deployments without CloudFront.
 *
 * One internet-facing network load balancer in a single availability zone, bound to
 * one Elastic IP, with one TCP listener; behind it the entry service on Fargate in a
 * private subnet. TLS ends in the task. The task serves a few public files from a
 * private bucket, forwards `/api/` and the sign-in paths of the identity provider, and
 * invokes the AgentCore runtimes with SigV4 after verifying the caller's token.
 *
 * Deployed in the first phase, before the API and the runtimes exist: the task
 * learns their addresses from SSM at run time ({@link registerEntryBackends}).
 *
 * See docs/cn/interfaces/entry.md.
 */
export class PublicEntry extends SCLConstruct implements ec2.IConnectable {
  /** The load balancer. */
  public readonly loadBalancer: elbv2.NetworkLoadBalancer;
  /** The only listener. */
  public readonly listener: elbv2.NetworkListener;
  /** The entry service. */
  public readonly service: ecs.FargateService;
  /** Task role: what the entry process may do. */
  public readonly taskRole: iam.IRole;
  /** Security group of the entry task. */
  public readonly securityGroup: ec2.SecurityGroup;
  /** Security group of the load balancer: the only one with an internet-facing rule. */
  public readonly loadBalancerSecurityGroup: ec2.SecurityGroup;
  /** Network connections of the entry task (so `idp.allowFrom(entry)` works). */
  public readonly connections: ec2.Connections;
  /** Private bucket the entry's public files are published to (`BucketDeployment` destination). */
  public readonly siteBucket: s3.Bucket;
  /** Certificates and their storage. */
  public readonly certificate: EntryCertificate;
  /** SSM parameter names of the entry contract. */
  public readonly parameterNames: EntryParameterNames;
  /** `https://<ENTRY_IP>:<port>`. */
  public readonly origin: string;
  /** How `/api/` is authenticated. */
  public readonly apiAuth: EntryApiAuth;

  constructor(scope: Construct, id: string, props: PublicEntryProps) {
    super(scope, id);
    const stack = cdk.Stack.of(this);
    const removalPolicy =
      props.removalPolicy ?? resolveDataRetention(this.node).removalPolicy;
    const cpuArchitecture = props.cpuArchitecture ?? ecs.CpuArchitecture.X86_64;
    const memoryLimitMiB = props.memoryLimitMiB ?? 4096;
    if (
      !cdk.Token.isUnresolved(memoryLimitMiB) &&
      ![1024, 2048, 3072, 4096].includes(memoryLimitMiB)
    ) {
      throw new Error(
        `PublicEntry: memoryLimitMiB must be 1024, 2048, 3072 or 4096 (Fargate, 512 CPU units); got ${memoryLimitMiB}`,
      );
    }
    const port = props.address.port;
    this.origin = props.address.origin;
    this.parameterNames = entryParameterNames(this);

    // ── Placement: one zone for the load balancer node and the task ──────────
    const zone =
      props.availabilityZone ?? props.vpc.publicSubnets[0]?.availabilityZone;
    const publicSubnet = props.vpc.publicSubnets.find(
      (subnet) => subnet.availabilityZone === zone,
    );
    const privateSubnets = props.vpc.privateSubnets.filter(
      (subnet) => subnet.availabilityZone === zone,
    );
    if (!zone || !publicSubnet || privateSubnets.length === 0) {
      throw new Error(
        `PublicEntry needs a public subnet and a private subnet with egress in the same availability zone` +
          (zone ? ` (${zone})` : ""),
      );
    }

    if (props.certificate && props.additionalCertificates?.length) {
      throw new Error(
        "PublicEntry: additionalCertificates applies to the certificate created here; " +
          "give them to the EntryCertificate passed as `certificate` instead",
      );
    }
    if (
      props.certificate &&
      (props.certificateGeneration !== undefined ||
        props.caGeneration !== undefined)
    ) {
      throw new Error(
        "PublicEntry: certificateGeneration and caGeneration apply to the certificate created here; " +
          "give them to the EntryCertificate passed as `certificate` instead",
      );
    }
    this.certificate =
      props.certificate ??
      new EntryCertificate(this, "Certificate", {
        ipAddresses: [props.address.ipAddress],
        additionalCertificates: props.additionalCertificates,
        certificateGeneration: props.certificateGeneration,
        caGeneration: props.caGeneration,
        removalPolicy,
      });

    // ── Site bucket: private, read by the task only ──────────────────────────
    this.siteBucket = new s3.Bucket(this, "SiteBucket", {
      bucketName: `${this.prefixed("entry-site")}-${stack.account}-${stack.region}`,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      enforceSSL: true,
      versioned: true,
      objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
      removalPolicy,
      autoDeleteObjects: removalPolicy === cdk.RemovalPolicy.DESTROY,
    });

    // ── Security groups ──────────────────────────────────────────────────────
    this.loadBalancerSecurityGroup = new ec2.SecurityGroup(
      this,
      "LoadBalancerSG",
      {
        vpc: props.vpc,
        description: "COA entry load balancer: the one public port",
        allowAllOutbound: false,
      },
    );
    for (const cidr of props.allowedCidrs ?? ["0.0.0.0/0"]) {
      this.loadBalancerSecurityGroup.addIngressRule(
        ec2.Peer.ipv4(cidr),
        ec2.Port.tcp(port),
        "Entry HTTPS port",
      );
    }
    this.securityGroup = new ec2.SecurityGroup(this, "ServiceSG", {
      vpc: props.vpc,
      description:
        "COA entry task: reachable from the entry load balancer only",
      allowAllOutbound: false,
    });
    // The pair of rules below is the whole path in: load balancer -> task, on the task's port.
    this.loadBalancerSecurityGroup.connections.allowTo(
      this.securityGroup,
      ec2.Port.tcp(ENTRY_CONTAINER_PORT),
      "Entry load balancer to entry task",
    );
    // Out: AWS endpoints (SSM, Secrets Manager, S3, ECR, logs, AgentCore, execute-api) on 443, through the
    // VPC endpoints where they exist and the NAT gateway otherwise. The identity provider's two ports are
    // added by `idp.allowFrom(entry)` (forwarding) and `idp.allowJwksFrom(entry)` (signing keys).
    this.securityGroup.addEgressRule(
      ec2.Peer.anyIpv4(),
      ec2.Port.tcp(443),
      "AWS service endpoints",
    );
    this.connections = this.securityGroup.connections;

    // ── Task ─────────────────────────────────────────────────────────────────
    const logGroup = new logs.LogGroup(this, "LogGroup", {
      logGroupName: `/ecs/${this.prefixed("entry")}`,
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    // "Busy" is not "down": a 503 the entry answers because a request-body
    // budget is used up, and a 429 because one caller holds its share of it
    // (interfaces/entry.md §14.6), are logged as `body_budget_exhausted` and
    // `body_share_exhausted` and counted here, one metric per budget each.
    for (const [event, budget, metricName] of [
      ["body_budget_exhausted", "api", "ApiBodyBudgetRefusals"],
      ["body_budget_exhausted", "agentcore", "AgentCoreBodyBudgetRefusals"],
      ["body_share_exhausted", "api", "ApiBodyShareRefusals"],
      ["body_share_exhausted", "agentcore", "AgentCoreBodyShareRefusals"],
    ] as const) {
      logGroup.addMetricFilter(`${metricName}Filter`, {
        filterPattern: logs.FilterPattern.all(
          logs.FilterPattern.stringValue("$.event", "=", event),
          logs.FilterPattern.stringValue("$.budget", "=", budget),
        ),
        metricNamespace: this.prefixed("entry"),
        metricName,
        metricValue: "1",
        unit: cloudwatch.Unit.COUNT,
      });
    }
    const taskDefinition = new ecs.FargateTaskDefinition(this, "TaskDef", {
      family: this.prefixed("entry"),
      cpu: 512,
      memoryLimitMiB,
      runtimePlatform: {
        cpuArchitecture,
        operatingSystemFamily: ecs.OperatingSystemFamily.LINUX,
      },
    });
    grantGuardDutyAgentPull(taskDefinition);
    this.taskRole = taskDefinition.taskRole;

    const image =
      props.image ??
      ecs.ContainerImage.fromAsset(fromRoot("entry"), {
        platform:
          cpuArchitecture === ecs.CpuArchitecture.ARM64
            ? Platform.LINUX_ARM64
            : Platform.LINUX_AMD64,
        buildArgs: resolvePreferIpv4BuildArgs(this),
      });

    const verification = props.tokenVerification;
    assertTokenVerification(verification);
    if (verification) {
      // The identity provider node's synth-time rule; the entry process applies the same one at start.
      assertJwksUri(verification.jwksUri, verification.internalJwksDomain);
    }
    const apiAuth: EntryApiAuth = props.apiAuth ?? "passthrough";
    if (apiAuth !== "passthrough" && apiAuth !== "entry-iam") {
      throw new Error(
        `PublicEntry: unsupported apiAuth "${String(apiAuth)}" (use "passthrough" or "entry-iam")`,
      );
    }
    this.apiAuth = apiAuth;
    const extraEnvironment = props.environment ?? {};
    for (const name of Object.keys(extraEnvironment)) {
      if (FORBIDDEN_ENVIRONMENT.has(name)) {
        throw new Error(
          `PublicEntry: ${name} is a test-only switch and must not be set in a deployment`,
        );
      }
      if (RESERVED_ENVIRONMENT.has(name)) {
        throw new Error(
          `PublicEntry: ${name} is set by the construct and cannot be overridden`,
        );
      }
    }
    const container = taskDefinition.addContainer("Entry", {
      containerName: "entry",
      image,
      essential: true,
      portMappings: [{ containerPort: ENTRY_CONTAINER_PORT }],
      readonlyRootFilesystem: true,
      // Names, addresses and ARNs only. The TLS key is fetched by the process from Secrets Manager with the
      // task role; it is not injected into the environment.
      // The image's Dockerfile sets the same user; stated here so the task does not depend on it.
      user: ENTRY_CONTAINER_USER,
      environment: {
        // Caller-supplied tuning first: nothing below can be replaced by it.
        ...extraEnvironment,
        ENTRY_PUBLIC_ORIGIN: this.origin,
        ENTRY_LISTEN_PORT: String(ENTRY_CONTAINER_PORT),
        AWS_REGION: stack.region,
        ENTRY_TLS_SECRET_ARN: this.certificate.tlsSecret.secretArn,
        // Changes when a server certificate is issued, so the service rolls and loads it.
        ENTRY_TLS_CERTIFICATE_FINGERPRINT:
          this.certificate.serverCertificateFingerprintSha256,
        ENTRY_SSM_PREFIX: this.parameterNames.prefix,
        ENTRY_CA_CERTIFICATE_PARAMETER: this.parameterNames.caCertificate,
        ENTRY_SITE_BUCKET: this.siteBucket.bucketName,
        ENTRY_SITE_DIR: "/tmp/coa-entry-site",
        ...(props.sharedAddresses?.length
          ? { ENTRY_SHARED_ADDRESSES: props.sharedAddresses.join(",") }
          : {}),
        ...(props.idpOrigin ? { ENTRY_IDP_ORIGIN: props.idpOrigin } : {}),
        // Written only for entry-iam, so that a passthrough deployment's task definition does not change.
        ...(apiAuth === "entry-iam" ? { [ENTRY_API_AUTH_ENV]: apiAuth } : {}),
        ...(verification
          ? {
              ENTRY_OIDC_ISSUER: verification.issuerUrl,
              ...(verification.mcpClientIds?.length
                ? {
                    ENTRY_OIDC_MCP_AUDIENCES:
                      verification.mcpClientIds.join(","),
                  }
                : {}),
              ...(verification.console
                ? {
                    ENTRY_OIDC_CONSOLE_AUDIENCE: verification.console.audience,
                    ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES:
                      verification.console.authorizedParties.join(","),
                    // Left out while there is none, so that handing the address in later is the
                    // only change of the task definition.
                    ...(verification.console.addresses.length
                      ? {
                          ENTRY_OIDC_CONSOLE_ADDRESSES:
                            verification.console.addresses.join(","),
                        }
                      : {}),
                    ...(verification.console.onlineCheck === false
                      ? { ENTRY_OIDC_ONLINE_CHECK: "off" }
                      : {
                          ENTRY_OIDC_USERINFO_URL:
                            verification.console.userinfoUrl!,
                        }),
                  }
                : {}),
              ENTRY_OIDC_JWKS_URI: verification.jwksUri,
              ...(verification.internalJwksDomain
                ? {
                    ENTRY_OIDC_INTERNAL_JWKS_DOMAINS:
                      verification.internalJwksDomain,
                  }
                : {}),
            }
          : {}),
      },
      logging: ecs.LogDrivers.awsLogs({ logGroup, streamPrefix: "entry" }),
    });
    // The root file system is read-only; the copy of the public files lives on the task's ephemeral storage.
    taskDefinition.addVolume({ name: "tmp" });
    container.addMountPoints({
      sourceVolume: "tmp",
      containerPath: "/tmp",
      readOnly: false,
    });

    // ── Task role: exactly what the process calls ────────────────────────────
    const parameterArn = (name: string) =>
      `arn:${partitionOf(this)}:ssm:${stack.region}:${stack.account}:parameter${name}`;
    this.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        sid: "ReadEntryParameters",
        actions: ["ssm:GetParameters"],
        resources: [
          parameterArn(this.parameterNames.apiInvokeUrl),
          parameterArn(this.parameterNames.serveRuntimeArn),
          parameterArn(this.parameterNames.mcpRuntimeArn),
          parameterArn(this.parameterNames.caCertificate),
          ...(apiAuth === "entry-iam"
            ? [
                parameterArn(this.parameterNames.authorizerFunctionArn),
                parameterArn(this.parameterNames.downloadBucketOntology),
                parameterArn(this.parameterNames.downloadBucketMetric),
              ]
            : []),
        ],
      }),
    );
    this.certificate.tlsSecret.grantRead(this.taskRole);
    this.siteBucket.grantRead(this.taskRole);
    if (
      (props.runtimeInvokeGrant ?? "deployment-name-pattern") ===
      "deployment-name-pattern"
    ) {
      // The runtimes do not exist yet when the entry is deployed, so the grant names this deployment's runtimes
      // by their naming convention ({prefix}_{env}_…). It matches any runtime with that name prefix; the entry
      // itself only ever calls the two ARNs registered in SSM. `runtimeInvokeGrant: "none"` plus
      // grantInvokeRuntime() narrows it to exact ARNs.
      const runtimeNamePrefix = this.prefixed("").replace(/-/g, "_");
      const runtimeArnPattern = `arn:${partitionOf(this)}:bedrock-agentcore:${stack.region}:${stack.account}:runtime/${runtimeNamePrefix}*`;
      this.taskRole.addToPrincipalPolicy(
        new iam.PolicyStatement({
          sid: "InvokeDeploymentRuntimes",
          actions: ["bedrock-agentcore:InvokeAgentRuntime"],
          resources: [runtimeArnPattern],
        }),
      );
    }

    // ── Service ──────────────────────────────────────────────────────────────
    const cluster =
      props.cluster ??
      new ecs.Cluster(this, "Cluster", {
        clusterName: this.prefixed("entry-cluster"),
        vpc: props.vpc,
      });
    this.service = new ecs.FargateService(this, "Service", {
      serviceName: this.prefixed("entry"),
      cluster,
      taskDefinition,
      desiredCount: 1,
      vpcSubnets: { subnets: privateSubnets },
      securityGroups: [this.securityGroup],
      assignPublicIp: false,
      circuitBreaker: { rollback: true },
      // Stateless: start the new task before stopping the old one, so a deployment does not interrupt sign-in.
      minHealthyPercent: 100,
      maxHealthyPercent: 200,
      healthCheckGracePeriod: cdk.Duration.seconds(60),
    });
    // The task reads the certificate at start: it must exist first.
    this.service.node.addDependency(this.certificate.resource);

    // ── Load balancer: one node, one Elastic IP, one listener ────────────────
    this.loadBalancer = new elbv2.NetworkLoadBalancer(this, "LoadBalancer", {
      vpc: props.vpc,
      internetFacing: true,
      subnetMappings: [
        { subnet: publicSubnet, allocationId: props.address.allocationId },
      ],
      securityGroups: [this.loadBalancerSecurityGroup],
      crossZoneEnabled: false,
    });
    const targetGroup = new elbv2.NetworkTargetGroup(this, "TargetGroup", {
      vpc: props.vpc,
      port: ENTRY_CONTAINER_PORT,
      protocol: elbv2.Protocol.TCP,
      targetType: elbv2.TargetType.IP,
      // The task sees the caller's address (access log, identity provider lock-out by address).
      preserveClientIp: true,
      deregistrationDelay: cdk.Duration.seconds(30),
      healthCheck: {
        protocol: elbv2.Protocol.HTTPS,
        path: "/healthz",
        interval: cdk.Duration.seconds(10),
        timeout: cdk.Duration.seconds(5),
        healthyThresholdCount: 2,
        unhealthyThresholdCount: 2,
      },
    });
    targetGroup.addTarget(
      this.service.loadBalancerTarget({
        containerName: "entry",
        containerPort: ENTRY_CONTAINER_PORT,
      }),
    );
    this.listener = this.loadBalancer.addListener("Listener", {
      port,
      protocol: elbv2.Protocol.TCP,
      defaultTargetGroups: [targetGroup],
    });
  }

  /**
   * Allow the entry to invoke a specific runtime, in addition to the deployment's
   * naming pattern (for a runtime whose name does not follow it).
   */
  /**
   * The entry's task role as the API's integration Lambdas must be told it
   * (`COA_API_AUTH_ENTRY_ROLE_ARN`, and `COA_API_AUTH_ENTRY_ROLE_ID` where the
   * role id can be resolved; api-auth.md §4.1), and as the API's resource policy
   * names it (§6.2).
   */
  public get apiCaller(): { roleArn: string; roleId: string } {
    return {
      roleArn: this.taskRole.roleArn,
      roleId: (this.taskRole as iam.Role).roleId,
    };
  }

  /** entry-iam: allow the entry to invoke the API's authorizer function. */
  public grantInvokeAuthorizer(authorizerFunctionArn: string): void {
    this.requireEntryIam("grantInvokeAuthorizer");
    for (const statement of entryAuthorizerInvokeStatements(
      authorizerFunctionArn,
    )) {
      this.taskRole.addToPrincipalPolicy(statement);
    }
  }

  /** entry-iam: allow the entry to call the private API (`arn:<p>:execute-api:<region>:<account>:<api-id>`). */
  public grantInvokeApi(apiArn: string): void {
    this.requireEntryIam("grantInvokeApi");
    for (const statement of entryApiInvokeStatements(apiArn)) {
      this.taskRole.addToPrincipalPolicy(statement);
    }
  }

  /** entry-iam: allow the entry to redeem download tickets of one store from its bucket. */
  public grantDownloadStore(
    store: EntryDownloadStore,
    bucketArn: string,
  ): void {
    this.requireEntryIam("grantDownloadStore");
    for (const statement of entryDownloadStoreStatements(store, bucketArn)) {
      this.taskRole.addToPrincipalPolicy(statement);
    }
  }

  private requireEntryIam(method: string): void {
    if (this.apiAuth !== "entry-iam") {
      throw new Error(
        `PublicEntry.${method}: the entry is not in entry-iam mode (set apiAuth: "entry-iam")`,
      );
    }
  }

  public grantInvokeRuntime(runtimeArn: string): void {
    this.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ["bedrock-agentcore:InvokeAgentRuntime"],
        resources: [runtimeArn, `${runtimeArn}/*`],
      }),
    );
  }
}
