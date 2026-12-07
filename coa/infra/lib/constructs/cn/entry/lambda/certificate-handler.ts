// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Custom-resource handler that creates the entry's certificate authority and
 * server certificate.
 *
 * Private keys are generated here and written straight to two Secrets Manager
 * secrets. The only thing returned to CloudFormation is the CA certificate, which
 * is public. Nothing secret is logged: this file never logs a secret value, an
 * event's properties contain none, and errors are reported by name and message of
 * the AWS error only.
 */

import type {
  CloudFormationCustomResourceEvent,
  CloudFormationCustomResourceResponse,
} from "aws-lambda";
import {
  GetSecretValueCommand,
  PutSecretValueCommand,
  SecretsManagerClient,
} from "@aws-sdk/client-secrets-manager";
import { createPrivateKey, X509Certificate } from "node:crypto";
import {
  createCertificateAuthority,
  fingerprintSha256,
  issueServerCertificate,
  IssuedCertificate,
} from "./x509";

/** The part of the Secrets Manager client this handler uses (replaced by a fake in tests). */
export interface SecretStore {
  send(
    command: GetSecretValueCommand | PutSecretValueCommand,
  ): Promise<{ SecretString?: string }>;
}

let defaultStore: SecretStore | undefined;
function secretStore(): SecretStore {
  defaultStore ??= new SecretsManagerClient({}) as unknown as SecretStore;
  return defaultStore;
}

/**
 * A further server certificate from the same authority, for another endpoint
 * (the Launchpad console): clients that imported the CA trust both.
 */
export interface AdditionalCertificateProperties {
  /** Prefix of the attributes returned for it, e.g. `Launchpad`. */
  readonly name: string;
  /** Secret the certificate and its private key are written to. */
  readonly secretArn: string;
  readonly ipAddresses: string[];
  readonly dnsNames: string[];
}

/** Resource properties, as the construct passes them. */
export interface CertificateProperties {
  readonly caSecretArn: string;
  readonly tlsSecretArn: string;
  readonly ipAddresses: string[];
  readonly dnsNames: string[];
  readonly additionalCertificates: AdditionalCertificateProperties[];
  readonly caCommonName: string;
  readonly caValidityDays: number;
  readonly serverValidityDays: number;
  readonly caGeneration: string;
}

type CustomResourceData = Omit<
  CloudFormationCustomResourceResponse,
  "Status" | "StackId" | "RequestId" | "LogicalResourceId"
>;

function stringList(value: unknown, name: string): string[] {
  if (value === undefined || value === "") return [];
  if (
    !Array.isArray(value) ||
    value.some((item) => typeof item !== "string" || !item)
  ) {
    throw new Error(`${name} must be a list of non-empty strings`);
  }
  return value as string[];
}

function days(value: unknown, name: string): number {
  // CloudFormation delivers numbers as strings.
  const parsed = typeof value === "string" ? Number(value) : value;
  if (typeof parsed !== "number" || !Number.isInteger(parsed) || parsed < 1) {
    throw new Error(`${name} must be a positive whole number of days`);
  }
  return parsed;
}

function text(value: unknown, name: string): string {
  if (typeof value !== "string" || !value)
    throw new Error(`Missing or invalid ${name} in ResourceProperties`);
  return value;
}

function additionalCertificates(
  value: unknown,
  tlsSecretArn: string,
  caSecretArn: string,
): AdditionalCertificateProperties[] {
  if (value === undefined || value === "") return [];
  if (!Array.isArray(value)) {
    throw new Error("AdditionalCertificates must be a list");
  }
  const names = new Set<string>();
  const secrets = new Set<string>([tlsSecretArn, caSecretArn]);
  return value.map((item: unknown, index) => {
    const where = `AdditionalCertificates[${index}]`;
    if (typeof item !== "object" || item === null) {
      throw new Error(`${where} must be an object`);
    }
    const entry = item as Record<string, unknown>;
    const name = text(entry.Name, `${where}.Name`);
    // The name becomes part of attribute names CloudFormation reads back.
    if (!/^[A-Z][A-Za-z0-9]{0,31}$/.test(name) || name === "Server") {
      throw new Error(
        `${where}.Name must be a capitalized alphanumeric word other than "Server"`,
      );
    }
    if (names.has(name)) throw new Error(`${where}.Name is used twice`);
    names.add(name);
    const secretArn = text(entry.SecretArn, `${where}.SecretArn`);
    // One secret per certificate: a second write would replace another endpoint's key.
    if (secrets.has(secretArn)) {
      throw new Error(
        `${where}.SecretArn is already used by another certificate`,
      );
    }
    secrets.add(secretArn);
    const ipAddresses = stringList(entry.IpAddresses, `${where}.IpAddresses`);
    const dnsNames = stringList(entry.DnsNames, `${where}.DnsNames`);
    if (ipAddresses.length + dnsNames.length === 0) {
      throw new Error(`${where} must name at least one address`);
    }
    return { name, secretArn, ipAddresses, dnsNames };
  });
}

/** Validate the resource properties. */
export function parseProperties(
  props: Record<string, unknown>,
): CertificateProperties {
  const ipAddresses = stringList(props.IpAddresses, "IpAddresses");
  const dnsNames = stringList(props.DnsNames, "DnsNames");
  if (ipAddresses.length + dnsNames.length === 0) {
    throw new Error("IpAddresses or DnsNames must name at least one address");
  }
  const caSecretArn = text(props.CaSecretArn, "CaSecretArn");
  const tlsSecretArn = text(props.TlsSecretArn, "TlsSecretArn");
  return {
    caSecretArn,
    tlsSecretArn,
    ipAddresses,
    dnsNames,
    additionalCertificates: additionalCertificates(
      props.AdditionalCertificates,
      tlsSecretArn,
      caSecretArn,
    ),
    caCommonName: text(props.CaCommonName, "CaCommonName"),
    caValidityDays: days(props.CaValidityDays, "CaValidityDays"),
    serverValidityDays: days(props.ServerValidityDays, "ServerValidityDays"),
    caGeneration:
      typeof props.CaGeneration === "string" ? props.CaGeneration : "1",
  };
}

/** An authority as it is kept in the CA secret: with the generation it was created for. */
interface StoredAuthority extends IssuedCertificate {
  readonly generation: string;
}

/** What the CA secret currently holds. */
type CaSecretState =
  /** No value, or the non-JSON placeholder CloudFormation generates for a secret created without one. */
  | { kind: "empty" }
  /** An authority, and the one it replaced (kept so that a rollback can return to it). */
  | { kind: "authority"; current: StoredAuthority; previous?: StoredAuthority }
  /** JSON that is not a usable authority: damaged, or not ours. Never a reason to mint a new one. */
  | { kind: "unreadable"; reason: string };

function asAuthority(value: unknown): StoredAuthority | string {
  if (typeof value !== "object" || value === null) return "not an object";
  const { certificate, privateKey, generation } = value as Record<
    string,
    unknown
  >;
  if (typeof certificate !== "string" || typeof privateKey !== "string") {
    return "certificate or privateKey missing";
  }
  try {
    const parsed = new X509Certificate(certificate);
    if (!parsed.ca) return "the certificate is not a CA certificate";
    if (!parsed.checkPrivateKey(createPrivateKey(privateKey))) {
      return "the private key does not belong to the certificate";
    }
  } catch {
    return "certificate or private key cannot be parsed";
  }
  return {
    certificatePem: certificate,
    privateKeyPem: privateKey,
    generation: typeof generation === "string" ? generation : "1",
  };
}

async function readCaSecret(
  store: SecretStore,
  secretArn: string,
): Promise<CaSecretState> {
  let raw: string | undefined;
  try {
    raw = (await store.send(new GetSecretValueCommand({ SecretId: secretArn })))
      .SecretString;
  } catch (error) {
    // A secret created by CloudFormation without a value has no current version.
    if ((error as { name?: string }).name === "ResourceNotFoundException")
      return { kind: "empty" };
    throw error;
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw ?? "");
  } catch {
    return { kind: "empty" }; // the generated placeholder is a random string, not JSON
  }
  if (typeof parsed !== "object" || parsed === null) return { kind: "empty" };
  const current = asAuthority(parsed);
  if (typeof current === "string")
    return { kind: "unreadable", reason: current };
  const previousRaw = (parsed as Record<string, unknown>).previous;
  const previous =
    previousRaw === undefined ? undefined : asAuthority(previousRaw);
  return {
    kind: "authority",
    current,
    previous: typeof previous === "string" ? undefined : previous,
  };
}

async function putAuthority(
  store: SecretStore,
  secretArn: string,
  current: StoredAuthority,
  previous?: StoredAuthority,
): Promise<void> {
  const body = (authority: StoredAuthority) => ({
    certificate: authority.certificatePem,
    privateKey: authority.privateKeyPem,
    generation: authority.generation,
  });
  await store.send(
    new PutSecretValueCommand({
      SecretId: secretArn,
      SecretString: JSON.stringify({
        ...body(current),
        ...(previous ? { previous: body(previous) } : {}),
      }),
    }),
  );
}

async function putServerCertificate(
  store: SecretStore,
  secretArn: string,
  value: IssuedCertificate,
): Promise<void> {
  await store.send(
    new PutSecretValueCommand({
      SecretId: secretArn,
      SecretString: JSON.stringify({
        certificate: value.certificatePem,
        privateKey: value.privateKeyPem,
      }),
    }),
  );
}

/**
 * The authority to use for `props.caGeneration`, creating or restoring one only
 * in the cases an operator asked for. A new authority invalidates the CA
 * certificate every client has imported, so nothing here happens "just in case":
 *
 * - the secret holds the authority of this generation → keep it;
 * - it holds another generation and the *previous* one is this generation → the
 *   stack is rolling back (or the operator returned to the old value): restore it;
 * - it holds another generation otherwise → the operator changed `caGeneration`:
 *   create a new authority and keep the replaced one as `previous`;
 * - it holds no value: create one on stack creation; on an update only when
 *   `caGeneration` changed in that update, otherwise fail (the authority was lost);
 * - it holds JSON that is not a usable authority → fail. Damage is repaired by an
 *   operator (restore the value, or empty the secret and change `caGeneration`),
 *   never by silently issuing a new CA.
 *
 * The common name is used only when an authority is created; changing it alone
 * changes nothing.
 */
async function authorityFor(
  props: CertificateProperties,
  options: { store: SecretStore; mayCreateFromEmpty: boolean; now?: Date },
): Promise<StoredAuthority> {
  const state = await readCaSecret(options.store, props.caSecretArn);
  const create = (): StoredAuthority => ({
    ...createCertificateAuthority({
      commonName: props.caCommonName,
      validityDays: props.caValidityDays,
      now: options.now,
    }),
    generation: props.caGeneration,
  });

  if (state.kind === "unreadable") {
    throw new Error(
      `the CA secret holds a value that is not a usable authority (${state.reason}); ` +
        "restore it, or empty the secret and change caGeneration to issue a new CA deliberately",
    );
  }
  if (state.kind === "empty") {
    if (!options.mayCreateFromEmpty) {
      throw new Error(
        "the CA secret is empty although the authority should exist; " +
          "restore it, or change caGeneration to issue a new CA deliberately",
      );
    }
    const created = create();
    await putAuthority(options.store, props.caSecretArn, created);
    return created;
  }
  if (state.current.generation === props.caGeneration) return state.current;
  if (state.previous?.generation === props.caGeneration) {
    await putAuthority(
      options.store,
      props.caSecretArn,
      state.previous,
      state.current,
    );
    return state.previous;
  }
  const created = create();
  await putAuthority(options.store, props.caSecretArn, created, state.current);
  return created;
}

const DAY_MS = 24 * 60 * 60 * 1000;

/**
 * Make sure the secrets hold what the properties ask for and describe the result.
 *
 * The authority is decided by {@link authorityFor}. New server certificates (the
 * entry's, and every additional one) are issued on every create and update (an
 * update means an address, a validity or a generation changed); none outlives the
 * authority that signs it. Every certificate is issued before the first one is
 * stored, so a refused address leaves all secrets as they were.
 */
export async function ensureCertificates(
  props: CertificateProperties,
  options: { mayCreateFromEmpty: boolean; store?: SecretStore; now?: Date },
): Promise<Record<string, string>> {
  const store = options.store ?? secretStore();
  const now = options.now ?? new Date();
  const authority = await authorityFor(props, {
    store,
    mayCreateFromEmpty: options.mayCreateFromEmpty,
    now: options.now,
  });

  const caNotAfter = new Date(
    new X509Certificate(authority.certificatePem).validTo,
  );
  const caDaysLeft = Math.floor(
    (caNotAfter.getTime() - now.getTime()) / DAY_MS,
  );
  if (caDaysLeft < 1) {
    throw new Error(
      `the CA certificate expired or expires within a day (${caNotAfter.toISOString()}); ` +
        "change caGeneration to issue a new CA (every client must then import it)",
    );
  }
  const issue = (subject: { ipAddresses: string[]; dnsNames: string[] }) =>
    issueServerCertificate({
      caCertificatePem: authority.certificatePem,
      caPrivateKeyPem: authority.privateKeyPem,
      ipAddresses: subject.ipAddresses,
      dnsNames: subject.dnsNames,
      validityDays: Math.min(props.serverValidityDays, caDaysLeft),
      now: options.now,
    });
  const issued = [
    {
      name: "Server",
      secretArn: props.tlsSecretArn,
      certificate: issue(props),
    },
    ...props.additionalCertificates.map((additional) => ({
      name: additional.name,
      secretArn: additional.secretArn,
      certificate: issue(additional),
    })),
  ];

  const data: Record<string, string> = {
    CaCertificatePem: authority.certificatePem,
    CaFingerprintSha256: fingerprintSha256(authority.certificatePem),
    CaNotAfter: caNotAfter.toISOString(),
  };
  for (const { name, secretArn, certificate } of issued) {
    await putServerCertificate(store, secretArn, certificate);
    const parsed = new X509Certificate(certificate.certificatePem);
    data[`${name}CertificateFingerprintSha256`] = parsed.fingerprint256;
    data[`${name}CertificateNotAfter`] = new Date(parsed.validTo).toISOString();
  }
  return data;
}

/** CloudFormation custom-resource entry point (behind the CDK provider framework). */
export async function handler(
  event: CloudFormationCustomResourceEvent,
): Promise<CustomResourceData> {
  return handleEvent(event);
}

/** {@link handler} with the secret store as a parameter. */
export async function handleEvent(
  event: CloudFormationCustomResourceEvent,
  store?: SecretStore,
): Promise<CustomResourceData> {
  // The physical id is the CA secret: replacing the secret replaces the certificates, nothing else does.
  if (event.RequestType === "Delete") {
    // The secrets are CloudFormation resources of the same stack and are deleted by it.
    return { PhysicalResourceId: event.PhysicalResourceId };
  }
  const props = parseProperties(event.ResourceProperties);
  // An empty CA secret is expected on stack creation only. On an update it is accepted only when the operator
  // changed caGeneration in that same update (the documented way to issue a new CA after emptying the secret).
  let mayCreateFromEmpty = event.RequestType === "Create";
  if (event.RequestType === "Update") {
    const previous = event.OldResourceProperties as Record<string, unknown>;
    const previousGeneration =
      typeof previous.CaGeneration === "string" ? previous.CaGeneration : "1";
    mayCreateFromEmpty = previousGeneration !== props.caGeneration;
  }
  try {
    const data = await ensureCertificates(props, { mayCreateFromEmpty, store });
    return {
      PhysicalResourceId: `entry-certificates:${props.caSecretArn}`,
      Data: data,
    };
  } catch (error) {
    // Report the kind of failure without echoing anything that could hold key material.
    const name = (error as { name?: string }).name ?? "Error";
    const message = error instanceof Error ? error.message : "unknown error";
    throw new Error(
      `entry certificate provisioning failed: ${name}: ${message.slice(0, 300)}`,
    );
  }
}
