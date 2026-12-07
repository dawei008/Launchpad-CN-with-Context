// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Renewal, from one end to the other: what the issuing function writes for the
 * Launchpad console is what the console's host picks up.
 *
 * The two halves live in different products and never meet in either one's own
 * tests. Here the real issuing function (`certificate-handler.ts`) writes to an
 * in-memory secret store, and the real host scripts
 * (`launchpad/infra/ec2/entry-tls-refresh.sh`, which `scripts/host-update.sh`
 * runs as its step 12a, and `entry-tls-cert.sh`) read that secret through a
 * stand-in `aws` command. A changed `CertificateGeneration` — what
 * `SCL_ENTRY_CERTIFICATE_GENERATION` becomes — must end as a new certificate
 * in the directory nginx serves from, under the same authority. Nothing
 * reaches AWS; `nginx` and `systemctl` are stand-ins that record their calls.
 */

import {
  GetSecretValueCommand,
  PutSecretValueCommand,
} from "@aws-sdk/client-secrets-manager";
import type {
  CloudFormationCustomResourceCreateEvent,
  CloudFormationCustomResourceUpdateEvent,
} from "aws-lambda";
import { spawnSync } from "node:child_process";
import { X509Certificate } from "node:crypto";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import {
  handleEvent,
  SecretStore,
} from "../../../../lib/constructs/cn/entry/lambda/certificate-handler";

const REPOSITORY = path.resolve(__dirname, "../../../../../..");
const HOST_SCRIPTS = path.join(REPOSITORY, "launchpad", "infra", "ec2");
const REFRESH = path.join(HOST_SCRIPTS, "entry-tls-refresh.sh");

const ARN =
  "arn:aws-cn:secretsmanager:cn-northwest-1:111122223333:secret:coa-dev-entry";
const CA_ARN = `${ARN}/ca-AbCdEf`;
const LAUNCHPAD_ARN = `${ARN}/launchpad-tls-MnOpQr`;
/** The name the identity stack gives the secret and the host is told (the template's ConsoleTlsSecretName). */
const LAUNCHPAD_SECRET_NAME = "coa-dev-entry/launchpad-tls";
const CONSOLE_ADDRESS = "203.0.113.20";

const properties = (generations: {
  certificate: string;
  ca?: string;
}): Record<string, unknown> => ({
  ServiceToken: "token",
  CaSecretArn: CA_ARN,
  TlsSecretArn: `${ARN}/tls-GhIjKl`,
  IpAddresses: ["203.0.113.10"],
  DnsNames: [],
  AdditionalCertificates: [
    {
      Name: "Launchpad",
      SecretArn: LAUNCHPAD_ARN,
      IpAddresses: [CONSOLE_ADDRESS],
      DnsNames: [],
    },
  ],
  CaCommonName: "COA entry CA (coa-dev-entry)",
  CaValidityDays: "3650",
  ServerValidityDays: "397",
  CaGeneration: generations.ca ?? "1",
  CertificateGeneration: generations.certificate,
});

class Secrets implements SecretStore {
  readonly values = new Map<string, string>();

  async send(
    command: GetSecretValueCommand | PutSecretValueCommand,
  ): Promise<{ SecretString?: string }> {
    const id = command.input.SecretId as string;
    if (command instanceof PutSecretValueCommand) {
      this.values.set(id, command.input.SecretString as string);
      return {};
    }
    if (!this.values.has(id)) {
      throw Object.assign(new Error("no current version"), {
        name: "ResourceNotFoundException",
      });
    }
    return { SecretString: this.values.get(id) };
  }
}

const event = {
  ServiceToken: "token",
  ResponseURL: "https://example.invalid/",
  StackId: "stack",
  RequestId: "request",
  LogicalResourceId: "EntryCertificates",
  ResourceType: "Custom::CoaEntryCertificates",
};

/** One deployment of the identity stack: the issuing function is called with the stack's properties. */
async function deploy(
  store: Secrets,
  current: Record<string, unknown>,
  previous?: Record<string, unknown>,
): Promise<Record<string, string>> {
  const result = await handleEvent(
    previous
      ? ({
          ...event,
          RequestType: "Update",
          PhysicalResourceId: `entry-certificates:${CA_ARN}`,
          ResourceProperties: current,
          OldResourceProperties: previous,
        } as CloudFormationCustomResourceUpdateEvent)
      : ({
          ...event,
          RequestType: "Create",
          ResourceProperties: current,
        } as CloudFormationCustomResourceCreateEvent),
    store,
  );
  return result.Data as Record<string, string>;
}

/** A Launchpad host, as far as its certificate goes: the env file, nginx's directory, and stand-in commands. */
class Host {
  readonly root = fs.mkdtempSync(path.join(os.tmpdir(), "lp-host-"));
  readonly tlsDir = path.join(this.root, "launchpad-tls");
  private readonly bin = path.join(this.root, "bin");
  private readonly envFile = path.join(this.root, "env");
  private readonly secretFile = path.join(this.root, "secret-value");
  private readonly log = path.join(this.root, "calls.log");

  constructor() {
    fs.mkdirSync(this.bin);
    fs.writeFileSync(
      this.envFile,
      `LAUNCHPAD_CONSOLE_TLS_SECRET=${LAUNCHPAD_SECRET_NAME}\nLAUNCHPAD_REGION=cn-northwest-1\n`,
    );
    // `aws secretsmanager get-secret-value … --query SecretString --output text` prints the value.
    this.command(
      "aws",
      `printf '%s\\n' "aws $*" >> "${this.log}"\ncat "${this.secretFile}"\n`,
    );
    for (const name of ["nginx", "systemctl"]) {
      this.command(name, `printf '%s\\n' "${name} $*" >> "${this.log}"\n`);
    }
  }

  private command(name: string, body: string): void {
    fs.writeFileSync(path.join(this.bin, name), `#!/bin/bash\n${body}`, {
      mode: 0o755,
    });
  }

  /** What Secrets Manager holds under the console's secret name right now. */
  secretIs(value: string): void {
    fs.writeFileSync(this.secretFile, value);
  }

  /** Step 12a of `scripts/host-update.sh`. Returns what it printed and the commands it ran. */
  update(): { output: string; calls: string[] } {
    fs.rmSync(this.log, { force: true });
    const result = spawnSync(
      "bash",
      [
        "-c",
        `. "${REFRESH}" && refresh_entry_tls_cert "${this.envFile}" "${this.tlsDir}"`,
      ],
      {
        encoding: "utf8",
        env: { ...process.env, PATH: `${this.bin}:${process.env.PATH}` },
      },
    );
    expect(result.status).toBe(0); // the step never aborts an update
    return {
      output: result.stdout + result.stderr,
      calls: fs.existsSync(this.log)
        ? fs.readFileSync(this.log, "utf8").trim().split("\n")
        : [],
    };
  }

  served(): X509Certificate {
    return new X509Certificate(
      fs.readFileSync(path.join(this.tlsDir, "cert.pem")),
    );
  }

  remove(): void {
    fs.rmSync(this.root, { recursive: true, force: true });
  }
}

describe("a renewed console certificate reaches the Launchpad host", () => {
  let host: Host;
  beforeEach(() => {
    host = new Host();
  });
  afterEach(() => host.remove());

  test("the host scripts this test runs are the ones host-update.sh runs", () => {
    const update = fs.readFileSync(
      path.join(REPOSITORY, "launchpad", "scripts", "host-update.sh"),
      "utf8",
    );
    expect(update).toContain("infra/ec2/entry-tls-refresh.sh");
    expect(update).toContain("refresh_entry_tls_cert");
    expect(fs.readFileSync(REFRESH, "utf8")).toContain("entry-tls-cert.sh");
  });

  test("first deployment, a host update, a changed certificate generation, and the next host update", async () => {
    const store = new Secrets();
    const first = await deploy(store, properties({ certificate: "1" }));
    host.secretIs(store.values.get(LAUNCHPAD_ARN) as string);

    // The host's first fetch: the pair is in place and nginx is told.
    let step = host.update();
    expect(step.calls[0]).toBe(
      `aws secretsmanager get-secret-value --secret-id ${LAUNCHPAD_SECRET_NAME} --region cn-northwest-1 --query SecretString --output text`,
    );
    expect(step.calls.slice(1)).toEqual(["nginx -t", "systemctl reload nginx"]);
    expect(host.served().fingerprint256).toBe(
      first.LaunchpadCertificateFingerprintSha256,
    );
    expect(host.served().subjectAltName).toContain(CONSOLE_ADDRESS);
    expect(fs.statSync(path.join(host.tlsDir, "key.pem")).mode & 0o777).toBe(
      0o600,
    );

    // Nothing was renewed: the next host update leaves nginx alone.
    step = host.update();
    expect(step.output).toContain("certificate unchanged");
    expect(step.calls.filter((call) => !call.startsWith("aws "))).toEqual([]);

    // SCL_ENTRY_CERTIFICATE_GENERATION=2 and phase 1: one property of the resource changes.
    const renewed = await deploy(
      store,
      properties({ certificate: "2" }),
      properties({ certificate: "1" }),
    );
    expect(renewed.CaFingerprintSha256).toBe(first.CaFingerprintSha256);
    expect(renewed.LaunchpadCertificateFingerprintSha256).not.toBe(
      first.LaunchpadCertificateFingerprintSha256,
    );
    // Until the host is updated it keeps serving the certificate it has, which is still the authority's.
    expect(host.served().fingerprint256).toBe(
      first.LaunchpadCertificateFingerprintSha256,
    );

    host.secretIs(store.values.get(LAUNCHPAD_ARN) as string);
    step = host.update();
    expect(step.output).toContain("certificate renewed");
    expect(step.calls.slice(1)).toEqual(["nginx -t", "systemctl reload nginx"]);
    const served = host.served();
    expect(served.fingerprint256).toBe(
      renewed.LaunchpadCertificateFingerprintSha256,
    );
    // What the operator's record says (the stack output) is what the host serves, and the
    // authority users imported still vouches for it.
    expect(new Date(served.validTo).toISOString()).toBe(
      renewed.LaunchpadCertificateNotAfter,
    );
    const authority = new X509Certificate(renewed.CaCertificatePem);
    expect(served.verify(authority.publicKey)).toBe(true);
    expect(authority.fingerprint256).toBe(
      new X509Certificate(first.CaCertificatePem).fingerprint256,
    );
  });

  test("a replaced authority reaches the host's server certificate the same way; the CA file is not this step's", async () => {
    const store = new Secrets();
    const first = await deploy(store, properties({ certificate: "1" }));
    host.secretIs(store.values.get(LAUNCHPAD_ARN) as string);
    host.update();

    const replaced = await deploy(
      store,
      properties({ certificate: "1", ca: "2" }),
      properties({ certificate: "1" }),
    );
    expect(replaced.CaFingerprintSha256).not.toBe(first.CaFingerprintSha256);
    host.secretIs(store.values.get(LAUNCHPAD_ARN) as string);
    const step = host.update();

    expect(step.output).toContain("certificate renewed");
    const served = host.served();
    expect(
      served.verify(new X509Certificate(replaced.CaCertificatePem).publicKey),
    ).toBe(true);
    expect(
      served.verify(new X509Certificate(first.CaCertificatePem).publicKey),
    ).toBe(false);
    // The step reads one secret and writes the pair: it never fetches the CA certificate, which
    // is why a replaced authority needs the host's CA file written by hand (entry.md §3).
    expect(step.calls.filter((call) => call.startsWith("aws "))).toHaveLength(
      1,
    );
    expect(fs.readdirSync(host.tlsDir).sort()).toEqual(["cert.pem", "key.pem"]);
  });

  test("a secret that is not a usable pair leaves the host with the certificate it had", async () => {
    const store = new Secrets();
    const first = await deploy(store, properties({ certificate: "1" }));
    host.secretIs(store.values.get(LAUNCHPAD_ARN) as string);
    host.update();

    const other = await deploy(new Secrets(), properties({ certificate: "1" }));
    expect(other.CaFingerprintSha256).not.toBe(first.CaFingerprintSha256);
    const pair = JSON.parse(store.values.get(LAUNCHPAD_ARN) as string);
    for (const damaged of [
      "not json",
      JSON.stringify({ certificate: pair.certificate }),
      JSON.stringify({ cert: pair.certificate, key: pair.privateKey }),
    ]) {
      host.secretIs(damaged);
      const step = host.update();
      expect(step.output).toContain("WARNING");
      expect(step.calls.filter((call) => !call.startsWith("aws "))).toEqual([]);
      expect(host.served().fingerprint256).toBe(
        first.LaunchpadCertificateFingerprintSha256,
      );
    }
  });
});
