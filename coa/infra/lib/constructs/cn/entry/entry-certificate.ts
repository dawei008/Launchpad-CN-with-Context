// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as lambdaNodejs from "aws-cdk-lib/aws-lambda-nodejs";
import * as logs from "aws-cdk-lib/aws-logs";
import * as secretsmanager from "aws-cdk-lib/aws-secretsmanager";
import * as ssm from "aws-cdk-lib/aws-ssm";
import * as cr from "aws-cdk-lib/custom-resources";
import * as path from "path";
import { Construct } from "constructs";
import { resolveDataRetention } from "../../../utils/environment-policy";
import { SCLConstruct } from "../../scl-construct";
import { entryParameterNames } from "./entry-contract";

/**
 * A server certificate for another endpoint, issued by the entry's authority, so
 * that a client that imported the CA certificate once trusts both endpoints.
 */
export interface AdditionalServerCertificate {
  /**
   * Capitalized alphanumeric word, e.g. `Launchpad`: the construct id of the
   * certificate's secret and the prefix of its attributes.
   */
  readonly name: string;
  /** Name of the secret that holds `{ "certificate": <PEM>, "privateKey": <PEM> }`. */
  readonly secretName: string;
  /** Description of that secret. */
  readonly secretDescription: string;
  /** Addresses the certificate is valid for. */
  readonly ipAddresses: string[];
  /** DNS names the certificate is also valid for. Default: none. */
  readonly dnsNames?: string[];
}

/** A generation label: 1 to 32 characters, a letter or digit, then letters, digits, `.`, `_` or `-`. */
export const CERTIFICATE_GENERATION_PATTERN =
  /^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$/;
/** The generation of a deployment that never named one. */
export const DEFAULT_CERTIFICATE_GENERATION = "1";

function generation(value: string | undefined, name: string): string {
  const label = value ?? DEFAULT_CERTIFICATE_GENERATION;
  if (!CERTIFICATE_GENERATION_PATTERN.test(label)) {
    throw new Error(
      `${name} must be a short label (1 to 32 characters: a letter or digit, then letters, digits, ` +
        `".", "_" or "-"), e.g. "2" or "2027-11"; got "${label}"`,
    );
  }
  return label;
}

/** An {@link AdditionalServerCertificate} as issued. */
export interface IssuedServerCertificate {
  /** `{ "certificate": <PEM>, "privateKey": <PEM> }`. Read by the endpoint that serves it. */
  readonly tlsSecret: secretsmanager.Secret;
  /** SHA-256 fingerprint of the current certificate; changes whenever one is issued. */
  readonly fingerprintSha256: string;
  /** Expiry of the current certificate (ISO 8601). */
  readonly notAfter: string;
}

/** Properties for {@link EntryCertificate}. */
export interface EntryCertificateProps {
  /** Addresses the server certificate is valid for (the Elastic IP). May be deploy-time values. */
  readonly ipAddresses: string[];
  /** DNS names the server certificate is also valid for. Default: none. */
  readonly dnsNames?: string[];
  /**
   * Further server certificates from the same authority, each in a secret of its
   * own. They are issued together with the entry's: every time this resource is
   * created or updated. Default: none.
   */
  readonly additionalCertificates?: AdditionalServerCertificate[];
  /** Validity of the certificate authority. Default: 3650 days. */
  readonly caValidityDays?: number;
  /**
   * Validity of the server certificate. Default: 397 days, the longest every
   * current TLS client accepts for a server certificate.
   */
  readonly serverValidityDays?: number;
  /**
   * Change this value to issue new server certificates (the entry's and every
   * additional one) from the same authority: renewal before expiry. Users keep
   * the CA certificate they imported. A label of the operator's choosing
   * ({@link CERTIFICATE_GENERATION_PATTERN}), e.g. `2` or `2027-11`. Default: `1`.
   */
  readonly certificateGeneration?: string;
  /**
   * Change this value to replace the authority as well. Every client must then
   * import the new CA certificate. Changing it back (or a stack rollback) restores
   * the authority it replaced. Nothing else ever replaces the authority. The
   * construct takes the value as given: asking the operator to confirm a
   * replacement is the deploy script's part (`scripts/cn_deploy_config.py`,
   * which compares it with the deployed stack's). Default: `1`.
   */
  readonly caGeneration?: string;
  /**
   * What happens to the two secrets when the stack is deleted. Default: the
   * deployment's `data_retention` — kept unless the deployment is declared
   * ephemeral. Every client has imported this authority's certificate.
   */
  readonly removalPolicy?: cdk.RemovalPolicy;
}

/**
 * The entry's self-signed certificate authority and server certificate.
 *
 * A custom resource generates both key pairs inside a Lambda function and writes
 * them to two Secrets Manager secrets; CloudFormation only ever sees the CA
 * certificate, which it publishes in the SSM parameter of the entry contract.
 * No private key appears in a template, a parameter, an output or a log.
 */
export class EntryCertificate extends SCLConstruct {
  /** `{ "certificate": <PEM>, "privateKey": <PEM> }` of the server certificate. Read by the entry task only. */
  public readonly tlsSecret: secretsmanager.Secret;
  /** `{ "certificate": <PEM>, "privateKey": <PEM> }` of the authority. Read by the issuing function only. */
  public readonly caSecret: secretsmanager.Secret;
  /** `/{prefix}/{env}/entry/ca-certificate`: the CA certificate (public), PEM. */
  public readonly caCertificateParameter: ssm.StringParameter;
  /** SHA-256 fingerprint of the CA certificate, for users to compare before importing it. */
  public readonly caFingerprintSha256: string;
  /** SHA-256 fingerprint of the current server certificate; changes whenever one is issued. */
  public readonly serverCertificateFingerprintSha256: string;
  /** Expiry of the current server certificate (ISO 8601). */
  public readonly serverCertificateNotAfter: string;
  /** Expiry of the authority (ISO 8601). Past it nothing can be issued; every client then imports a new CA. */
  public readonly caNotAfter: string;
  /** The generation the server certificates were asked for with (`certificateGeneration`, or the default). */
  public readonly certificateGeneration: string;
  /** The generation of the authority that was asked for (`caGeneration`, or the default). */
  public readonly caGeneration: string;
  /** The additional certificates, by their name. */
  public readonly additionalCertificates: Record<
    string,
    IssuedServerCertificate
  >;
  /** The custom resource; make consumers of the secrets depend on it. */
  public readonly resource: cdk.CustomResource;

  constructor(scope: Construct, id: string, props: EntryCertificateProps) {
    super(scope, id);
    if (props.ipAddresses.length + (props.dnsNames?.length ?? 0) === 0) {
      throw new Error(
        "EntryCertificate needs at least one IP address or DNS name",
      );
    }
    this.certificateGeneration = generation(
      props.certificateGeneration,
      "certificateGeneration",
    );
    this.caGeneration = generation(props.caGeneration, "caGeneration");
    const removalPolicy =
      props.removalPolicy ?? resolveDataRetention(this.node).removalPolicy;
    // X.520: a common name holds at most 64 characters. Found here, at synth, not by the Lambda at deploy time.
    const caCommonName = `COA entry CA (${this.prefixed("entry")})`;
    if (!cdk.Token.isUnresolved(caCommonName) && caCommonName.length > 64) {
      throw new Error(
        `The entry CA's common name would be ${caCommonName.length} characters ("${caCommonName}"); ` +
          "the limit is 64. Use a shorter resource prefix or environment name.",
      );
    }

    // Created without a value of ours: CloudFormation stores a generated placeholder, which the
    // custom resource replaces. The real content never passes through the template.
    this.caSecret = new secretsmanager.Secret(this, "CaSecret", {
      secretName: `${this.prefixed("entry")}/ca`,
      description:
        "Certificate authority of the COA entry (certificate and private key). Written by the entry certificate custom resource.",
      removalPolicy,
    });
    this.tlsSecret = new secretsmanager.Secret(this, "TlsSecret", {
      secretName: `${this.prefixed("entry")}/tls`,
      description:
        "Server certificate and private key of the COA entry. Written by the entry certificate custom resource.",
      removalPolicy,
    });

    const logGroup = new logs.LogGroup(this, "IssuerLogs", {
      logGroupName: `/aws/lambda/${this.prefixed("entry-certificates")}`,
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    const issuer = new lambdaNodejs.NodejsFunction(this, "Issuer", {
      functionName: this.prefixed("entry-certificates"),
      entry: path.join(__dirname, "lambda/certificate-handler.ts"),
      handler: "handler",
      runtime: lambda.Runtime.NODEJS_22_X,
      timeout: cdk.Duration.minutes(1),
      memorySize: 256,
      logGroup,
    });
    this.caSecret.grantRead(issuer);
    this.caSecret.grantWrite(issuer);
    this.tlsSecret.grantWrite(issuer);

    const additional = (props.additionalCertificates ?? []).map(
      (certificate) => {
        if (!/^[A-Z][A-Za-z0-9]{0,31}$/.test(certificate.name)) {
          throw new Error(
            `An additional certificate's name must be a capitalized alphanumeric word, got "${certificate.name}"`,
          );
        }
        if (
          certificate.ipAddresses.length +
            (certificate.dnsNames?.length ?? 0) ===
          0
        ) {
          throw new Error(
            `The additional certificate ${certificate.name} needs at least one IP address or DNS name`,
          );
        }
        const secret = new secretsmanager.Secret(
          this,
          `${certificate.name}TlsSecret`,
          {
            secretName: certificate.secretName,
            description: certificate.secretDescription,
            removalPolicy,
          },
        );
        secret.grantWrite(issuer);
        return { certificate, secret };
      },
    );

    const provider = new cr.Provider(this, "Provider", {
      onEventHandler: issuer,
    });
    this.resource = new cdk.CustomResource(this, "Resource", {
      serviceToken: provider.serviceToken,
      resourceType: "Custom::CoaEntryCertificates",
      properties: {
        CaSecretArn: this.caSecret.secretArn,
        TlsSecretArn: this.tlsSecret.secretArn,
        IpAddresses: props.ipAddresses,
        DnsNames: props.dnsNames ?? [],
        // Left out when there is none, so the resource is unchanged without one.
        ...(additional.length > 0 && {
          AdditionalCertificates: additional.map(({ certificate, secret }) => ({
            Name: certificate.name,
            SecretArn: secret.secretArn,
            IpAddresses: certificate.ipAddresses,
            DnsNames: certificate.dnsNames ?? [],
          })),
        }),
        CaCommonName: caCommonName,
        CaValidityDays: props.caValidityDays ?? 3650,
        ServerValidityDays: props.serverValidityDays ?? 397,
        CaGeneration: this.caGeneration,
        CertificateGeneration: this.certificateGeneration,
      },
    });
    // The function must be able to write before it is first invoked.
    this.resource.node.addDependency(issuer);

    this.caFingerprintSha256 = this.resource.getAttString(
      "CaFingerprintSha256",
    );
    this.serverCertificateFingerprintSha256 = this.resource.getAttString(
      "ServerCertificateFingerprintSha256",
    );
    this.serverCertificateNotAfter = this.resource.getAttString(
      "ServerCertificateNotAfter",
    );
    this.caNotAfter = this.resource.getAttString("CaNotAfter");
    this.additionalCertificates = Object.fromEntries(
      additional.map(({ certificate, secret }) => [
        certificate.name,
        {
          tlsSecret: secret,
          fingerprintSha256: this.resource.getAttString(
            `${certificate.name}CertificateFingerprintSha256`,
          ),
          notAfter: this.resource.getAttString(
            `${certificate.name}CertificateNotAfter`,
          ),
        },
      ]),
    );

    this.caCertificateParameter = new ssm.StringParameter(
      this,
      "CaCertificate",
      {
        parameterName: entryParameterNames(this).caCertificate,
        description:
          "CA certificate (public) of the COA entry. Import it into clients that connect to the entry.",
        stringValue: this.resource.getAttString("CaCertificatePem"),
      },
    );
  }
}
