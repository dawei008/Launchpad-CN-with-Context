// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { ChildProcess, execFileSync, spawn } from "node:child_process";
import { createPrivateKey, X509Certificate } from "node:crypto";
import { existsSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import * as https from "node:https";
import { AddressInfo, createServer } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  createCertificateAuthority,
  fingerprintSha256,
  issueServerCertificate,
} from "../../../../lib/constructs/cn/entry/lambda/x509";

const NOW = new Date("2026-11-27T12:00:00Z");

function authority() {
  return createCertificateAuthority({
    commonName: "COA entry CA (coa-dev)",
    validityDays: 3650,
    now: NOW,
  });
}

function server(ca = authority(), ipAddresses = ["203.0.113.10"]) {
  return issueServerCertificate({
    caCertificatePem: ca.certificatePem,
    caPrivateKeyPem: ca.privateKeyPem,
    ipAddresses,
    validityDays: 397,
    now: NOW,
  });
}

describe("certificate authority", () => {
  const ca = authority();
  const cert = new X509Certificate(ca.certificatePem);

  test("is a self-signed CA certificate that OpenSSL parses", () => {
    expect(cert.ca).toBe(true);
    expect(cert.subject).toBe("CN=COA entry CA (coa-dev)");
    expect(cert.issuer).toBe(cert.subject);
    expect(cert.verify(cert.publicKey)).toBe(true);
    expect(cert.checkIssued(cert)).toBe(true);
  });

  test("uses EC P-256 and belongs to its private key", () => {
    expect(cert.publicKey.asymmetricKeyType).toBe("ec");
    expect(cert.publicKey.asymmetricKeyDetails?.namedCurve).toBe("prime256v1");
    expect(cert.checkPrivateKey(createPrivateKey(ca.privateKeyPem))).toBe(true);
  });

  test("is valid from five minutes before issue for the requested number of days", () => {
    expect(new Date(cert.validFrom).getTime()).toBe(
      NOW.getTime() - 5 * 60 * 1000,
    );
    expect(new Date(cert.validTo).getTime()).toBe(
      NOW.getTime() + 3650 * 86400 * 1000,
    );
  });

  test("may sign certificates and nothing else", () => {
    // Node exposes extended key usage only; the key-usage bits are checked with the openssl CLI below.
    expect(cert.keyUsage).toBeUndefined();
  });

  test("two authorities never share a key or a serial number", () => {
    const other = new X509Certificate(authority().certificatePem);
    expect(other.serialNumber).not.toBe(cert.serialNumber);
    expect(other.publicKey.export({ type: "spki", format: "der" })).not.toEqual(
      cert.publicKey.export({ type: "spki", format: "der" }),
    );
  });

  test("PEM is small enough for an SSM parameter and a custom-resource response", () => {
    expect(ca.certificatePem.length).toBeLessThan(1200);
    expect(ca.certificatePem).toMatch(
      /^-----BEGIN CERTIFICATE-----\n[\s\S]+\n-----END CERTIFICATE-----\n$/,
    );
    expect(ca.certificatePem).not.toContain("PRIVATE KEY");
  });

  test("refuses unusable input", () => {
    expect(() =>
      createCertificateAuthority({ commonName: "", validityDays: 10 }),
    ).toThrow();
    expect(() =>
      createCertificateAuthority({ commonName: "x", validityDays: 0 }),
    ).toThrow();
    expect(() =>
      createCertificateAuthority({
        commonName: "x".repeat(65),
        validityDays: 10,
      }),
    ).toThrow();
  });
});

describe("server certificate", () => {
  const ca = authority();
  const leaf = server(ca);
  const caCert = new X509Certificate(ca.certificatePem);
  const cert = new X509Certificate(leaf.certificatePem);

  test("is signed by the authority and is not itself a CA", () => {
    expect(cert.ca).toBe(false);
    expect(cert.verify(caCert.publicKey)).toBe(true);
    expect(cert.checkIssued(caCert)).toBe(true);
    expect(cert.issuer).toBe(caCert.subject);
    expect(cert.subject).toBe("CN=203.0.113.10");
  });

  test("names the Elastic IP as subject alternative name, and only that", () => {
    expect(cert.subjectAltName).toBe("IP Address:203.0.113.10");
    expect(cert.checkIP("203.0.113.10")).toBe("203.0.113.10");
    expect(cert.checkIP("203.0.113.11")).toBeUndefined();
    expect(cert.checkHost("entry.example.com")).toBeUndefined();
  });

  test("is for TLS server authentication", () => {
    expect(cert.keyUsage).toEqual(["1.3.6.1.5.5.7.3.1"]);
  });

  test("serial numbers are unique, positive and 16 bytes", () => {
    const serials = new Set([cert.serialNumber, caCert.serialNumber]);
    for (let i = 0; i < 20; i += 1)
      serials.add(new X509Certificate(server(ca).certificatePem).serialNumber);
    expect(serials.size).toBe(22);
    for (const serial of serials) expect(serial).toMatch(/^[4-7][0-9A-F]{31}$/);
  });

  test("is valid for the requested days from five minutes before issue", () => {
    expect(new Date(cert.validFrom).getTime()).toBe(
      NOW.getTime() - 5 * 60 * 1000,
    );
    expect(new Date(cert.validTo).getTime()).toBe(
      NOW.getTime() + 397 * 86400 * 1000,
    );
  });

  test("dates from 2050 on are encoded so that OpenSSL reads them back", () => {
    const far = createCertificateAuthority({
      commonName: "x",
      validityDays: 36500,
      now: NOW,
    });
    expect(
      new Date(
        new X509Certificate(far.certificatePem).validTo,
      ).getUTCFullYear(),
    ).toBe(2126);
  });

  test("belongs to its own private key, not the authority's", () => {
    expect(cert.checkPrivateKey(createPrivateKey(leaf.privateKeyPem))).toBe(
      true,
    );
    expect(cert.checkPrivateKey(createPrivateKey(ca.privateKeyPem))).toBe(
      false,
    );
  });

  test("is not accepted under another authority", () => {
    const stranger = new X509Certificate(authority().certificatePem);
    expect(cert.verify(stranger.publicKey)).toBe(false);
  });

  test("supports several addresses and DNS names", () => {
    const multi = new X509Certificate(
      issueServerCertificate({
        caCertificatePem: ca.certificatePem,
        caPrivateKeyPem: ca.privateKeyPem,
        ipAddresses: ["203.0.113.10", "127.0.0.1"],
        dnsNames: ["entry.internal"],
        validityDays: 30,
        now: NOW,
      }).certificatePem,
    );
    expect(multi.subjectAltName).toBe(
      "DNS:entry.internal, IP Address:203.0.113.10, IP Address:127.0.0.1",
    );
    expect(multi.checkHost("entry.internal")).toBe("entry.internal");
  });

  test("refuses unusable input", () => {
    const base = {
      caCertificatePem: ca.certificatePem,
      caPrivateKeyPem: ca.privateKeyPem,
      validityDays: 30,
    };
    expect(() => issueServerCertificate({ ...base, ipAddresses: [] })).toThrow(
      /at least one/,
    );
    expect(() =>
      issueServerCertificate({ ...base, ipAddresses: ["not-an-ip"] }),
    ).toThrow(/IPv4/);
    expect(() =>
      issueServerCertificate({
        ...base,
        ipAddresses: ["1.2.3.4"],
        dnsNames: ["bad name"],
      }),
    ).toThrow(/DNS/);
    expect(() =>
      issueServerCertificate({
        ...base,
        ipAddresses: ["1.2.3.4"],
        caPrivateKeyPem: authority().privateKeyPem,
      }),
    ).toThrow(/does not belong/);
  });

  test("fingerprint matches Node's", () => {
    expect(fingerprintSha256(ca.certificatePem)).toBe(caCert.fingerprint256);
    expect(fingerprintSha256(ca.certificatePem)).toMatch(
      /^([0-9A-F]{2}:){31}[0-9A-F]{2}$/,
    );
  });
});

describe("a real TLS handshake", () => {
  // Certificates valid now (the fixed date above is for exact validity assertions).
  const ca = createCertificateAuthority({
    commonName: "COA entry test CA",
    validityDays: 2,
  });
  const leaf = issueServerCertificate({
    caCertificatePem: ca.certificatePem,
    caPrivateKeyPem: ca.privateKeyPem,
    ipAddresses: ["127.0.0.1"],
    validityDays: 1,
  });
  let httpsServer: https.Server;
  let port: number;

  beforeAll(async () => {
    httpsServer = https.createServer(
      { cert: leaf.certificatePem, key: leaf.privateKeyPem },
      (_req, res) => {
        res.end("ok");
      },
    );
    await new Promise<void>((resolve) =>
      httpsServer.listen(0, "127.0.0.1", resolve),
    );
    port = (httpsServer.address() as AddressInfo).port;
  });
  afterAll(async () => {
    await new Promise((resolve) => httpsServer.close(resolve));
  });

  function request(options: https.RequestOptions): Promise<string> {
    return new Promise((resolve, reject) => {
      const req = https.get(
        { host: "127.0.0.1", port, path: "/", agent: false, ...options },
        (res) => {
          let body = "";
          res.on("data", (chunk) => (body += chunk));
          res.on("end", () => resolve(body));
        },
      );
      req.on("error", reject);
    });
  }

  test("succeeds for a client that trusts the CA and connects to the address in the certificate", async () => {
    await expect(request({ ca: ca.certificatePem })).resolves.toBe("ok");
  });

  test("fails without the CA", async () => {
    await expect(request({})).rejects.toMatchObject({
      code: expect.stringMatching(
        /UNABLE_TO_VERIFY_LEAF_SIGNATURE|SELF_SIGNED_CERT_IN_CHAIN|UNABLE_TO_GET_ISSUER_CERT_LOCALLY/,
      ),
    });
  });

  test("fails with another CA", async () => {
    const other = createCertificateAuthority({
      commonName: "COA entry test CA",
      validityDays: 2,
    });
    await expect(request({ ca: other.certificatePem })).rejects.toBeTruthy();
  });

  test("fails when the client connects under a name the certificate does not carry", async () => {
    await expect(
      request({
        ca: ca.certificatePem,
        servername: "localhost",
        headers: { host: "localhost" },
        host: "localhost",
      }),
    ).rejects.toMatchObject({
      code: "ERR_TLS_CERT_ALTNAME_INVALID",
    });
  });
});

describe("the entry service presents the generated certificate", () => {
  // The real `python -m coa_entry` process with a certificate from this issuer, and three clients that trust
  // nothing but the generated CA: Node's tls, Python's ssl and curl. Skipped where the repository's Python
  // environment is not installed.
  const repo = join(__dirname, "../../../../..");
  const python = join(repo, ".venv/bin/python");
  const available = existsSync(python);
  const maybe = available ? test : test.skip;
  let dir: string;
  let entry: ChildProcess | undefined;
  let port = 0;
  const ca = createCertificateAuthority({
    commonName: "COA entry test CA",
    validityDays: 2,
  });
  const leaf = issueServerCertificate({
    caCertificatePem: ca.certificatePem,
    caPrivateKeyPem: ca.privateKeyPem,
    ipAddresses: ["127.0.0.1"],
    validityDays: 1,
  });

  const nodeGet = (options: https.RequestOptions): Promise<number> =>
    new Promise((resolve, reject) => {
      const req = https.get(
        { host: "127.0.0.1", port, path: "/healthz", agent: false, ...options },
        (res) => {
          res.resume();
          res.on("end", () => resolve(res.statusCode ?? 0));
        },
      );
      req.on("error", reject);
    });

  beforeAll(async () => {
    if (!available) return;
    dir = mkdtempSync(join(tmpdir(), "coa-entry-tls-"));
    writeFileSync(join(dir, "ca.pem"), ca.certificatePem);
    writeFileSync(join(dir, "cert.pem"), leaf.certificatePem);
    writeFileSync(join(dir, "key.pem"), leaf.privateKeyPem, { mode: 0o600 });
    const probe = createServer();
    await new Promise<void>((resolve) => probe.listen(0, "127.0.0.1", resolve));
    port = (probe.address() as AddressInfo).port;
    await new Promise((resolve) => probe.close(resolve));
    entry = spawn(python, ["-m", "coa_entry"], {
      env: {
        PATH: process.env.PATH ?? "",
        PYTHONPATH: join(repo, "entry/src"),
        AWS_REGION: "cn-northwest-1",
        AWS_EC2_METADATA_DISABLED: "true",
        AWS_CONFIG_FILE: "/dev/null",
        AWS_SHARED_CREDENTIALS_FILE: "/dev/null",
        ENTRY_PUBLIC_ORIGIN: `https://127.0.0.1:${port}`,
        ENTRY_LISTEN_HOST: "127.0.0.1",
        ENTRY_LISTEN_PORT: String(port),
        ENTRY_TLS_CERT_FILE: join(dir, "cert.pem"),
        ENTRY_TLS_KEY_FILE: join(dir, "key.pem"),
      },
      stdio: "ignore",
    });
    for (let attempt = 0; attempt < 100; attempt += 1) {
      try {
        if ((await nodeGet({ ca: ca.certificatePem })) === 200) return;
      } catch {
        await new Promise((resolve) => setTimeout(resolve, 100));
      }
    }
    throw new Error("the entry service did not start");
  }, 30000);

  afterAll(() => {
    entry?.kill("SIGTERM");
    if (dir) rmSync(dir, { recursive: true, force: true });
  });

  maybe(
    "Node tls: accepted with the CA, refused without it and under another name",
    async () => {
      await expect(nodeGet({ ca: ca.certificatePem })).resolves.toBe(200);
      await expect(nodeGet({})).rejects.toBeTruthy();
      await expect(
        nodeGet({ ca: ca.certificatePem, host: "localhost" }),
      ).rejects.toMatchObject({
        code: "ERR_TLS_CERT_ALTNAME_INVALID",
      });
    },
  );

  maybe(
    "Python ssl: accepted with the CA (address checked), refused without it and under another name",
    () => {
      const script = [
        "import ssl, sys, urllib.request",
        "ctx = ssl.create_default_context(cafile=sys.argv[2]) if sys.argv[2] != '-' else ssl.create_default_context()",
        "assert ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED",
        "print(urllib.request.urlopen(sys.argv[1], context=ctx, timeout=10).status)",
      ].join("\n");
      const run = (url: string, caFile: string) =>
        execFileSync(python, ["-c", script, url, caFile], {
          encoding: "utf8",
          stdio: "pipe",
        }).trim();
      expect(
        run(`https://127.0.0.1:${port}/healthz`, join(dir, "ca.pem")),
      ).toBe("200");
      expect(() => run(`https://127.0.0.1:${port}/healthz`, "-")).toThrow(
        /CERTIFICATE_VERIFY_FAILED/,
      );
      expect(() =>
        run(`https://localhost:${port}/healthz`, join(dir, "ca.pem")),
      ).toThrow(/CERTIFICATE_VERIFY_FAILED|doesn't match|Hostname mismatch/);
    },
  );

  let curl = true;
  try {
    execFileSync("curl", ["--version"], { stdio: "ignore" });
  } catch {
    curl = false;
  }
  (available && curl ? test : test.skip)(
    "curl: accepted with --cacert, refused without it and under another name",
    () => {
      const run = (args: string[]) =>
        execFileSync(
          "curl",
          [
            "-sS",
            "-o",
            "/dev/null",
            "-w",
            "%{http_code}",
            "--max-time",
            "10",
            ...args,
          ],
          {
            encoding: "utf8",
            stdio: "pipe",
            env: { PATH: process.env.PATH ?? "", HOME: dir },
          },
        );
      expect(
        run([
          "--cacert",
          join(dir, "ca.pem"),
          `https://127.0.0.1:${port}/healthz`,
        ]),
      ).toBe("200");
      expect(() => run([`https://127.0.0.1:${port}/healthz`])).toThrow();
      expect(() =>
        run([
          "--cacert",
          join(dir, "ca.pem"),
          `https://localhost:${port}/healthz`,
        ]),
      ).toThrow();
    },
  );
});

describe("an implementation that is not OpenSSL agrees (Python cryptography, Rust X.509)", () => {
  // Node's X509Certificate and the openssl CLI are the same library. `cryptography` parses and path-validates
  // X.509 with its own Rust code, so this is the independent reading. The repository's environment has it
  // (a dependency of PyJWT[crypto]); its absence is a failure of the set-up, not a reason to skip.
  const python = join(__dirname, "../../../../../.venv/bin/python");
  const SCRIPT = `
import ipaddress, json, sys
from cryptography import x509
from cryptography.x509 import verification
from cryptography.x509.oid import ExtendedKeyUsageOID

ca = x509.load_pem_x509_certificate(open(sys.argv[1], "rb").read())
leaf = x509.load_pem_x509_certificate(open(sys.argv[2], "rb").read())

def usage(cert):
    ext = cert.extensions.get_extension_for_class(x509.KeyUsage)
    names = ["digital_signature", "content_commitment", "key_encipherment", "data_encipherment",
             "key_agreement", "key_cert_sign", "crl_sign"]
    return {"critical": ext.critical, "set": sorted(n for n in names if getattr(ext.value, n))}

def basic(cert):
    ext = cert.extensions.get_extension_for_class(x509.BasicConstraints)
    return {"critical": ext.critical, "ca": ext.value.ca, "path_length": ext.value.path_length}

san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName)
eku = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
store = verification.Store([ca])
def verifies(address):
    try:
        verification.PolicyBuilder().store(store).build_server_verifier(
            x509.IPAddress(ipaddress.ip_address(address))).verify(leaf, [])
        return True
    except Exception:
        return False

print(json.dumps({
    "caUsage": usage(ca), "leafUsage": usage(leaf), "caBasic": basic(ca), "leafBasic": basic(leaf),
    "sanIps": [str(ip) for ip in san.value.get_values_for_type(x509.IPAddress)],
    "sanDns": san.value.get_values_for_type(x509.DNSName), "sanCritical": san.critical,
    "serverAuth": ExtendedKeyUsageOID.SERVER_AUTH in eku.value,
    "signatureHashes": [ca.signature_hash_algorithm.name, leaf.signature_hash_algorithm.name],
    "versions": [ca.version.name, leaf.version.name],
    "leafIssuerIsCaSubject": leaf.issuer == ca.subject,
    "akiMatchesSki": leaf.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value.key_identifier
        == ca.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value.digest,
    "verifiesForAddress": verifies(sys.argv[3]), "verifiesForOtherAddress": verifies("203.0.113.99"),
}))
`;
  let dir: string;
  beforeAll(() => {
    dir = mkdtempSync(join(tmpdir(), "coa-entry-x509-py-"));
  });
  afterAll(() => {
    rmSync(dir, { recursive: true, force: true });
  });

  test.each([["203.0.113.10"], ["255.128.200.254"]])(
    "extensions, key usage and path validation for %s",
    (address) => {
      expect(existsSync(python)).toBe(true);
      const ca = createCertificateAuthority({
        commonName: "COA entry test CA",
        validityDays: 3650,
      });
      const leaf = issueServerCertificate({
        caCertificatePem: ca.certificatePem,
        caPrivateKeyPem: ca.privateKeyPem,
        ipAddresses: [address],
        validityDays: 397,
      });
      writeFileSync(join(dir, "ca.pem"), ca.certificatePem);
      writeFileSync(join(dir, "leaf.pem"), leaf.certificatePem);
      const seen = JSON.parse(
        execFileSync(
          python,
          ["-c", SCRIPT, join(dir, "ca.pem"), join(dir, "leaf.pem"), address],
          {
            encoding: "utf8",
            stdio: "pipe",
          },
        ),
      );
      expect(seen).toEqual({
        // The leaf may sign a TLS handshake and nothing else; the CA may sign certificates and CRLs and nothing else.
        caUsage: { critical: true, set: ["crl_sign", "key_cert_sign"] },
        leafUsage: { critical: true, set: ["digital_signature"] },
        caBasic: { critical: true, ca: true, path_length: 0 },
        leafBasic: { critical: true, ca: false, path_length: null },
        sanIps: [address],
        sanDns: [],
        sanCritical: false,
        serverAuth: true,
        signatureHashes: ["sha256", "sha256"],
        versions: ["v3", "v3"],
        leafIssuerIsCaSubject: true,
        akiMatchesSki: true,
        verifiesForAddress: true,
        verifiesForOtherAddress: false,
      });
    },
  );
});

describe("openssl agrees", () => {
  // The CLI is part of every build host this repository supports; without it this block fails rather than
  // passing unseen.
  const maybe = test;
  let dir: string;

  beforeAll(() => {
    dir = mkdtempSync(join(tmpdir(), "coa-entry-x509-"));
  });
  afterAll(() => {
    rmSync(dir, { recursive: true, force: true });
  });

  maybe(
    "chain verifies for TLS server use and the extensions read as intended",
    () => {
      const ca = createCertificateAuthority({
        commonName: "COA entry test CA",
        validityDays: 2,
      });
      const leaf = issueServerCertificate({
        caCertificatePem: ca.certificatePem,
        caPrivateKeyPem: ca.privateKeyPem,
        ipAddresses: ["203.0.113.10"],
        validityDays: 1,
      });
      const caFile = join(dir, "ca.pem");
      const leafFile = join(dir, "leaf.pem");
      writeFileSync(caFile, ca.certificatePem);
      writeFileSync(leafFile, leaf.certificatePem);

      const verified = execFileSync(
        "openssl",
        [
          "verify",
          "-x509_strict",
          "-purpose",
          "sslserver",
          "-verify_ip",
          "203.0.113.10",
          "-CAfile",
          caFile,
          leafFile,
        ],
        { encoding: "utf8" },
      );
      expect(verified).toContain("OK");

      const caText = execFileSync(
        "openssl",
        ["x509", "-in", caFile, "-noout", "-text"],
        { encoding: "utf8" },
      );
      expect(caText).toMatch(
        /X509v3 Basic Constraints: critical\s+CA:TRUE, pathlen:0/,
      );
      expect(caText).toMatch(
        /X509v3 Key Usage: critical\s+Certificate Sign, CRL Sign/,
      );
      expect(caText).toContain("ecdsa-with-SHA256");

      const leafText = execFileSync(
        "openssl",
        ["x509", "-in", leafFile, "-noout", "-text"],
        { encoding: "utf8" },
      );
      expect(leafText).toMatch(/X509v3 Basic Constraints: critical\s+CA:FALSE/);
      expect(leafText).toMatch(
        /X509v3 Key Usage: critical\s+Digital Signature/,
      );
      expect(leafText).toMatch(
        /X509v3 Extended Key Usage:\s+TLS Web Server Authentication/,
      );
      expect(leafText).toMatch(
        /X509v3 Subject Alternative Name:\s+IP Address:203\.0\.113\.10/,
      );
      expect(leafText).toMatch(/X509v3 Authority Key Identifier/);
      expect(leafText).toContain("Signature Algorithm: ecdsa-with-SHA256");
      expect(leafText).not.toMatch(/DNS:/); // the address is an iPAddress entry, not a DNS name
      expect(leafText).toContain("Version: 3");
      // The leaf's authority key identifier is the CA's subject key identifier.
      const ski = /X509v3 Subject Key Identifier:\s+([0-9A-F:]+)/.exec(
        caText,
      )?.[1];
      expect(ski).toBeTruthy();
      expect(leafText).toContain(ski as string);

      // A wrong address is refused.
      expect(() =>
        execFileSync(
          "openssl",
          [
            "verify",
            "-x509_strict",
            "-verify_ip",
            "203.0.113.99",
            "-CAfile",
            caFile,
            leafFile,
          ],
          { stdio: "pipe" },
        ),
      ).toThrow();
    },
  );
});
