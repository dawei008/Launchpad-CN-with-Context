// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as events from "aws-cdk-lib/aws-events";
import * as targets from "aws-cdk-lib/aws-events-targets";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import * as rds from "aws-cdk-lib/aws-rds";
import * as secretsmanager from "aws-cdk-lib/aws-secretsmanager";
import * as servicediscovery from "aws-cdk-lib/aws-servicediscovery";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { Platform } from "aws-cdk-lib/aws-ecr-assets";
import { Construct } from "constructs";
import { fromRoot } from "../../../paths";
import {
  keepsResource,
  resolveDataRetention,
} from "../../../utils/environment-policy";
import { letTakeAccountGrantsBack } from "../../../utils/account-grants";
import { grantGuardDutyAgentPull } from "../../../utils/guardduty-agent";
import {
  mcpServiceParameterPrefix,
  mcpServiceRateTableName,
  mcpServiceSecretPrefix,
} from "../../../utils/mcp-service-identity";
import { prefixed } from "../../../context";
import { SCLConstruct } from "../../scl-construct";
import {
  IDP_ADMIN_GROUP,
  IDP_MCP_CLIENT_ID,
  IDP_PATH_PREFIX,
  LAUNCHPAD_CLIENT_ID,
  SelfHostedClaimsMapping,
  SelfHostedOidcSettings,
  idpInternalJwksUrl,
  idpInternalUserinfoUrl,
  idpIssuerUrl,
  idpPublicBaseUrl,
  firstAdministrator,
  launchpadEndpoint,
  launchpadRedirectUri,
  selfHostedClaimsMappings,
  selfHostedOidcSettings,
} from "./oidc-settings";

/** Port the identity provider serves plain HTTP on, inside the VPC. */
export const IDP_CONTAINER_PORT = 8080;
/** Management port (health). Reachable only from inside the task. */
export const IDP_MANAGEMENT_PORT = 9000;
/**
 * Port of the JWKS-only listener (a second container in the task). Token
 * verifiers are admitted here and nowhere else: it serves the realm's key
 * document and answers 404 to everything else.
 */
export const IDP_JWKS_PORT = 8081;
/** Client id of the bootstrap admin service account in the `master` realm. */
export const IDP_BOOTSTRAP_CLIENT_ID = "coa-idp-bootstrap";
/** Cloud Map service name; the private address is `idp.<namespace>`. */
export const IDP_SERVICE_DISCOVERY_NAME = "idp";

/** Properties for {@link SelfHostedIdp}. */
export interface SelfHostedIdpProps {
  /** VPC to run in. The task, the database and the initializer use private subnets. */
  readonly vpc: ec2.IVpc;
  /** Subnets for all three. Default: `PRIVATE_WITH_EGRESS`. */
  readonly vpcSubnets?: ec2.SubnetSelection;
  /**
   * The public origin of the entry service, `https://<ENTRY_IP>:8443`, without a
   * path or trailing slash. Becomes part of the issuer, so it must not change for
   * the life of the deployment.
   */
  readonly entryOrigin: string;
  /**
   * The public origin of the Launchpad console, `https://<LAUNCHPAD_IP>:8443`,
   * without a path or trailing slash. The realm is shared by both products: the
   * initializer is given this origin so that it can register the redirect URI of
   * the Launchpad client ({@link SelfHostedIdp.launchpadRedirectUri}) the first
   * time it runs, before the Launchpad console exists.
   */
  readonly launchpadOrigin: string;
  /**
   * Login name of the first administrator when it is not an e-mail address
   * (`admin`). It signs in with it; it cannot be changed afterwards (another
   * name makes another account and demotes this one).
   */
  readonly initialAdminUsername?: string;
  /**
   * E-mail address of the first administrator. One of the two is required.
   * Without a login name the e-mail is the login name; without an e-mail the
   * account gets `<login name>@<realm>.invalid`, marked verified, because COA
   * and the Launchpad console identify a person by the `email` claim.
   */
  readonly initialAdminEmail?: string;
  /** Private DNS namespace; the service registers as `idp.<namespace>`. */
  readonly cloudMapNamespace: servicediscovery.IPrivateDnsNamespace;
  /** ECS cluster. Default: a new cluster in `vpc`. */
  readonly cluster?: ecs.ICluster;
  /** Container image. Default: built from `idp/keycloak` as a Docker asset. */
  readonly image?: ecs.ContainerImage;
  /** Image of the JWKS-only listener. Default: built from `idp/jwks-proxy` as a Docker asset. */
  readonly jwksListenerImage?: ecs.ContainerImage;
  /** CPU architecture of the task and of the default image. Default: ARM64, as the other services. */
  readonly cpuArchitecture?: ecs.CpuArchitecture;
  /** Database instance type. Default: `db.t4g.micro`. */
  readonly databaseInstanceType?: ec2.InstanceType;
  /** PostgreSQL engine version. Default: major version 16 (Amazon RDS picks the minor). */
  readonly postgresVersion?: rds.PostgresEngineVersion;
  /**
   * What happens to the database and its secrets when the stack is deleted.
   * Default: the deployment's `data_retention` — kept unless the deployment is
   * declared ephemeral. The database holds every account and the realm's
   * signing keys. Deletion protection of a kept database is not in the
   * template: the step after the deploy turns it on.
   */
  readonly removalPolicy?: cdk.RemovalPolicy;
  /** Additional exact redirect URIs, e.g. `http://localhost:5173/authenticate/` for local development. */
  readonly extraRedirectUris?: string[];
  /**
   * CIDR whose `X-Forwarded-*` headers the identity provider trusts.
   * Default: the VPC CIDR (the entry service is the only caller the security group admits).
   */
  readonly trustedProxyCidr?: string;
  /**
   * How many applications for an account may wait for an administrator at a
   * time. At the limit the registration page closes by itself and opens again
   * below it. Default: {@link DEFAULT_APPLICATION_LIMIT}.
   */
  readonly applicationLimit?: number;
  /**
   * After how many days an application nobody decided is deleted.
   * Default: {@link DEFAULT_APPLICATION_TTL_DAYS}.
   */
  readonly applicationTtlDays?: number;
  /**
   * The groups an approval may add the account to. Never the administrators'
   * group (the function refuses to start with it on the list).
   * Default: {@link DEFAULT_APPLICATION_GROUPS}.
   */
  readonly applicationGroups?: string[];
}

/** See {@link SelfHostedIdpProps.applicationLimit}. */
export const DEFAULT_APPLICATION_LIMIT = 100;
/** See {@link SelfHostedIdpProps.applicationTtlDays}. */
export const DEFAULT_APPLICATION_TTL_DAYS = 14;
/** The group of the console's users: a data domain's owner grants it a role once for all of them. */
export const DEFAULT_APPLICATION_GROUPS = ["launchpad-users"];
/**
 * The group whose members administer the Launchpad console (idp/init/idp_init.py
 * CONSOLE_ADMIN_GROUP; a test keeps the two equal). Only an operator changes
 * who is in it.
 */
export const CONSOLE_ADMIN_GROUP = "launchpad-admins";
/** How often the applications function clears out old applications and re-applies the rule that opens the page. */
export const APPLICATION_SWEEP_MINUTES = 15;

/**
 * Identifier of the identity provider's database instance: `<prefix>-<env>-idp`.
 * Amazon RDS takes 1 to 63 letters, digits and hyphens, starting with a letter,
 * with no two hyphens in a row and none at the end; found here, at synth.
 */
export function idpDatabaseIdentifier(scope: Construct): string {
  const identifier = prefixed(scope.node, "idp");
  if (
    !cdk.Token.isUnresolved(identifier) &&
    !/^[A-Za-z](?!.*--)[A-Za-z0-9-]{0,61}[A-Za-z0-9]$/.test(identifier)
  ) {
    throw new Error(
      `The identity provider's database would be named "${identifier}", which Amazon RDS refuses ` +
        "(1 to 63 letters, digits and hyphens, starting with a letter, no two hyphens in a row, " +
        "none at the end). Use another resource prefix or environment name.",
    );
  }
  return identifier;
}

/**
 * Self-hosted OIDC identity provider for regions without Amazon Cognito.
 *
 * Keycloak on one Fargate task in private subnets, PostgreSQL on Amazon RDS for
 * users, sessions and signing keys, and a Lambda-backed custom resource that
 * creates the realm, the public client, the `Admin` group and the first
 * administrator. Nothing here is reachable from the internet: the entry service
 * is the only way in, and it must be admitted with {@link allowFrom}.
 *
 * The realm is the environment's: other applications of the environment sign
 * their users in through it, each with a login client the initializer creates
 * (`ensure-login-client`; credentials under {@link loginSecretPrefix}).
 *
 * See docs/cn/interfaces/idp.md for the contract.
 */
export class SelfHostedIdp extends SCLConstruct {
  /** What the first administrator types to sign in: the login name, or the e-mail when no login name was given. */
  public readonly adminLoginName: string;
  /** `https://<ENTRY_IP>:8443/idp/realms/platform` (the realm's name is fixed: `IDP_REALM`). */
  public readonly issuerUrl: string;
  /** Values for `oidcSettings` in SSM `/{prefix}/config`. */
  public readonly oidcSettings: SelfHostedOidcSettings;
  /** Values for `claimsMappings` in SSM `/{prefix}/config`. */
  public readonly claimsMappings: SelfHostedClaimsMapping[];
  /** Address the entry service forwards `/idp/...` to: `http://idp.<namespace>:8080` (no path). */
  public readonly internalOrigin: string;
  /** JWKS URL inside the VPC (JWKS-only listener, port 8081); the value for `oidcSettings.jwksUri`. */
  public readonly internalJwksUri: string;
  /** `userinfo` inside the VPC, under {@link internalOrigin}: where the entry asks whether a token is still good. */
  public readonly internalUserinfoUrl: string;
  /** Private DNS namespace of the JWKS host; verifiers need it to accept the plain-HTTP `jwksUri`. */
  public readonly internalJwksDomain: string;
  /** Security group of the identity provider task. No ingress until {@link allowFrom}. */
  public readonly securityGroup: ec2.SecurityGroup;
  /** The Fargate service. */
  public readonly service: ecs.FargateService;
  /** The database. */
  public readonly database: rds.DatabaseInstance;
  /** Password of the first administrator (generated). */
  public readonly adminPasswordSecret: secretsmanager.Secret;
  /** Initializer; also invoked directly for `add-user` / `delete-user`. */
  public readonly initializerFunction: lambda.Function;
  /**
   * The read-only function, `{prefix}-{env}-idp-directory`: it answers
   * `get-user` (does this person exist, may they sign in, which account is it)
   * and refuses everything else. An application that only needs to ask is
   * allowed to invoke this one, not the administration function above.
   */
  public readonly directoryFunction: lambda.Function;
  /**
   * The applications function, `{prefix}-{env}-idp-applications`: it lists,
   * approves, rejects and clears out applications for an account
   * (idp/init/applications.py) and refuses everything else. Each of the four
   * acts only on an account that may not sign in yet, so a caller cannot make
   * it change an account that exists, create one, or set a password. It is the
   * second function the Launchpad console's host is allowed to invoke; the
   * administration function stays out of its reach.
   */
  public readonly applicationsFunction: lambda.Function;
  /** Name prefix of the secrets that hold passwords generated by `add-user`. */
  public readonly userSecretPrefix: string;
  /**
   * Name prefix of the secrets that hold login clients' credentials
   * (`<prefix><client id>`): what an application that signs users in through
   * the realm reads — client id and secret, issuer, redirect URIs, audience.
   */
  public readonly loginSecretPrefix: string;
  /** `<Launchpad origin>/api/auth/oidc/callback`: the Launchpad client's redirect URI. */
  public readonly launchpadRedirectUri: string;
  private readonly keycloakContainer: ecs.ContainerDefinition;
  private trustsCertificateAuthority = false;

  constructor(scope: Construct, id: string, props: SelfHostedIdpProps) {
    super(scope, id);

    const stack = cdk.Stack.of(this);
    const vpcSubnets = props.vpcSubnets ?? {
      subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS,
    };
    const removalPolicy =
      props.removalPolicy ?? resolveDataRetention(this.node).removalPolicy;
    const keepDatabase = keepsResource(removalPolicy);
    const cpuArchitecture = props.cpuArchitecture ?? ecs.CpuArchitecture.ARM64;
    const adminGroup = IDP_ADMIN_GROUP;

    const firstAdmin = firstAdministrator(
      props.initialAdminUsername,
      props.initialAdminEmail,
    );
    this.adminLoginName = (firstAdmin.username ?? firstAdmin.email)!;
    this.issuerUrl = idpIssuerUrl(props.entryOrigin);
    this.claimsMappings = selfHostedClaimsMappings(adminGroup);
    this.internalOrigin = `http://${IDP_SERVICE_DISCOVERY_NAME}.${props.cloudMapNamespace.namespaceName}:${IDP_CONTAINER_PORT}`;
    this.internalUserinfoUrl = idpInternalUserinfoUrl(this.internalOrigin);
    this.internalJwksDomain = props.cloudMapNamespace.namespaceName;
    this.internalJwksUri = idpInternalJwksUrl(
      `http://${IDP_SERVICE_DISCOVERY_NAME}.${this.internalJwksDomain}:${IDP_JWKS_PORT}`,
    );
    this.oidcSettings = selfHostedOidcSettings(props.entryOrigin, {
      jwksUri: this.internalJwksUri,
    });
    this.userSecretPrefix = `${this.prefixed("idp")}/users/`;
    this.loginSecretPrefix = `${this.prefixed("idp")}/login/`;
    this.launchpadRedirectUri = launchpadRedirectUri(props.launchpadOrigin);
    const serviceSecretPrefix = mcpServiceSecretPrefix(this);
    const serviceRateTable = mcpServiceRateTableName(this);
    const serviceParameterPrefix = mcpServiceParameterPrefix(this);

    // ── Security groups ──────────────────────────────────────────────────────
    this.securityGroup = new ec2.SecurityGroup(this, "ServiceSG", {
      vpc: props.vpc,
      description:
        "Self-hosted identity provider task; ingress only from the entry service and the initializer",
      allowAllOutbound: false,
    });
    // Image pull, Secrets Manager and CloudWatch Logs (interface endpoints or NAT).
    this.securityGroup.addEgressRule(
      ec2.Peer.anyIpv4(),
      ec2.Port.tcp(443),
      "HTTPS to AWS service endpoints",
    );
    // Back-channel logout: when a user's session ends, Keycloak posts a signed
    // logout token to the Launchpad console. That one address and port, nothing
    // wider; it is the only call the task makes that is not to an AWS endpoint.
    const launchpad = launchpadEndpoint(props.launchpadOrigin);
    this.securityGroup.addEgressRule(
      ec2.Peer.ipv4(`${launchpad.ipAddress}/32`),
      ec2.Port.tcp(launchpad.port),
      "Back-channel logout to the Launchpad console",
    );

    const databaseSecurityGroup = new ec2.SecurityGroup(this, "DatabaseSG", {
      vpc: props.vpc,
      description: "Identity provider database; ingress only from its task",
      allowAllOutbound: false,
    });

    const initializerSecurityGroup = new ec2.SecurityGroup(
      this,
      "InitializerSG",
      {
        vpc: props.vpc,
        description: "Identity provider initializer Lambda",
        allowAllOutbound: false,
      },
    );
    initializerSecurityGroup.addEgressRule(
      ec2.Peer.anyIpv4(),
      ec2.Port.tcp(443),
      "HTTPS to AWS service endpoints",
    );
    this.securityGroup.connections.allowFrom(
      initializerSecurityGroup,
      ec2.Port.tcp(IDP_CONTAINER_PORT),
      "Initializer to the identity provider admin API",
    );

    // ── Database: users, sessions and the realm signing keys ─────────────────
    this.database = new rds.DatabaseInstance(this, "Database", {
      engine: rds.DatabaseInstanceEngine.postgres({
        version: props.postgresVersion ?? rds.PostgresEngineVersion.VER_16,
      }),
      instanceType:
        props.databaseInstanceType ??
        ec2.InstanceType.of(ec2.InstanceClass.T4G, ec2.InstanceSize.MICRO),
      vpc: props.vpc,
      vpcSubnets,
      securityGroups: [databaseSecurityGroup],
      publiclyAccessible: false,
      multiAz: false,
      allocatedStorage: 20,
      storageType: rds.StorageType.GP3,
      storageEncrypted: true,
      // A fixed name, so that a second identity stack for the same deployment
      // cannot quietly create an empty database next to a kept one: the
      // creation fails on the name instead (and the name can be looked for).
      instanceIdentifier: idpDatabaseIdentifier(this),
      databaseName: "keycloak",
      credentials: rds.Credentials.fromGeneratedSecret("keycloak", {
        secretName: `${this.prefixed("idp")}/database`,
      }),
      backupRetention: cdk.Duration.days(7),
      // If a kept instance is ever deleted by hand, its automated backups
      // outlive it for their retention period.
      deleteAutomatedBackups: !keepDatabase,
      autoMinorVersionUpgrade: true,
      allowMajorVersionUpgrade: false,
      // Stated only when the database goes with its stack. For a kept one the
      // property is left out of the template (below) and turned on after the
      // stack is created (scripts/cn_data_protection.py): a protected instance
      // cannot be deleted by the rollback of a failed first creation, which
      // would leave the stack in ROLLBACK_FAILED.
      deletionProtection: keepDatabase ? undefined : false,
      removalPolicy,
    });
    if (keepDatabase) {
      // The construct turns protection on by itself for a plain RETAIN.
      (
        this.database.node.defaultChild as rds.CfnDBInstance
      ).addPropertyDeletionOverride("DeletionProtection");
      // The instance construct keeps these two only for a plain RETAIN. A kept
      // instance still uses its subnet group, and its generated password is
      // the only way into it.
      for (const id of ["SubnetGroup", "Secret"]) {
        (
          this.database.node.tryFindChild(id)?.node.defaultChild as
            | cdk.CfnResource
            | undefined
        )?.applyRemovalPolicy(removalPolicy);
      }
    }
    this.database.connections.allowFrom(
      this.securityGroup,
      ec2.Port.tcp(this.database.instanceEndpoint.port),
      "Identity provider to its database",
    );
    const databaseSecret = this.database.secret!;

    // ── Secrets ──────────────────────────────────────────────────────────────
    const bootstrapSecret = new secretsmanager.Secret(this, "BootstrapSecret", {
      secretName: `${this.prefixed("idp")}/bootstrap-admin`,
      description:
        "Client secret of the identity provider's bootstrap admin service account (master realm)",
      generateSecretString: { passwordLength: 48, excludePunctuation: true },
      removalPolicy,
    });
    this.adminPasswordSecret = new secretsmanager.Secret(
      this,
      "AdminPasswordSecret",
      {
        secretName: `${this.prefixed("idp")}/initial-admin-password`,
        description: "Sign-in password of the first COA administrator",
        generateSecretString: { passwordLength: 24, excludePunctuation: true },
        removalPolicy,
      },
    );

    // ── Task ─────────────────────────────────────────────────────────────────
    const logGroup = new logs.LogGroup(this, "LogGroup", {
      logGroupName: `/ecs/${this.prefixed("idp")}`,
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });

    const taskDefinition = new ecs.FargateTaskDefinition(this, "TaskDef", {
      family: this.prefixed("idp"),
      cpu: 1024,
      memoryLimitMiB: 2048,
      runtimePlatform: {
        cpuArchitecture,
        operatingSystemFamily: ecs.OperatingSystemFamily.LINUX,
      },
    });
    grantGuardDutyAgentPull(taskDefinition);

    const image =
      props.image ??
      ecs.ContainerImage.fromAsset(fromRoot("idp", "keycloak"), {
        platform:
          cpuArchitecture === ecs.CpuArchitecture.ARM64
            ? Platform.LINUX_ARM64
            : Platform.LINUX_AMD64,
      });

    const healthPath = `${IDP_PATH_PREFIX}/health/ready`;
    this.keycloakContainer = taskDefinition.addContainer("Keycloak", {
      containerName: "keycloak",
      image,
      essential: true,
      portMappings: [{ containerPort: IDP_CONTAINER_PORT }],
      environment: {
        // Fixed public base URL: the issuer never follows a request's Host header.
        KC_HOSTNAME: idpPublicBaseUrl(props.entryOrigin),
        // TLS ends at the entry; the task speaks HTTP inside the VPC.
        KC_HTTP_ENABLED: "true",
        KC_HTTP_PORT: String(IDP_CONTAINER_PORT),
        KC_HTTP_MANAGEMENT_PORT: String(IDP_MANAGEMENT_PORT),
        KC_PROXY_HEADERS: "xforwarded",
        KC_PROXY_TRUSTED_ADDRESSES:
          props.trustedProxyCidr ?? props.vpc.vpcCidrBlock,
        KC_DB_URL_HOST: this.database.instanceEndpoint.hostname,
        KC_DB_URL_PORT: cdk.Token.asString(this.database.instanceEndpoint.port),
        KC_DB_URL_DATABASE: "keycloak",
        KC_DB_URL_PROPERTIES: "?sslmode=require",
        KC_BOOTSTRAP_ADMIN_CLIENT_ID: IDP_BOOTSTRAP_CLIENT_ID,
        // Successful sign-ins are logged too (failures already are); events carry no token or password.
        KC_SPI_EVENTS_LISTENER_JBOSS_LOGGING_SUCCESS_LEVEL: "info",
        JAVA_OPTS_KC_HEAP: "-XX:MaxRAMPercentage=70",
      },
      secrets: {
        KC_DB_USERNAME: ecs.Secret.fromSecretsManager(
          databaseSecret,
          "username",
        ),
        KC_DB_PASSWORD: ecs.Secret.fromSecretsManager(
          databaseSecret,
          "password",
        ),
        KC_BOOTSTRAP_ADMIN_CLIENT_SECRET:
          ecs.Secret.fromSecretsManager(bootstrapSecret),
      },
      logging: ecs.LogDrivers.awsLogs({ logGroup, streamPrefix: "keycloak" }),
      healthCheck: {
        // The image has no curl; bash can open the management port itself.
        command: [
          "CMD",
          "bash",
          "-c",
          `exec 3<>/dev/tcp/127.0.0.1/${IDP_MANAGEMENT_PORT} && printf 'GET ${healthPath} HTTP/1.1\\r\\nHost: localhost\\r\\nConnection: close\\r\\n\\r\\n' >&3 && grep -q '"status": "UP"' <&3`,
        ],
        interval: cdk.Duration.seconds(30),
        timeout: cdk.Duration.seconds(5),
        retries: 3,
        startPeriod: cdk.Duration.seconds(180),
      },
    });

    // JWKS-only listener: what token verifiers may reach. It forwards exactly one
    // path to Keycloak on localhost; the admin API, the master realm and the login
    // endpoints on port 8080 stay out of the verifiers' reach.
    taskDefinition.addContainer("JwksListener", {
      containerName: "jwks",
      image:
        props.jwksListenerImage ??
        ecs.ContainerImage.fromAsset(fromRoot("idp", "jwks-proxy"), {
          platform:
            cpuArchitecture === ecs.CpuArchitecture.ARM64
              ? Platform.LINUX_ARM64
              : Platform.LINUX_AMD64,
        }),
      essential: true,
      portMappings: [{ containerPort: IDP_JWKS_PORT }],
      environment: {
        JWKS_LISTEN_PORT: String(IDP_JWKS_PORT),
        JWKS_UPSTREAM: `127.0.0.1:${IDP_CONTAINER_PORT}`,
      },
      logging: ecs.LogDrivers.awsLogs({ logGroup, streamPrefix: "jwks" }),
      healthCheck: {
        command: [
          "CMD-SHELL",
          `wget -q -O /dev/null http://127.0.0.1:${IDP_JWKS_PORT}/healthz || exit 1`,
        ],
        interval: cdk.Duration.seconds(30),
        timeout: cdk.Duration.seconds(5),
        retries: 3,
        startPeriod: cdk.Duration.seconds(10),
      },
    });

    const cluster =
      props.cluster ??
      new ecs.Cluster(this, "Cluster", {
        clusterName: this.prefixed("idp-cluster"),
        vpc: props.vpc,
      });

    this.service = new ecs.FargateService(this, "Service", {
      serviceName: this.prefixed("idp"),
      cluster,
      taskDefinition,
      desiredCount: 1,
      vpcSubnets,
      securityGroups: [this.securityGroup],
      assignPublicIp: false,
      cloudMapOptions: {
        cloudMapNamespace: props.cloudMapNamespace,
        name: IDP_SERVICE_DISCOVERY_NAME,
        dnsRecordType: servicediscovery.DnsRecordType.A,
        dnsTtl: cdk.Duration.seconds(10),
      },
      circuitBreaker: { rollback: true },
      // One task with a local cache: stop the old task before starting the new
      // one, so two tasks with separate login-session caches never overlap.
      minHealthyPercent: 0,
      maxHealthyPercent: 100,
    });
    this.service.node.addDependency(this.database);

    // ── Initializer ──────────────────────────────────────────────────────────
    const initDir = fromRoot("idp", "init");
    const applicationLimit =
      props.applicationLimit ?? DEFAULT_APPLICATION_LIMIT;
    const applicationTtlDays =
      props.applicationTtlDays ?? DEFAULT_APPLICATION_TTL_DAYS;
    const applicationGroups =
      props.applicationGroups ?? DEFAULT_APPLICATION_GROUPS;
    if (
      !Number.isInteger(applicationLimit) ||
      applicationLimit < 1 ||
      applicationLimit > 10000 ||
      !Number.isInteger(applicationTtlDays) ||
      applicationTtlDays < 1 ||
      applicationTtlDays > 365
    ) {
      throw new Error(
        "SelfHostedIdp: applicationLimit is a whole number from 1 to 10000 and applicationTtlDays from 1 to 365",
      );
    }
    if (
      applicationGroups.some(
        (group) =>
          group === adminGroup ||
          group === CONSOLE_ADMIN_GROUP ||
          !/^[A-Za-z0-9._-]+$/.test(group),
      )
    ) {
      // An approval decided in the console must never make an administrator,
      // of COA or of the console itself.
      throw new Error(
        `SelfHostedIdp: applicationGroups may not name ${adminGroup} or ${CONSOLE_ADMIN_GROUP}, and a group name is letters, digits, '.', '_' or '-'`,
      );
    }
    const applicationSettings = {
      IDP_APPLICATION_LIMIT: String(applicationLimit),
      IDP_APPLICATION_TTL_DAYS: String(applicationTtlDays),
      IDP_APPLICATION_GROUPS: applicationGroups.join(","),
    };
    this.initializerFunction = new lambda.Function(this, "Initializer", {
      functionName: this.prefixed("idp-init"),
      description:
        "Creates the identity provider's realm, clients, Admin group and first administrator; users, service identities and login clients",
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      handler: "handler.handler",
      code: lambda.Code.fromAsset(initDir, {
        exclude: ["__pycache__", "*.pyc"],
      }),
      timeout: cdk.Duration.minutes(10),
      memorySize: 256,
      vpc: props.vpc,
      vpcSubnets,
      securityGroups: [initializerSecurityGroup],
      logGroup: new logs.LogGroup(this, "InitializerLogGroup", {
        logGroupName: `/aws/lambda/${this.prefixed("idp-init")}`,
        retention: logs.RetentionDays.ONE_MONTH,
        removalPolicy: cdk.RemovalPolicy.DESTROY,
      }),
      environment: {
        IDP_INTERNAL_URL: `${this.internalOrigin}${IDP_PATH_PREFIX}`,
        IDP_ENTRY_ORIGIN: props.entryOrigin,
        // The one public client the initializer keeps: the MCP proxy's.
        IDP_CLIENT_ID: IDP_MCP_CLIENT_ID,
        IDP_ADMIN_GROUP: adminGroup,
        ...(firstAdmin.username && {
          IDP_ADMIN_USERNAME: firstAdmin.username,
        }),
        ...(firstAdmin.email && { IDP_ADMIN_EMAIL: firstAdmin.email }),
        IDP_BOOTSTRAP_CLIENT_ID: IDP_BOOTSTRAP_CLIENT_ID,
        IDP_BOOTSTRAP_SECRET_ARN: bootstrapSecret.secretArn,
        IDP_ADMIN_PASSWORD_SECRET_ARN: this.adminPasswordSecret.secretArn,
        IDP_USER_SECRET_PREFIX: this.userSecretPrefix,
        // Login clients (ensure-/rotate-/delete-login-client, and those the
        // deployment declares): where their credentials are written.
        IDP_LOGIN_SECRET_PREFIX: this.loginSecretPrefix,
        // Service identities (add-/rotate-/disable-/enable-/delete-service-identity).
        // Always here: the identity is created before it can be configured anywhere.
        IDP_SERVICE_SECRET_PREFIX: serviceSecretPrefix,
        IDP_SERVICE_RATE_TABLE: serviceRateTable,
        IDP_SERVICE_RUNTIME_PARAMETER_PREFIX: serviceParameterPrefix,
        IDP_EXTRA_REDIRECT_URIS: (props.extraRedirectUris ?? []).join(","),
        // The Launchpad client of the shared realm: its id, and the origin its
        // redirect URI and post-logout URI are under.
        IDP_LAUNCHPAD_CLIENT_ID: LAUNCHPAD_CLIENT_ID,
        IDP_LAUNCHPAD_ORIGIN: props.launchpadOrigin,
        // Applications for an account: the initializer opens the registration
        // page at the end of a run, by the same rule the applications function
        // applies afterwards.
        ...applicationSettings,
      },
    });
    bootstrapSecret.grantRead(this.initializerFunction);
    this.adminPasswordSecret.grantRead(this.initializerFunction);
    // Temporary passwords generated by add-user, under this deployment's own prefix only.
    this.initializerFunction.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "secretsmanager:CreateSecret",
          "secretsmanager:PutSecretValue",
          "secretsmanager:DeleteSecret",
        ],
        resources: [
          stack.formatArn({
            service: "secretsmanager",
            resource: "secret",
            resourceName: `${this.userSecretPrefix}*`,
            arnFormat: cdk.ArnFormat.COLON_RESOURCE_NAME,
          }),
        ],
      }),
    );

    // Client credentials of login clients, under their own prefix only. The
    // function writes them and never reads them back.
    this.initializerFunction.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "secretsmanager:CreateSecret",
          "secretsmanager:PutSecretValue",
          "secretsmanager:DeleteSecret",
        ],
        resources: [
          stack.formatArn({
            service: "secretsmanager",
            resource: "secret",
            resourceName: `${this.loginSecretPrefix}*`,
            arnFormat: cdk.ArnFormat.COLON_RESOURCE_NAME,
          }),
        ],
      }),
    );

    // Client credentials of service identities, under their own prefix only.
    this.initializerFunction.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "secretsmanager:CreateSecret",
          "secretsmanager:PutSecretValue",
          "secretsmanager:DeleteSecret",
        ],
        resources: [
          stack.formatArn({
            service: "secretsmanager",
            resource: "secret",
            resourceName: `${serviceSecretPrefix}*`,
            arnFormat: cdk.ArnFormat.COLON_RESOURCE_NAME,
          }),
        ],
      }),
    );
    // The control item of a service identity (enabled, limits): one item per
    // principal in the service runtimes' table (created by the MCP stack with
    // the first service runtime; named here, not imported, so this stack does
    // not depend on it). Enabling first reads the item and the parameter in
    // which the MCP stack records the deployed runtime.
    this.initializerFunction.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["ssm:GetParameter"],
        resources: [
          stack.formatArn({
            service: "ssm",
            resource: "parameter",
            resourceName: `${serviceParameterPrefix.replace(/^\//, "")}*`,
          }),
        ],
      }),
    );
    this.initializerFunction.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["dynamodb:GetItem", "dynamodb:UpdateItem"],
        resources: [
          stack.formatArn({
            service: "dynamodb",
            resource: "table",
            resourceName: serviceRateTable,
          }),
        ],
        conditions: {
          "ForAllValues:StringLike": {
            "dynamodb:LeadingKeys": ["SERVICE#*"],
          },
        },
      }),
    );

    // ── Directory: the read-only function ────────────────────────────────────
    // Same code, another entry point (handler.directory_handler): `get-user`
    // and nothing else. What it is given is what that takes: the provider's
    // address inside the VPC and the bootstrap credential it authenticates
    // with. It has a role of its own, which can read that one secret and write
    // nothing: no user, login-client or service secret, no table, no parameter.
    // It shares the initializer's security group, i.e. the same way to the
    // provider's port and to the AWS endpoints, and no other.
    this.directoryFunction = new lambda.Function(this, "Directory", {
      functionName: this.prefixed("idp-directory"),
      description:
        "Read-only: whether a person exists at the identity provider and may sign in (get-user); refuses every other action",
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      handler: "handler.directory_handler",
      code: lambda.Code.fromAsset(initDir, {
        exclude: ["__pycache__", "*.pyc"],
      }),
      timeout: cdk.Duration.seconds(30),
      memorySize: 256,
      vpc: props.vpc,
      vpcSubnets,
      securityGroups: [initializerSecurityGroup],
      logGroup: new logs.LogGroup(this, "DirectoryLogGroup", {
        logGroupName: `/aws/lambda/${this.prefixed("idp-directory")}`,
        retention: logs.RetentionDays.ONE_MONTH,
        removalPolicy: cdk.RemovalPolicy.DESTROY,
      }),
      environment: {
        IDP_INTERNAL_URL: `${this.internalOrigin}${IDP_PATH_PREFIX}`,
        IDP_ENTRY_ORIGIN: props.entryOrigin,
        IDP_BOOTSTRAP_CLIENT_ID: IDP_BOOTSTRAP_CLIENT_ID,
        IDP_BOOTSTRAP_SECRET_ARN: bootstrapSecret.secretArn,
      },
    });
    bootstrapSecret.grantRead(this.directoryFunction);

    // ── Applications: the function that decides applications for an account ──
    // The same code behind a third entry point (handler.applications_handler):
    // list-, approve-, reject- and sweep-applications, and nothing else. Like
    // the read-only function it has a role of its own that reads the bootstrap
    // credential and can write nothing in AWS: no secret, no table, no
    // parameter. What it changes, it changes at the provider — on an account
    // that may not sign in yet, and on one an approval let in (the delete) —
    // and the one thing it asks of AWS besides is the data service's grants
    // function, to take back the grants of an account it ends or of an address
    // it gives out (below).
    this.applicationsFunction = new lambda.Function(this, "Applications", {
      functionName: this.prefixed("idp-applications"),
      description:
        "Applications for an account: list, approve, reject, clear out (accounts that may not sign in yet only); refuses every other action",
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.ARM_64,
      handler: "handler.applications_handler",
      code: lambda.Code.fromAsset(initDir, {
        exclude: ["__pycache__", "*.pyc"],
      }),
      timeout: cdk.Duration.seconds(60),
      memorySize: 256,
      vpc: props.vpc,
      vpcSubnets,
      securityGroups: [initializerSecurityGroup],
      logGroup: new logs.LogGroup(this, "ApplicationsLogGroup", {
        logGroupName: `/aws/lambda/${this.prefixed("idp-applications")}`,
        retention: logs.RetentionDays.ONE_MONTH,
        removalPolicy: cdk.RemovalPolicy.DESTROY,
      }),
      environment: {
        IDP_INTERNAL_URL: `${this.internalOrigin}${IDP_PATH_PREFIX}`,
        IDP_ENTRY_ORIGIN: props.entryOrigin,
        IDP_BOOTSTRAP_CLIENT_ID: IDP_BOOTSTRAP_CLIENT_ID,
        IDP_BOOTSTRAP_SECRET_ARN: bootstrapSecret.secretArn,
        // Named so that the function can refuse it as a group of an approval.
        IDP_ADMIN_GROUP: adminGroup,
        // Named so that the function never deletes it, whatever the account
        // looks like at the provider (one of several things that hold a
        // delete back; idp/init/applications.py).
        IDP_ADMIN_USERNAME: this.adminLoginName,
        ...applicationSettings,
      },
    });
    bootstrapSecret.grantRead(this.applicationsFunction);
    // The two functions that end an account or give out an address have the
    // data service take back the grants made to that account or address first:
    // each may invoke the data service's grants function, and nothing else of it.
    letTakeAccountGrantsBack(this, this.applicationsFunction);
    letTakeAccountGrantsBack(this, this.initializerFunction);
    // Old applications are cleared out, and the registration page is opened or
    // closed by the rule, without anybody asking: the function invokes itself
    // on a schedule with the one action that takes no argument.
    new events.Rule(this, "ApplicationsSweep", {
      ruleName: this.prefixed("idp-applications-sweep"),
      description:
        "Deletes applications for an account nobody decided in time, and opens or closes the registration page by the rule",
      schedule: events.Schedule.rate(
        cdk.Duration.minutes(APPLICATION_SWEEP_MINUTES),
      ),
      targets: [
        new targets.LambdaFunction(this.applicationsFunction, {
          event: events.RuleTargetInput.fromObject({
            action: "sweep-applications",
          }),
          retryAttempts: 0,
        }),
      ],
    });

    // The function is the custom resource's service token itself and answers
    // CloudFormation's response URL (idp/init/handler.py). No provider framework:
    // the only Lambda runtime this construct depends on is python3.12.
    const initialization = new cdk.CustomResource(this, "Initialization", {
      serviceToken: this.initializerFunction.functionArn,
      // Bounded wait if the function dies without answering (default is one hour).
      serviceTimeout: cdk.Duration.minutes(15),
      resourceType: "Custom::CoaIdpInitialization",
      properties: {
        // Any change re-runs the idempotent initializer.
        EntryOrigin: props.entryOrigin,
        AdminUsername: firstAdmin.username ?? "",
        AdminEmail: firstAdmin.email ?? "",
        AdminGroup: adminGroup,
        ExtraRedirectUris: props.extraRedirectUris ?? [],
        LaunchpadOrigin: props.launchpadOrigin,
        InitializerCode: cdk.FileSystem.fingerprint(initDir, {
          exclude: ["__pycache__", "*.pyc"],
        }),
      },
    });
    initialization.node.addDependency(this.service);
  }

  /**
   * Make Keycloak trust a certificate authority for the https calls it makes
   * itself: the back-channel logout call to the Launchpad console, whose
   * certificate the entry's authority issued. `caCertificate` is the SSM
   * parameter that holds the CA certificate (public, PEM); the container gets
   * its value at start and the image's entry point adds it to the truststore
   * (idp/keycloak/entrypoint.sh). `fingerprintSha256` changes when the
   * authority is replaced, so that the task is replaced with it.
   */
  public trustCertificateAuthority(
    caCertificate: ssm.IStringParameter,
    fingerprintSha256: string,
  ): void {
    if (this.trustsCertificateAuthority) {
      throw new Error(
        "SelfHostedIdp.trustCertificateAuthority: one authority, set once",
      );
    }
    this.trustsCertificateAuthority = true;
    this.keycloakContainer.addSecret(
      "KC_TRUSTED_CA_PEM",
      ecs.Secret.fromSsmParameter(caCertificate),
    );
    this.keycloakContainer.addEnvironment(
      "KC_TRUSTED_CA_FINGERPRINT",
      fingerprintSha256,
    );
  }

  /**
   * Admit the entry service to the identity provider's HTTP port (8080), which
   * serves everything including the admin API. Only the entry service — which
   * forwards two path prefixes and nothing else — and the initializer belong here.
   * Token verifiers use {@link allowJwksFrom}.
   */
  public allowFrom(peer: ec2.IConnectable, description?: string): void {
    this.securityGroup.connections.allowFrom(
      peer,
      ec2.Port.tcp(IDP_CONTAINER_PORT),
      description ?? "Entry service to the identity provider",
    );
  }

  /**
   * Admit a token verifier (API authorizer, MCP server, serve runtime, entry
   * service) to the JWKS-only listener (8081). It can read the signing keys at
   * {@link internalJwksUri} and nothing else.
   */
  public allowJwksFrom(peer: ec2.IConnectable, description?: string): void {
    this.securityGroup.connections.allowFrom(
      peer,
      ec2.Port.tcp(IDP_JWKS_PORT),
      description ?? "Token verifier to the JWKS-only listener",
    );
  }
}
