// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * A minimal X.509 issuer on `node:crypto`: one self-signed EC P-256 certificate
 * authority and server certificates signed by it.
 *
 * Node can generate keys and sign, but has no certificate builder, and the entry's
 * certificate must be created inside a custom-resource Lambda without bundling a
 * third-party library. The DER written
 * here is the small fixed subset those two certificate shapes need; the unit tests
 * parse the result with `crypto.X509Certificate` and complete a TLS handshake with
 * it, so OpenSSL is the judge of its correctness.
 */

import {
  createHash,
  createPrivateKey,
  createPublicKey,
  generateKeyPairSync,
  KeyObject,
  randomBytes,
  sign,
  X509Certificate,
} from "node:crypto";
import { isIPv4 } from "node:net";

const OID = {
  ecdsaWithSha256: "1.2.840.10045.4.3.2",
  commonName: "2.5.4.3",
  subjectKeyIdentifier: "2.5.29.14",
  keyUsage: "2.5.29.15",
  subjectAltName: "2.5.29.17",
  basicConstraints: "2.5.29.19",
  authorityKeyIdentifier: "2.5.29.35",
  extKeyUsage: "2.5.29.37",
  serverAuth: "1.3.6.1.5.5.7.3.1",
} as const;

const DAY_MS = 24 * 60 * 60 * 1000;
/** Certificates are valid from five minutes before issue, for hosts whose clock runs slightly behind. */
const BACKDATE_MS = 5 * 60 * 1000;

/** A certificate and the private key that belongs to it, both PEM. */
export interface IssuedCertificate {
  readonly certificatePem: string;
  readonly privateKeyPem: string;
}

// ── DER primitives ──────────────────────────────────────────────────────────

function tlv(tag: number, content: Buffer): Buffer {
  const length = content.length;
  let header: Buffer;
  if (length < 0x80) {
    header = Buffer.from([tag, length]);
  } else if (length <= 0xff) {
    header = Buffer.from([tag, 0x81, length]);
  } else if (length <= 0xffff) {
    header = Buffer.from([tag, 0x82, length >> 8, length & 0xff]);
  } else {
    throw new Error("DER value too long");
  }
  return Buffer.concat([header, content]);
}

const sequence = (...items: Buffer[]): Buffer =>
  tlv(0x30, Buffer.concat(items));
const set = (...items: Buffer[]): Buffer => tlv(0x31, Buffer.concat(items));
const octetString = (content: Buffer): Buffer => tlv(0x04, content);
const utf8String = (text: string): Buffer =>
  tlv(0x0c, Buffer.from(text, "utf8"));
const boolean = (value: boolean): Buffer =>
  tlv(0x01, Buffer.from([value ? 0xff : 0x00]));
/** Context-specific constructed tag `[n] EXPLICIT`. */
const explicit = (n: number, content: Buffer): Buffer => tlv(0xa0 | n, content);
/** Context-specific primitive tag `[n] IMPLICIT`. */
const implicit = (n: number, content: Buffer): Buffer => tlv(0x80 | n, content);

/** Non-negative INTEGER from big-endian bytes. */
function integer(bytes: Buffer): Buffer {
  let start = 0;
  while (start < bytes.length - 1 && bytes[start] === 0) start += 1;
  let content = bytes.subarray(start);
  if (content[0] & 0x80) content = Buffer.concat([Buffer.from([0]), content]);
  return tlv(0x02, content);
}

function bitString(content: Buffer, unusedBits = 0): Buffer {
  return tlv(0x03, Buffer.concat([Buffer.from([unusedBits]), content]));
}

function objectIdentifier(dotted: string): Buffer {
  const arcs = dotted.split(".").map(Number);
  const bytes: number[] = [arcs[0] * 40 + arcs[1]];
  for (const arc of arcs.slice(2)) {
    const groups = [arc & 0x7f];
    let rest = arc >>> 7;
    while (rest > 0) {
      groups.unshift((rest & 0x7f) | 0x80);
      rest >>>= 7;
    }
    bytes.push(...groups);
  }
  return tlv(0x06, Buffer.from(bytes));
}

/** UTCTime up to 2049, GeneralizedTime from 2050 (RFC 5280 §4.1.2.5). */
function time(date: Date): Buffer {
  const pad = (n: number) => n.toString().padStart(2, "0");
  const rest =
    pad(date.getUTCMonth() + 1) +
    pad(date.getUTCDate()) +
    pad(date.getUTCHours()) +
    pad(date.getUTCMinutes()) +
    pad(date.getUTCSeconds()) +
    "Z";
  const year = date.getUTCFullYear();
  return year < 2050
    ? tlv(0x17, Buffer.from(pad(year % 100) + rest, "ascii"))
    : tlv(0x18, Buffer.from(year.toString() + rest, "ascii"));
}

function name(commonName: string): Buffer {
  if (!commonName || commonName.length > 64) {
    throw new Error("common name must be 1 to 64 characters");
  }
  return sequence(
    set(sequence(objectIdentifier(OID.commonName), utf8String(commonName))),
  );
}

function extension(oid: string, critical: boolean, value: Buffer): Buffer {
  return critical
    ? sequence(objectIdentifier(oid), boolean(true), octetString(value))
    : sequence(objectIdentifier(oid), octetString(value));
}

/** Children (complete TLVs) of the constructed DER value at the start of `der`. */
function children(der: Buffer): Buffer[] {
  const outer = readTlv(der, 0);
  const result: Buffer[] = [];
  let offset = outer.contentStart;
  while (offset < outer.end) {
    const item = readTlv(der, offset);
    result.push(der.subarray(offset, item.end));
    offset = item.end;
  }
  return result;
}

function readTlv(
  der: Buffer,
  offset: number,
): { contentStart: number; end: number } {
  let length = der[offset + 1];
  let contentStart = offset + 2;
  if (length & 0x80) {
    const count = length & 0x7f;
    if (count === 0 || count > 2) throw new Error("unsupported DER length");
    length = 0;
    for (let i = 0; i < count; i += 1)
      length = (length << 8) | der[contentStart + i];
    contentStart += count;
  }
  const end = contentStart + length;
  if (end > der.length) throw new Error("truncated DER value");
  return { contentStart, end };
}

// ── PEM ─────────────────────────────────────────────────────────────────────

function toPem(label: string, der: Buffer): string {
  const body = der
    .toString("base64")
    .replace(/(.{64})/g, "$1\n")
    .trimEnd();
  return `-----BEGIN ${label}-----\n${body}\n-----END ${label}-----\n`;
}

function pemToDer(pem: string): Buffer {
  const match =
    /-----BEGIN CERTIFICATE-----([\s\S]+?)-----END CERTIFICATE-----/.exec(pem);
  if (!match) throw new Error("not a PEM certificate");
  return Buffer.from(match[1].replace(/\s+/g, ""), "base64");
}

// ── Certificates ────────────────────────────────────────────────────────────

function keyIdentifier(publicKey: KeyObject): Buffer {
  const spki = publicKey.export({ type: "spki", format: "der" });
  return createHash("sha256").update(spki).digest().subarray(0, 20);
}

function serialNumber(): Buffer {
  const bytes = randomBytes(16);
  bytes[0] = (bytes[0] & 0x7f) | 0x40; // positive, and always 16 significant bytes
  return bytes;
}

function validity(
  now: Date,
  days: number,
): { notBefore: Date; notAfter: Date } {
  if (!Number.isInteger(days) || days < 1 || days > 36500) {
    throw new Error(
      "validity must be a whole number of days between 1 and 36500",
    );
  }
  // Certificate times have one-second resolution.
  const start = Math.floor((now.getTime() - BACKDATE_MS) / 1000) * 1000;
  return {
    notBefore: new Date(start),
    notAfter: new Date(start + BACKDATE_MS + days * DAY_MS),
  };
}

function assemble(options: {
  issuer: Buffer;
  subject: Buffer;
  subjectPublicKey: KeyObject;
  signingKey: KeyObject;
  notBefore: Date;
  notAfter: Date;
  extensions: Buffer[];
}): string {
  const algorithm = sequence(objectIdentifier(OID.ecdsaWithSha256));
  const tbs = sequence(
    explicit(0, integer(Buffer.from([2]))), // v3
    integer(serialNumber()),
    algorithm,
    options.issuer,
    sequence(time(options.notBefore), time(options.notAfter)),
    options.subject,
    options.subjectPublicKey.export({ type: "spki", format: "der" }),
    explicit(3, sequence(...options.extensions)),
  );
  // For an EC key, sign() returns the DER-encoded ECDSA-Sig-Value X.509 expects.
  const signature = sign("sha256", tbs, options.signingKey);
  return toPem("CERTIFICATE", sequence(tbs, algorithm, bitString(signature)));
}

function newKeyPair(): { publicKey: KeyObject; privateKey: KeyObject } {
  return generateKeyPairSync("ec", { namedCurve: "prime256v1" });
}

function privateKeyPem(key: KeyObject): string {
  return key.export({ type: "pkcs8", format: "pem" }).toString();
}

/**
 * Create a self-signed certificate authority (EC P-256, `CA:TRUE`, path length 0,
 * key usage certificate and CRL signing only).
 */
export function createCertificateAuthority(options: {
  commonName: string;
  validityDays: number;
  now?: Date;
}): IssuedCertificate {
  const { publicKey, privateKey } = newKeyPair();
  const subject = name(options.commonName);
  const { notBefore, notAfter } = validity(
    options.now ?? new Date(),
    options.validityDays,
  );
  const certificatePem = assemble({
    issuer: subject,
    subject,
    subjectPublicKey: publicKey,
    signingKey: privateKey,
    notBefore,
    notAfter,
    extensions: [
      extension(
        OID.basicConstraints,
        true,
        sequence(boolean(true), integer(Buffer.from([0]))),
      ),
      // keyCertSign (bit 5) and cRLSign (bit 6): 0000 0110, one unused bit.
      extension(OID.keyUsage, true, bitString(Buffer.from([0x06]), 1)),
      extension(
        OID.subjectKeyIdentifier,
        false,
        octetString(keyIdentifier(publicKey)),
      ),
    ],
  });
  return { certificatePem, privateKeyPem: privateKeyPem(privateKey) };
}

/**
 * Issue a TLS server certificate signed by the given authority. The subject
 * alternative names are the given IPv4 addresses and DNS names; at least one is
 * required, because clients match the address they connect to against them.
 */
export function issueServerCertificate(options: {
  caCertificatePem: string;
  caPrivateKeyPem: string;
  ipAddresses: string[];
  dnsNames?: string[];
  validityDays: number;
  now?: Date;
}): IssuedCertificate {
  const ipAddresses = options.ipAddresses;
  const dnsNames = options.dnsNames ?? [];
  if (ipAddresses.length + dnsNames.length === 0) {
    throw new Error(
      "a server certificate needs at least one IP address or DNS name",
    );
  }
  for (const ip of ipAddresses) {
    if (!isIPv4(ip)) throw new Error(`not an IPv4 address: ${ip}`);
  }
  for (const dns of dnsNames) {
    if (
      !/^(?=.{1,253}$)([A-Za-z0-9*]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$/.test(
        dns,
      )
    ) {
      throw new Error(`not a DNS name: ${dns}`);
    }
  }

  const ca = new X509Certificate(options.caCertificatePem);
  const caKey = createPrivateKey(options.caPrivateKeyPem);
  if (!ca.checkPrivateKey(caKey)) {
    throw new Error("the CA private key does not belong to the CA certificate");
  }
  // The issuer field must repeat the CA's subject byte for byte: take it from the CA certificate itself.
  // TBSCertificate = version, serial, signature, issuer, validity, subject, ...
  const caSubject = children(
    children(pemToDer(options.caCertificatePem))[0],
  )[5];

  const { publicKey, privateKey } = newKeyPair();
  const { notBefore, notAfter } = validity(
    options.now ?? new Date(),
    options.validityDays,
  );
  const alternativeNames = sequence(
    ...dnsNames.map((dns) => implicit(2, Buffer.from(dns, "ascii"))),
    ...ipAddresses.map((ip) =>
      implicit(7, Buffer.from(ip.split(".").map(Number))),
    ),
  );
  const certificatePem = assemble({
    issuer: caSubject,
    subject: name(ipAddresses[0] ?? dnsNames[0]),
    subjectPublicKey: publicKey,
    signingKey: caKey,
    notBefore,
    notAfter,
    extensions: [
      extension(OID.basicConstraints, true, sequence()),
      // digitalSignature (bit 0): 1000 0000, seven unused bits.
      extension(OID.keyUsage, true, bitString(Buffer.from([0x80]), 7)),
      extension(
        OID.extKeyUsage,
        false,
        sequence(objectIdentifier(OID.serverAuth)),
      ),
      extension(OID.subjectAltName, false, alternativeNames),
      extension(
        OID.subjectKeyIdentifier,
        false,
        octetString(keyIdentifier(publicKey)),
      ),
      extension(
        OID.authorityKeyIdentifier,
        false,
        sequence(implicit(0, keyIdentifier(createPublicKey(caKey)))),
      ),
    ],
  });
  return { certificatePem, privateKeyPem: privateKeyPem(privateKey) };
}

/** SHA-256 fingerprint of a PEM certificate, as colon-separated upper-case hex (what `openssl x509 -fingerprint` prints). */
export function fingerprintSha256(certificatePem: string): string {
  return new X509Certificate(certificatePem).fingerprint256;
}
