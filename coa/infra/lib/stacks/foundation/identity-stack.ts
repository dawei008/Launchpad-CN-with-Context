// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as rds from "aws-cdk-lib/aws-rds";
import { Construct } from "constructs";
import { SCLStack } from "../../constructs/scl-stack";
import {
  LAUNCHPAD_CLIENT_ID,
  idpIssuerUrl,
  SelfHostedIdp,
  launchpadRedirectUri,
} from "../../constructs/cn/idp";
import {
  EntryAddress,
  IssuedServerCertificate,
  PublicEntry,
  isIpv4Address,
} from "../../constructs/cn/entry";
import { IDP_POSTGRES_VERSION_DEFAULT } from "../../utils/deployment-switches";
import { EntryRole } from "../entry-wiring";
import { resolvePreferIpv4BuildArgs } from "../../context";
import { mirroredContainerImage } from "../../utils/image-build-sources";
import { IdpAuthenticationStackProps, IdpType, SsmConfig } from "../../types";
import { IdpAuthenticationStack } from "./idp-authentication-stack";
import { NetworkStack } from "./network-stack";

/** Public port of the unified entry (docs/cn/interfaces/entry-contract.md). */
export const ENTRY_PORT = 8443;
/** Name of the Launchpad console's server certificate among the entry's additional certificates. */
const LAUNCHPAD_CERTIFICATE = "Launchpad";

export interface IdentityStackProps extends cdk.StackProps {
  /** Network stack: VPC, Cloud Map namespace, and the API authorizer's security group. */
  readonly network: NetworkStack;
  /** Login name of the first administrator, when it is not an e-mail address (`admin`). */
  readonly initialAdminUsername?: string;
  /** E-mail of the first administrator. One of the two is required (SelfHostedIdpProps). */
  readonly initialAdminEmail?: string;
  /**
   * An OpenID Connect provider that is not deployed with the product
   * (`identity_provider=external`). With it this stack holds the entry and
   * nothing of an identity provider: no Keycloak service, no database, no
   * initializer or directory function. Default: none (the bundled provider).
   */
  readonly externalProvider?: ExternalIdentityProvider;
}

/**
 * What the entry needs to know of an identity provider it does not run
 * ({@link externalIdpAuthProps} reads it from the deployment's configuration).
 */
export interface ExternalIdentityProvider {
  /** The issuer, exactly as the provider writes it into `iss`. */
  readonly issuerUrl: string;
  /** Where the provider publishes its signing keys (`jwks_uri` of its discovery document; https). */
  readonly jwksUri: string;
  /** Client id of the MCP command-line proxy at that provider: `aud` of the ID token on the MCP endpoint. */
  readonly mcpClientId: string;
  /** Audience of the token the console's back end forwards. */
  readonly consoleAudience: string;
  /** Client that token is issued to (`azp`). Without it the entry accepts no console token. */
  readonly consoleAuthorizedParty?: string;
  /** The provider's `userinfo` endpoint. Without it the entry does not ask whether a token is still good. */
  readonly userinfoUrl?: string;
}

/**
 * Foundation stack of the unified entry (its load balancer, certificate,
 * service and site bucket) and COA's own OIDC identity provider, which the
 * Launchpad console shares.
 *
 * The identity provider is the default and the only one deployed with the
 * product. A deployment that signs its users in at another OpenID Connect
 * provider (`externalProvider`) gets the entry alone: everything below that
 * speaks of the identity provider's service, ports, initializer or realm then
 * does not exist, and the entry is told the other provider's issuer, key
 * address and names instead (docs/cn/interfaces/external-idp.md).
 *
 * It belongs to deployment phase 1, with the network and eni-warm stacks. It
 * depends on the network stack only; no phase-1 stack may depend on a phase-2
 * stack.
 *
 * The realm is the environment's, shared by every application that signs users
 * in through this identity provider. Its name is `platform` (`IDP_REALM`),
 * fixed: no context key or variable names another.
 *
 * Network (docs/cn/interfaces/idp.md §4, §6):
 *  - port 8080 (Keycloak, admin API included) admits the initializer and the
 *    entry service, which forwards two path prefixes and nothing else;
 *  - port 8081 (JWKS-only listener) admits token verifiers: the API authorizer's
 *    group from the network stack, and the `JwksClient` group created here,
 *    which the serve and MCP runtimes attach as an additional group. Both rules
 *    therefore live in this stack and point at phase-1 resources only.
 *
 * Addresses: this stack allocates none. Both public addresses of the
 * environment are allocated before anything else by the addresses stack
 * (`platform/addresses/`) and handed in, all three required:
 *  - `entry_eip_allocation_id` + `entry_ip_address`
 *    (`SCL_ENTRY_EIP_ALLOCATION_ID`, `SCL_ENTRY_IP_ADDRESS`): the entry's
 *    Elastic IP. It is part of the token issuer and of the entry's certificate;
 *  - `launchpad_origin` (`SCL_LAUNCHPAD_ORIGIN`): `https://<address>:<port>` of
 *    the Launchpad console. The initializer registers the Launchpad client's
 *    redirect URI under it and the entry's authority issues the console's
 *    server certificate for it, both on the first deployment of this stack,
 *    before the Launchpad console exists.
 *
 * One more address is handed in with them. It is optional here only because an
 * environment whose host stack owns its address learns it once its
 * Launchpad host exists, and is then deployed again:
 *  - `launchpad_host_address` (`SCL_LAUNCHPAD_HOST_ADDRESS`): the Launchpad
 *    host's own Elastic IP — the addresses stack's `HostIpAddress`, so it is
 *    known on the first deployment of this stack, before the host exists (the
 *    host stack associates that address and allocates none). It is the
 *    address every console user's request reaches the entry from (COA's pages
 *    are routes of the console, and its host forwards their calls), so the
 *    entry is told that this one address is shared: it may hold half of each
 *    per-address total instead of one address's share. The console's
 *    certificate names it too, so that the built-in administrator who reaches
 *    the host directly gets a certificate that matches. The console's origin,
 *    its redirect URI and the identity provider's way out stay on the
 *    console's address.
 */
export class IdentityStack extends SCLStack {
  /** The self-hosted identity provider; absent with an external one. */
  private readonly bundledIdp?: SelfHostedIdp;
  /** The issuer every verifier compares `iss` with: the bundled provider's, or the external one's. */
  public readonly issuerUrl: string;
  /** `https://<Elastic IP>:8443`. */
  public readonly entryOrigin: string;
  /** The entry's Elastic IP address. */
  public readonly entryIpAddress: string;
  /** Allocation id of the Elastic IP (for the entry's load balancer). */
  public readonly entryAllocationId: string;
  /** The entry's address construct. */
  public readonly entryAddress: EntryAddress;
  /** `https://<address>:<port>` of the Launchpad console, as handed in. */
  public readonly launchpadOrigin: string;
  /**
   * The Launchpad console's server certificate, issued by the entry's authority:
   * its secret (`{ "certificate": <PEM>, "privateKey": <PEM> }`, for the console
   * host only), fingerprint and expiry.
   */
  public readonly launchpadCertificate: IssuedServerCertificate;
  /** The addresses the console's certificate names: the console's, then the host's own when given. */
  public readonly launchpadCertificateAddresses: string[];
  /** The unified entry: load balancer, service, site bucket, certificate. */
  public readonly entry: PublicEntry;
  /**
   * The entry's task role, as the one value every other stack takes: the only
   * principal the private API admits, the caller the API-authentication wrapper
   * expects, and the grantee of the entry's back-end permissions.
   */
  public readonly entryRole: EntryRole;
  /**
   * Group a token verifier attaches, in addition to its own, to reach the
   * identity provider's JWKS-only listener (8081) and nothing else there.
   */
  public readonly jwksClientSecurityGroup: ec2.SecurityGroup;

  constructor(scope: Construct, id: string, props: IdentityStackProps) {
    super(scope, id, props);
    this.addComponentTag("foundation");

    // ── The two public addresses, both handed in ───────────────────────────
    // Allocated by the addresses stack before this one; nothing is allocated here.
    this.entryAddress = new EntryAddress(this, "EntryAddress", {
      port: ENTRY_PORT,
      ...this.entryElasticIpFromContext(),
    });
    this.entryAllocationId = this.entryAddress.allocationId;
    this.entryIpAddress = this.entryAddress.ipAddress;
    this.entryOrigin = this.entryAddress.origin;
    const launchpad = this.launchpadOriginFromContext();
    this.launchpadOrigin = launchpad.origin;
    const launchpadHostAddress = this.launchpadHostAddressFromContext(
      launchpad.ipAddress,
    );
    this.launchpadCertificateAddresses = [
      launchpad.ipAddress,
      ...(launchpadHostAddress ? [launchpadHostAddress] : []),
    ];

    // The three images these constructs build, only when a base image or a
    // package index is set for the build host; otherwise the constructs build
    // them themselves.
    const external = props.externalProvider;
    const keycloakImage = external
      ? undefined
      : mirroredContainerImage(this, "keycloak", ["idp", "keycloak"]);
    const jwksProxyImage = external
      ? undefined
      : mirroredContainerImage(this, "jwks-proxy", ["idp", "jwks-proxy"]);
    const entryImage = mirroredContainerImage(
      this,
      "entry",
      ["entry"],
      ecs.CpuArchitecture.X86_64,
      resolvePreferIpv4BuildArgs(this),
    );

    // ── Identity provider ──────────────────────────────────────────────────
    // The one deployed with the product, unless the deployment names another.
    const idp = external
      ? undefined
      : new SelfHostedIdp(this, "Idp", {
          vpc: props.network.vpc,
          cloudMapNamespace: props.network.serviceNamespace,
          entryOrigin: this.entryOrigin,
          launchpadOrigin: this.launchpadOrigin,
          initialAdminUsername: props.initialAdminUsername,
          initialAdminEmail: props.initialAdminEmail,
          ...this.postgresVersionFromContext(),
          ...(keycloakImage && { image: keycloakImage }),
          ...(jwksProxyImage && { jwksListenerImage: jwksProxyImage }),
        });
    this.bundledIdp = idp;
    this.issuerUrl = idp ? idp.issuerUrl : external!.issuerUrl;
    const consoleAddresses = launchpadHostAddress ? [launchpadHostAddress] : [];

    // ── The unified entry ──────────────────────────────────────────────────
    // The one public listener of the deployment. It forwards sign-in traffic to
    // the identity provider's main port and verifies tokens with its keys, so it
    // is admitted to both ports; nothing else but the initializer reaches 8080.
    // It may invoke no runtime until the stacks that own the runtimes grant the
    // exact ARNs (`runtimeInvokeGrant: "none"`).
    this.entry = new PublicEntry(this, "Entry", {
      vpc: props.network.vpc,
      address: this.entryAddress,
      // Only the bundled provider is reached through the entry (`/idp/…`).
      ...(idp && { idpOrigin: idp.internalOrigin }),
      tokenVerification: idp
        ? {
            issuerUrl: idp.issuerUrl,
            // Two rules. A person's own MCP client presents the MCP proxy's ID
            // token, on the MCP endpoint only. Everything else a user does arrives
            // from the Launchpad console's host, which forwards the requests of
            // COA's pages with the token its back end holds for that user: the
            // console audience, issued to the console's client, and only from the
            // host's own address. Until that address is handed in
            // (launchpad_host_address, the addresses stack's `HostIpAddress`) no
            // console token is accepted at all.
            mcpClientIds: [idp.oidcSettings.mcpClientId],
            console: {
              audience: idp.oidcSettings.clientId,
              authorizedParties: [LAUNCHPAD_CLIENT_ID],
              addresses: consoleAddresses,
              // Asked inside the VPC, on the provider's own port.
              userinfoUrl: idp.internalUserinfoUrl,
            },
            jwksUri: idp.internalJwksUri,
            internalJwksDomain: idp.internalJwksDomain,
          }
        : {
            // The same two rules with the other provider's names. What it
            // cannot give is left out, and the entry then refuses instead of
            // guessing: no client named for the console's token, no console
            // token; no userinfo address, the token is not confirmed online.
            issuerUrl: external!.issuerUrl,
            mcpClientIds: [external!.mcpClientId],
            ...(external!.consoleAuthorizedParty && {
              console: {
                audience: external!.consoleAudience,
                authorizedParties: [external!.consoleAuthorizedParty],
                addresses: consoleAddresses,
                ...(external!.userinfoUrl
                  ? { userinfoUrl: external!.userinfoUrl }
                  : { onlineCheck: false }),
              },
            }),
            jwksUri: external!.jwksUri,
          },
      runtimeInvokeGrant: "none",
      // One more server certificate from the entry's authority, for the Launchpad
      // console's address: who imported the CA certificate trusts both origins.
      // Every console user's request arrives from the console's host.
      ...(launchpadHostAddress && { sharedAddresses: [launchpadHostAddress] }),
      // Renewal: a changed entry_certificate_generation issues both server
      // certificates again from the same authority; a changed
      // entry_ca_generation replaces the authority (every client then imports
      // the new CA certificate; scripts/deploy.sh asks for a confirmation).
      certificateGeneration: this.contextText("entry_certificate_generation"),
      caGeneration: this.contextText("entry_ca_generation"),
      additionalCertificates: [
        {
          name: LAUNCHPAD_CERTIFICATE,
          secretName: `${this.prefixed("entry")}/launchpad-tls`,
          secretDescription:
            "Server certificate and private key of the Launchpad console, issued by the COA entry's " +
            "certificate authority. Written by the entry certificate custom resource.",
          ipAddresses: this.launchpadCertificateAddresses,
        },
      ],
      // The entry authenticates /api/ itself: `entry-iam` makes the construct
      // set ENTRY_API_AUTH and let the role read the authorizer and
      // download-bucket parameters.
      apiAuth: "entry-iam",
      ...(entryImage && { image: entryImage }),
      ...this.entryMemoryFromContext(),
      environment: this.entryBodyBudgetsFromContext(),
    });
    this.launchpadCertificate =
      this.entry.certificate.additionalCertificates[LAUNCHPAD_CERTIFICATE];
    // Keycloak calls the Launchpad console over https (back-channel logout); the
    // console's certificate is issued by the entry's authority, so Keycloak trusts it.
    if (idp) {
      idp.trustCertificateAuthority(
        this.entry.certificate.caCertificateParameter,
        this.entry.certificate.caFingerprintSha256,
      );
      idp.allowFrom(this.entry, "Entry to the identity provider");
      idp.allowJwksFrom(this.entry, "Entry to the JWKS-only listener");
    }
    // The caller the API's resource policy and the wrapper in front of the
    // integration Lambdas admit, as the construct names it.
    this.entryRole = {
      role: this.entry.taskRole,
      ...this.entry.apiCaller,
    };

    // ── Token verifiers: the JWKS-only listener, never the main port ───────
    if (idp) {
      idp.allowJwksFrom(
        props.network.authorizerSecurityGroup,
        "API authorizer to the JWKS-only listener",
      );
    }
    this.jwksClientSecurityGroup = new ec2.SecurityGroup(this, "JwksClientSG", {
      vpc: props.network.vpc,
      description: idp
        ? "Token verifiers (serve and MCP runtimes): egress to the JWKS-only listener of the identity provider only"
        : "Token verifiers (serve and MCP runtimes): egress to the key address of the identity provider (HTTPS) only",
      allowAllOutbound: false,
    });
    if (idp) {
      idp.allowJwksFrom(
        this.jwksClientSecurityGroup,
        "Token verifier runtimes to the JWKS-only listener",
      );
    } else {
      // The other provider's keys are at a public https address, on 443
      // (externalIdpAuthProps refuses another port): out through the NAT gateway.
      this.jwksClientSecurityGroup.addEgressRule(
        ec2.Peer.anyIpv4(),
        ec2.Port.tcp(443),
        "Signing keys of the identity provider (HTTPS)",
      );
    }

    // ── Outputs: what the configuration step between the phases reads ──────
    const output = (name: string, value: string, description: string) =>
      new cdk.CfnOutput(this, name, { value, description });
    output("EntryOrigin", this.entryOrigin, "Public origin of the entry");
    output("EntryIpAddress", this.entryIpAddress, "Elastic IP of the entry");
    output(
      "EntryAllocationId",
      this.entryAllocationId,
      "Allocation id of the entry's Elastic IP (owned by the addresses stack)",
    );
    output(
      "LaunchpadOrigin",
      this.launchpadOrigin,
      "Public origin of the Launchpad console, as handed in",
    );
    output(
      "LaunchpadRedirectUri",
      idp
        ? idp.launchpadRedirectUri
        : launchpadRedirectUri(this.launchpadOrigin),
      idp
        ? "Redirect URI of the Launchpad client in the shared realm"
        : "Redirect URI to register for the Launchpad console's client at the identity provider",
    );
    output(
      "LaunchpadTlsSecretArn",
      this.launchpadCertificate.tlsSecret.secretArn,
      "Secret holding the Launchpad console's server certificate and private key",
    );
    output(
      "LaunchpadCertificateAddresses",
      this.launchpadCertificateAddresses.join(","),
      "Addresses the Launchpad console's server certificate names (the console's; the host's own when given)",
    );
    output(
      "LaunchpadCertificateNotAfter",
      this.launchpadCertificate.notAfter,
      "Expiry of the Launchpad console's server certificate (no automatic renewal)",
    );
    output("IssuerUrl", this.issuerUrl, "OIDC issuer (public)");
    if (idp) {
      output(
        "InternalJwksUri",
        idp.internalJwksUri,
        "JWKS URL inside the VPC: the value of oidcSettings.jwksUri",
      );
      output(
        "InternalJwksDomain",
        idp.internalJwksDomain,
        "Cloud Map namespace of the identity provider",
      );
    }
    output(
      "EntryCaFingerprintSha256",
      this.entry.certificate.caFingerprintSha256,
      "SHA-256 fingerprint of the entry's certificate authority, to publish to users",
    );
    output(
      "EntryServerCertificateNotAfter",
      this.entry.certificate.serverCertificateNotAfter,
      "Expiry of the entry's server certificate (no automatic renewal)",
    );
    output(
      "EntryCaNotAfter",
      this.entry.certificate.caNotAfter,
      "Expiry of the entry's certificate authority (no automatic renewal; every client imports the next one)",
    );
    output(
      "EntryCertificateGeneration",
      this.entry.certificate.certificateGeneration,
      "Generation of the two server certificates (entry_certificate_generation): change it to renew them",
    );
    output(
      "EntryCaGeneration",
      this.entry.certificate.caGeneration,
      "Generation of the certificate authority (entry_ca_generation): a deploy with another value replaces the CA",
    );
    output(
      "EntrySiteBucketName",
      this.entry.siteBucket.bucketName,
      "Bucket the entry serves the web app from",
    );
    output("EntryRoleArn", this.entryRole.roleArn, "Task role of the entry");
    if (!idp) {
      // Accounts, clients and their secrets are the other provider's
      // administrator's: nothing below exists here.
      output(
        "IdentityProvider",
        "external",
        "The identity provider is not deployed with the product (identity_provider=external)",
      );
      return;
    }
    output(
      "InitializerFunctionName",
      idp.initializerFunction.functionName,
      "Lambda that initializes the realm and manages users",
    );
    output(
      "DirectoryFunctionName",
      idp.directoryFunction.functionName,
      "Read-only Lambda that answers get-user only; the one an application (the Launchpad console) may invoke",
    );
    output(
      "ApplicationsFunctionName",
      idp.applicationsFunction.functionName,
      "Lambda that lists, approves, rejects and clears out applications for an account, and nothing else; the Launchpad console may invoke it",
    );
    output(
      "AdminPasswordSecretName",
      idp.adminPasswordSecret.secretName,
      "Secrets Manager secret holding the first administrator's password",
    );
    output(
      "AdminLoginName",
      idp.adminLoginName,
      "What the first administrator signs in with (the initial password is temporary)",
    );
    output(
      "LoginClientSecretPrefix",
      idp.loginSecretPrefix,
      "Name prefix of the secrets holding login clients' credentials (<prefix><client id>)",
    );
  }

  /**
   * The identity provider deployed with the product. A deployment with an
   * external provider has none: whatever asks for it there is asking for
   * something that is the other provider's to give.
   */
  public get idp(): SelfHostedIdp {
    if (!this.bundledIdp) {
      throw new Error(
        "IdentityStack.idp: this deployment signs in at an external identity provider " +
          "(identity_provider=external); no identity provider is deployed with it.",
      );
    }
    return this.bundledIdp;
  }

  /**
   * `entry_memory_mib` (`SCL_ENTRY_MEMORY_MIB`): memory of the entry task, one
   * of the sizes the construct accepts. Unset: the construct's default (4096),
   * which is what its connection cap and body budgets need (entry.md §14.6).
   */
  private entryMemoryFromContext(): { memoryLimitMiB?: number } {
    const raw: unknown = this.node.tryGetContext("entry_memory_mib");
    const text = raw === undefined || raw === null ? "" : String(raw).trim();
    if (text === "") return {};
    if (!["1024", "2048", "3072", "4096"].includes(text)) {
      throw new Error(
        `entry_memory_mib must be 1024, 2048, 3072 or 4096, got "${text}"`,
      );
    }
    return { memoryLimitMiB: Number(text) };
  }

  /**
   * The entry's request-body budgets (entry.md §14.4), each from a context key
   * and only when set; unset, the entry's own defaults apply and no variable
   * is added. The entry itself refuses an inconsistent set at start.
   */
  private entryBodyBudgetsFromContext(): Record<string, string> {
    const keys: Record<string, string> = {
      entry_api_body_budget_bytes: "ENTRY_API_BODY_BUDGET_BYTES",
      entry_api_body_user_share_bytes: "ENTRY_API_BODY_USER_SHARE_BYTES",
      entry_api_body_address_share_bytes: "ENTRY_API_BODY_ADDRESS_SHARE_BYTES",
    };
    const environment: Record<string, string> = {};
    for (const [key, variable] of Object.entries(keys)) {
      const raw: unknown = this.node.tryGetContext(key);
      const text = raw === undefined || raw === null ? "" : String(raw).trim();
      if (text === "") continue;
      if (!/^[1-9]\d*$/.test(text)) {
        throw new Error(
          `${key} must be a whole number of bytes, got "${text}"`,
        );
      }
      environment[variable] = text;
    }
    return environment;
  }

  /**
   * `idp_postgres_version` (`SCL_IDP_POSTGRES_VERSION`): a full PostgreSQL
   * version such as `16.9` for the identity provider's database. Without it
   * `IDP_POSTGRES_VERSION_DEFAULT` applies.
   */
  private postgresVersionFromContext(): {
    postgresVersion: rds.PostgresEngineVersion;
  } {
    const raw: unknown = this.node.tryGetContext("idp_postgres_version");
    const explicit =
      raw === undefined || raw === null ? "" : String(raw).trim();
    const version = explicit || IDP_POSTGRES_VERSION_DEFAULT;
    const match = /^(\d{2})\.\d+$/.exec(version);
    if (!match) {
      throw new Error(
        `idp_postgres_version must be a full PostgreSQL version such as 16.9, got "${version}"`,
      );
    }
    return {
      postgresVersion: rds.PostgresEngineVersion.of(version, match[1]),
    };
  }

  /**
   * `launchpad_host_address`, optional: the Launchpad host's own IPv4 address,
   * a second name on the console's certificate. Not the entry's address and
   * not the console's (which the certificate names already).
   */
  private launchpadHostAddressFromContext(
    consoleAddress: string,
  ): string | undefined {
    const address = this.contextText("launchpad_host_address");
    if (!address) return undefined;
    if (!isIpv4Address(address)) {
      throw new Error(
        "launchpad_host_address (SCL_LAUNCHPAD_HOST_ADDRESS) must be an IPv4 address, the Launchpad " +
          `host's own Elastic IP, got "${address}"`,
      );
    }
    if (address === this.entryIpAddress) {
      throw new Error(
        `launchpad_host_address (${address}) is the entry's own address: the console's certificate ` +
          "must not name it.",
      );
    }
    if (address === consoleAddress) {
      throw new Error(
        `launchpad_host_address (${address}) is the console's address, which the certificate names ` +
          "already (launchpad_origin): give the host's own address, or leave this unset.",
      );
    }
    return address;
  }

  /** A context value as trimmed text; undefined when unset or blank. */
  private contextText(key: string): string | undefined {
    const raw: unknown = this.node.tryGetContext(key);
    const text = raw === undefined || raw === null ? "" : String(raw).trim();
    return text === "" ? undefined : text;
  }

  /**
   * The entry's Elastic IP: `entry_eip_allocation_id` + `entry_ip_address`,
   * both required. Their shape is checked by {@link EntryAddress}.
   */
  private entryElasticIpFromContext(): {
    allocationId: string;
    ipAddress: string;
  } {
    const allocationId = this.contextText("entry_eip_allocation_id");
    const ipAddress = this.contextText("entry_ip_address");
    if (!allocationId || !ipAddress) {
      throw new Error(
        "The entry's address is not set: entry_eip_allocation_id (SCL_ENTRY_EIP_ALLOCATION_ID) and " +
          "entry_ip_address (SCL_ENTRY_IP_ADDRESS) are both required. They name the Elastic IP the " +
          "addresses stack (platform/addresses) allocated for the entry; this stack allocates none.",
      );
    }
    return { allocationId, ipAddress };
  }

  /**
   * `launchpad_origin`, required: `https://<IPv4 address>:<port>` of the
   * Launchpad console, on the address the addresses stack allocated for it.
   */
  private launchpadOriginFromContext(): { origin: string; ipAddress: string } {
    const origin = this.contextText("launchpad_origin");
    if (!origin) {
      throw new Error(
        "The Launchpad console's origin is not set: launchpad_origin (SCL_LAUNCHPAD_ORIGIN) is required, " +
          "https://<address>:<port> on the Elastic IP the addresses stack (platform/addresses) allocated " +
          "for the console. The identity provider registers the console's redirect URI under it and the " +
          "entry's authority issues the console's certificate for it.",
      );
    }
    const match = /^https:\/\/([^/:]+):([1-9]\d{3,4})$/.exec(origin);
    const port = match ? Number(match[2]) : 0;
    if (!match || !isIpv4Address(match[1]) || port < 1024 || port > 65535) {
      throw new Error(
        "launchpad_origin must be https://<IPv4 address>:<port> with a port from 1024 to 65535 and " +
          `no path or trailing slash, got "${origin}"`,
      );
    }
    // The address, not the whole origin: another port on the entry's address is
    // still the entry's address. The console's certificate would be issued for
    // it and the console's redirect URI registered on it.
    if (match[1] === this.entryIpAddress) {
      throw new Error(
        `launchpad_origin (${origin}) is on the entry's own address (${this.entryIpAddress}): the ` +
          "Launchpad console has an address of its own, the second one of the addresses stack, " +
          "whatever the port.",
      );
    }
    return { origin, ipAddress: match[1] };
  }
}

/**
 * Auth-stack props for the self-hosted identity provider, taken from
 * `oidcSettings` / `claimsMappings` of the deployment config
 * (docs/cn/interfaces/idp.md §3) and checked against the identity stack.
 *
 * The issuer contains the entry's Elastic IP, so the config can only be
 * written after the identity stack is deployed (phase 1). Until then
 * `placeholder` is true: the auth stack is synthesized with a stand-in issuer
 * so that the whole app synthesizes, and the caller blocks its deployment.
 */
export function selfHostedIdpAuthProps(
  config: SsmConfig,
  identity: IdentityStack,
  configParameterName: string,
): { props: IdpAuthenticationStackProps; placeholder: boolean } {
  const idp = identity.idp;
  const oidc = config.oidcSettings;
  if (!oidc) {
    if (config.idpType !== undefined && config.idpType !== IdpType.OIDC) {
      throw new Error(
        `${configParameterName} must have idpType OIDC, got ${config.idpType}: ` +
          "the identity provider is the one in the identity stack.",
      );
    }
    return {
      placeholder: true,
      props: {
        idpType: IdpType.OIDC,
        oidcSettings: {
          ...idp.oidcSettings,
          // A stand-in, not the identity stack's own issuer: the config is
          // written from the deployed stack's outputs, never assumed from a synth.
          issuerUrl: idpIssuerUrl(
            "https://entry-address-not-configured.invalid:8443",
          ),
        },
        claimsMappings: idp.claimsMappings,
      },
    };
  }
  const problems: string[] = [];
  if (config.idpType !== IdpType.OIDC) {
    problems.push(`idpType must be "OIDC" (got ${config.idpType ?? "none"})`);
  }
  if (!oidc.groupClaim?.trim()) {
    problems.push(
      `oidcSettings.groupClaim is missing (it must be "${idp.oidcSettings.groupClaim}"; without it no group matches)`,
    );
  }
  if (oidc.jwksUri !== idp.internalJwksUri) {
    problems.push(
      `oidcSettings.jwksUri must be the identity provider's JWKS-only listener, ${idp.internalJwksUri} (got ${oidc.jwksUri ?? "none"})`,
    );
  }
  if (oidc.clientId !== idp.oidcSettings.clientId) {
    problems.push(
      `oidcSettings.clientId must be "${idp.oidcSettings.clientId}", the audience of the token the Launchpad ` +
        `console's back end forwards (got ${oidc.clientId})`,
    );
  }
  if (oidc.mcpClientId !== idp.oidcSettings.mcpClientId) {
    problems.push(
      `oidcSettings.mcpClientId must be "${idp.oidcSettings.mcpClientId}", the MCP proxy's client ` +
        `(got ${oidc.mcpClientId ?? "none"}; without it the MCP endpoint would accept the console's audience)`,
    );
  }
  // The entry's address is handed in, so the issuer is always known at synth.
  if (oidc.issuerUrl !== idp.issuerUrl) {
    problems.push(
      `oidcSettings.issuerUrl must be ${idp.issuerUrl} (got ${oidc.issuerUrl})`,
    );
  }
  if (!config.claimsMappings?.length) {
    problems.push(
      "claimsMappings is missing (nothing would map the Admin group to platform-admin)",
    );
  }
  if (problems.length > 0) {
    throw new Error(
      `${configParameterName} does not match the identity stack: ` +
        `${problems.join("; ")}. Write it from the identity stack's outputs ` +
        "(scripts/cn_deploy_config.py).",
    );
  }
  return {
    placeholder: false,
    props: IdpAuthenticationStack.fromSsmConfig(config),
  };
}

/** Which identity provider a deployment signs its users in at (`identity_provider`, `SCL_IDENTITY_PROVIDER`). */
export type IdentityProviderKind = "bundled" | "external";

/**
 * `identity_provider`: `bundled` (the default: the identity provider deployed
 * with the product) or `external` (an OpenID Connect provider somebody else
 * runs). Nothing else: a misspelt value must not silently deploy the default.
 */
export function resolveIdentityProviderKind(
  node: Construct["node"],
): IdentityProviderKind {
  const raw: unknown = node.tryGetContext("identity_provider");
  const text = raw === undefined || raw === null ? "" : String(raw).trim();
  if (text === "" || text === "bundled") return "bundled";
  if (text === "external") return "external";
  throw new Error(
    `identity_provider (SCL_IDENTITY_PROVIDER) must be "bundled" or "external", got "${text}"`,
  );
}

/**
 * Authentication props and the entry's settings for a deployment that signs in
 * at an external OpenID Connect provider, from `/{prefix}/config`.
 *
 * Unlike the bundled provider's, these values exist before anything is
 * deployed (the provider's administrator gives them), so the configuration is
 * written first (`scripts/cn_deploy_config.py --external-provider`) and a synth
 * without it stops here. Nothing is defaulted to the bundled provider's names.
 *
 * Addresses are `https` on port 443: that is the one way out the entry and the
 * token verifiers have besides the VPC's own services.
 */
export function externalIdpAuthProps(
  config: SsmConfig,
  configParameterName: string,
): { props: IdpAuthenticationStackProps; provider: ExternalIdentityProvider } {
  const oidc = config.oidcSettings;
  if (!oidc) {
    throw new Error(
      `${configParameterName} has no oidcSettings, and identity_provider is "external": the provider's ` +
        "issuer, key address and client names are not this deployment's to derive. Write them first " +
        "(scripts/cn_deploy_config.py --external-provider <file>; docs/cn/interfaces/external-idp.md).",
    );
  }
  const problems: string[] = [];
  const text = (value: unknown) =>
    typeof value === "string" ? value.trim() : "";
  const word = (value: string) => /^[^\s,]+$/.test(value);
  const publicHttps = (value: string) => {
    try {
      const url = new URL(value);
      return (
        url.protocol === "https:" &&
        url.port === "" &&
        url.username === "" &&
        url.hash === ""
      );
    } catch {
      return false;
    }
  };
  if (config.idpType !== IdpType.OIDC) {
    problems.push(`idpType must be "OIDC" (got ${config.idpType ?? "none"})`);
  }
  const issuerUrl = text(oidc.issuerUrl);
  if (!publicHttps(issuerUrl) || issuerUrl.endsWith("/")) {
    problems.push(
      `oidcSettings.issuerUrl must be the provider's issuer, https on port 443 and without a trailing "/" ` +
        `(got ${issuerUrl || "none"})`,
    );
  }
  const jwksUri = text(oidc.jwksUri);
  if (!publicHttps(jwksUri)) {
    problems.push(
      `oidcSettings.jwksUri must be the provider's key address (jwks_uri of its discovery document), ` +
        `https on port 443 (got ${jwksUri || "none"})`,
    );
  }
  const clientId = text(oidc.clientId);
  const mcpClientId = text(oidc.mcpClientId);
  if (!word(clientId)) {
    problems.push(
      "oidcSettings.clientId must be the audience of the token the console's back end forwards",
    );
  }
  if (!word(mcpClientId) || mcpClientId === clientId) {
    problems.push(
      "oidcSettings.mcpClientId must be the MCP proxy's own client at the provider, and not clientId " +
        "(the MCP endpoint would accept the console's audience)",
    );
  }
  if (!text(oidc.groupClaim)) {
    problems.push(
      "oidcSettings.groupClaim is missing (the name of the claim that carries the provider's groups; without it no group matches)",
    );
  }
  const consoleAuthorizedParty = text(oidc.consoleAuthorizedParty);
  if (consoleAuthorizedParty && !word(consoleAuthorizedParty)) {
    problems.push("oidcSettings.consoleAuthorizedParty must be one client id");
  }
  const userinfoUrl = text(oidc.userinfoUrl);
  if (userinfoUrl && !publicHttps(userinfoUrl)) {
    problems.push(
      `oidcSettings.userinfoUrl must be https on port 443 (got ${userinfoUrl})`,
    );
  }
  if (!config.claimsMappings?.length) {
    problems.push(
      "claimsMappings is missing (nothing would map a group of the provider's to platform-admin)",
    );
  }
  if (problems.length > 0) {
    throw new Error(
      `${configParameterName} does not describe an external identity provider: ${problems.join("; ")}. ` +
        "Write it with scripts/cn_deploy_config.py --external-provider <file>.",
    );
  }
  return {
    props: IdpAuthenticationStack.fromSsmConfig(config),
    provider: {
      issuerUrl,
      jwksUri,
      mcpClientId,
      consoleAudience: clientId,
      ...(consoleAuthorizedParty && { consoleAuthorizedParty }),
      ...(userinfoUrl && { userinfoUrl }),
    },
  };
}
