// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import {
  GetSecretValueCommand,
  PutSecretValueCommand,
} from "@aws-sdk/client-secrets-manager";
import type {
  CloudFormationCustomResourceCreateEvent,
  CloudFormationCustomResourceEvent,
  CloudFormationCustomResourceUpdateEvent,
} from "aws-lambda";
import { createPrivateKey, X509Certificate } from "node:crypto";
import {
  ensureCertificates,
  handleEvent,
  handler,
  parseProperties,
  SecretStore,
} from "../../../../lib/constructs/cn/entry/lambda/certificate-handler";

const CA_ARN =
  "arn:aws-cn:secretsmanager:cn-northwest-1:111122223333:secret:coa-dev-entry/ca-AbCdEf";
const TLS_ARN =
  "arn:aws-cn:secretsmanager:cn-northwest-1:111122223333:secret:coa-dev-entry/tls-GhIjKl";

const LAUNCHPAD_ARN =
  "arn:aws-cn:secretsmanager:cn-northwest-1:111122223333:secret:coa-dev-entry/launchpad-tls-MnOpQr";
/** One more certificate from the same authority, for the Launchpad console's address. */
const LAUNCHPAD = {
  Name: "Launchpad",
  SecretArn: LAUNCHPAD_ARN,
  IpAddresses: ["203.0.113.20"],
  DnsNames: [],
};

const PROPS = {
  ServiceToken: "token",
  CaSecretArn: CA_ARN,
  TlsSecretArn: TLS_ARN,
  IpAddresses: ["203.0.113.10"],
  DnsNames: [],
  CaCommonName: "COA entry CA (coa-dev)",
  CaValidityDays: "3650",
  ServerValidityDays: "397",
  CaGeneration: "1",
  CertificateGeneration: "1",
};

class FakeStore implements SecretStore {
  readonly values = new Map<string, string>();
  readonly puts: string[] = [];
  failOnPut?: Error;

  async send(
    command: GetSecretValueCommand | PutSecretValueCommand,
  ): Promise<{ SecretString?: string }> {
    const id = command.input.SecretId as string;
    if (command instanceof PutSecretValueCommand) {
      if (this.failOnPut) throw this.failOnPut;
      this.values.set(id, command.input.SecretString as string);
      this.puts.push(id);
      return {};
    }
    if (!this.values.has(id)) {
      throw Object.assign(new Error("no current version"), {
        name: "ResourceNotFoundException",
      });
    }
    return { SecretString: this.values.get(id) };
  }

  secret(id: string): {
    certificate: string;
    privateKey: string;
    generation?: string;
    previous?: { certificate: string; privateKey: string; generation: string };
  } {
    return JSON.parse(this.values.get(id) as string);
  }
}

const base = {
  ServiceToken: "token",
  ResponseURL: "https://example.invalid/",
  StackId: "stack",
  RequestId: "request",
  LogicalResourceId: "EntryCertificates",
  ResourceType: "Custom::CoaEntryCertificates",
};
const create = (props: Record<string, unknown> = PROPS) =>
  ({
    ...base,
    RequestType: "Create",
    ResourceProperties: props,
  }) as CloudFormationCustomResourceCreateEvent;
const update = (
  old: Record<string, unknown>,
  current: Record<string, unknown> = PROPS,
) =>
  ({
    ...base,
    RequestType: "Update",
    PhysicalResourceId: `entry-certificates:${CA_ARN}`,
    ResourceProperties: current,
    OldResourceProperties: old,
  }) as CloudFormationCustomResourceUpdateEvent;
const fingerprint = (pem: string) => new X509Certificate(pem).fingerprint256;

describe("first deployment", () => {
  test("creates the authority and a server certificate signed by it", async () => {
    const store = new FakeStore();
    const result = await handleEvent(create(), store);

    const ca = new X509Certificate(store.secret(CA_ARN).certificate);
    const server = new X509Certificate(store.secret(TLS_ARN).certificate);
    expect(ca.ca).toBe(true);
    expect(server.verify(ca.publicKey)).toBe(true);
    expect(server.checkIP("203.0.113.10")).toBe("203.0.113.10");
    expect(
      server.checkPrivateKey(
        createPrivateKey(store.secret(TLS_ARN).privateKey),
      ),
    ).toBe(true);
    expect(
      ca.checkPrivateKey(createPrivateKey(store.secret(CA_ARN).privateKey)),
    ).toBe(true);
    expect(store.secret(CA_ARN).generation).toBe("1");
    expect(store.puts).toEqual([CA_ARN, TLS_ARN]);

    expect(result.PhysicalResourceId).toBe(`entry-certificates:${CA_ARN}`);
    expect(result.Data?.CaCertificatePem).toBe(
      store.secret(CA_ARN).certificate,
    );
    expect(result.Data?.CaFingerprintSha256).toBe(ca.fingerprint256);
    expect(result.Data?.ServerCertificateFingerprintSha256).toBe(
      server.fingerprint256,
    );
    expect(Date.parse(result.Data?.ServerCertificateNotAfter)).toBeGreaterThan(
      Date.now() + 396 * 86400 * 1000,
    );
  });

  test("the placeholder CloudFormation generates for an empty secret is replaced", async () => {
    const store = new FakeStore();
    store.values.set(CA_ARN, "Xk3;placeholder-password-0123456789");
    await handleEvent(create(), store);
    expect(new X509Certificate(store.secret(CA_ARN).certificate).ca).toBe(true);
  });

  test("a second create (stack re-created around retained secrets) keeps the authority", async () => {
    const store = new FakeStore();
    const first = await handleEvent(create(), store);
    const second = await handleEvent(create(), store);
    expect(second.Data?.CaFingerprintSha256).toBe(
      first.Data?.CaFingerprintSha256,
    );
  });

  test("what goes back to CloudFormation contains no key material and fits the response limit", async () => {
    const store = new FakeStore();
    const result = await handleEvent(create(), store);
    const serialized = JSON.stringify(result);
    expect(serialized).not.toContain("PRIVATE KEY");
    expect(serialized).not.toContain(
      store.secret(TLS_ARN).privateKey.split("\n")[1],
    );
    expect(serialized).not.toContain(
      store.secret(CA_ARN).privateKey.split("\n")[1],
    );
    expect(serialized.length).toBeLessThan(3000); // the custom-resource response is limited to 4096 bytes
  });

  test("nothing is written to the function's log", async () => {
    const spies = (["log", "info", "warn", "error", "debug"] as const).map(
      (level) => jest.spyOn(console, level).mockImplementation(() => undefined),
    );
    const stdout = jest.spyOn(process.stdout, "write");
    try {
      const store = new FakeStore();
      await handleEvent(create(), store);
      await handleEvent(update({ ...PROPS, CaGeneration: "0" }), store);
      for (const spy of spies) expect(spy).not.toHaveBeenCalled();
      const written = stdout.mock.calls.map((call) => String(call[0])).join("");
      expect(written).not.toContain("PRIVATE KEY");
    } finally {
      for (const spy of spies) spy.mockRestore();
      stdout.mockRestore();
    }
  });
});

describe("the authority is never replaced silently", () => {
  test("an ordinary update (address, validity, certificate generation) keeps it and reissues the server certificate", async () => {
    const store = new FakeStore();
    const created = await handleEvent(create(), store);
    const firstServer = store.secret(TLS_ARN).certificate;
    for (const changed of [
      { ...PROPS, IpAddresses: ["203.0.113.77"] },
      { ...PROPS, ServerValidityDays: "200" },
      { ...PROPS, CertificateGeneration: "2" },
    ]) {
      store.puts.length = 0;
      const updated = await handleEvent(update(PROPS, changed), store);
      expect(store.puts).toEqual([TLS_ARN]);
      expect(updated.Data?.CaFingerprintSha256).toBe(
        created.Data?.CaFingerprintSha256,
      );
      expect(updated.PhysicalResourceId).toBe(created.PhysicalResourceId); // no replacement, so no delete
    }
    expect(store.secret(TLS_ARN).certificate).not.toBe(firstServer);
  });

  test("a changed common name alone does not replace it", async () => {
    const store = new FakeStore();
    const created = await handleEvent(create(), store);
    const renamed = { ...PROPS, CaCommonName: "COA entry CA (renamed)" };
    const updated = await handleEvent(update(PROPS, renamed), store);
    expect(updated.Data?.CaFingerprintSha256).toBe(
      created.Data?.CaFingerprintSha256,
    );
    expect(new X509Certificate(store.secret(CA_ARN).certificate).subject).toBe(
      "CN=COA entry CA (coa-dev)",
    );
    // The new name is used when the operator does ask for a new authority.
    const renewed = await handleEvent(
      update(renamed, { ...renamed, CaGeneration: "2" }),
      store,
    );
    expect(renewed.Data?.CaFingerprintSha256).not.toBe(
      created.Data?.CaFingerprintSha256,
    );
    expect(new X509Certificate(store.secret(CA_ARN).certificate).subject).toBe(
      "CN=COA entry CA (renamed)",
    );
  });

  test.each([
    ["JSON without the fields", JSON.stringify({ note: "edited by hand" })],
    [
      "a truncated certificate",
      JSON.stringify({
        certificate: "-----BEGIN CERTIFICATE-----\nMIIB",
        privateKey: "x",
      }),
    ],
    ["a JSON array", "[]"],
  ])(
    "a CA secret holding %s fails the deployment instead of minting a new CA",
    async (_name, value) => {
      for (const event of [
        create(),
        update({ ...PROPS, CertificateGeneration: "0" }),
        update({ ...PROPS, CaGeneration: "0" }),
      ]) {
        const store = new FakeStore();
        store.values.set(CA_ARN, value);
        await expect(handleEvent(event, store)).rejects.toThrow(
          /not a usable authority/,
        );
        expect(store.puts).toEqual([]);
        expect(store.values.get(CA_ARN)).toBe(value);
      }
    },
  );

  test("a key that does not belong to the stored certificate is damage, not an authority", async () => {
    const store = new FakeStore();
    await handleEvent(create(), store);
    const other = new FakeStore();
    await handleEvent(create(), other);
    store.values.set(
      CA_ARN,
      JSON.stringify({
        ...store.secret(CA_ARN),
        privateKey: other.secret(CA_ARN).privateKey,
      }),
    );
    await expect(
      handleEvent(update({ ...PROPS, CertificateGeneration: "0" }), store),
    ).rejects.toThrow(/does not belong/);
  });

  test("an authority that has gone missing on an update is an error, unless a new one was asked for", async () => {
    const store = new FakeStore();
    await handleEvent(create(), store);
    store.values.delete(CA_ARN);
    await expect(
      handleEvent(update({ ...PROPS, CertificateGeneration: "0" }), store),
    ).rejects.toThrow(/CA secret is empty/);
    expect(store.puts.filter((id) => id === CA_ARN)).toHaveLength(1); // only the original creation
    // The documented repair: empty secret + a changed caGeneration.
    const repaired = await handleEvent(
      update(PROPS, { ...PROPS, CaGeneration: "2" }),
      store,
    );
    expect(store.secret(CA_ARN).generation).toBe("2");
    expect(repaired.Data?.CaCertificatePem).toBe(
      store.secret(CA_ARN).certificate,
    );
  });
});

describe("explicit rotation of the authority", () => {
  test("a changed caGeneration issues a new authority and keeps the replaced one", async () => {
    const store = new FakeStore();
    const created = await handleEvent(create(), store);
    store.puts.length = 0;
    const rotated = await handleEvent(
      update(PROPS, { ...PROPS, CaGeneration: "2" }),
      store,
    );
    expect(store.puts).toEqual([CA_ARN, TLS_ARN]);
    expect(rotated.Data?.CaFingerprintSha256).not.toBe(
      created.Data?.CaFingerprintSha256,
    );
    expect(store.secret(CA_ARN).generation).toBe("2");
    expect(
      fingerprint(store.secret(CA_ARN).previous?.certificate as string),
    ).toBe(created.Data?.CaFingerprintSha256);
    const server = new X509Certificate(store.secret(TLS_ARN).certificate);
    expect(
      server.verify(
        new X509Certificate(store.secret(CA_ARN).certificate).publicKey,
      ),
    ).toBe(true);
  });

  test("a rollback after a caGeneration change restores the original authority, not a third one", async () => {
    const store = new FakeStore();
    const created = await handleEvent(create(), store);
    const bumped = { ...PROPS, CaGeneration: "2" };
    const rotated = await handleEvent(update(PROPS, bumped), store);
    // CloudFormation rolls back: an Update whose new properties are the old ones.
    const rolledBack = await handleEvent(update(bumped, PROPS), store);
    expect(rolledBack.Data?.CaFingerprintSha256).toBe(
      created.Data?.CaFingerprintSha256,
    );
    expect(rolledBack.Data?.CaCertificatePem).toBe(
      created.Data?.CaCertificatePem,
    );
    expect(store.secret(CA_ARN).generation).toBe("1");
    // The abandoned authority is kept as "previous", and the server certificate is under the restored one.
    expect(
      fingerprint(store.secret(CA_ARN).previous?.certificate as string),
    ).toBe(rotated.Data?.CaFingerprintSha256);
    const server = new X509Certificate(store.secret(TLS_ARN).certificate);
    expect(
      server.verify(
        new X509Certificate(created.Data?.CaCertificatePem).publicKey,
      ),
    ).toBe(true);
    // Rolling forward again returns to the second authority as well.
    const forward = await handleEvent(update(PROPS, bumped), store);
    expect(forward.Data?.CaFingerprintSha256).toBe(
      rotated.Data?.CaFingerprintSha256,
    );
  });
});

describe("validity", () => {
  const DAY = 86400 * 1000;

  test("a server certificate never outlives its authority", async () => {
    const store = new FakeStore();
    const issued = new Date("2026-11-27T12:00:00Z");
    const props = parseProperties({ ...PROPS, CaValidityDays: "400" });
    await ensureCertificates(props, {
      mayCreateFromEmpty: true,
      store,
      now: issued,
    });
    // 300 days later the authority has 100 days left; the request is for 397.
    const later = new Date(issued.getTime() + 300 * DAY);
    const data = await ensureCertificates(props, {
      mayCreateFromEmpty: false,
      store,
      now: later,
    });
    expect(Date.parse(data.ServerCertificateNotAfter)).toBeLessThanOrEqual(
      Date.parse(data.CaNotAfter),
    );
    expect(Date.parse(data.ServerCertificateNotAfter)).toBe(
      later.getTime() + 100 * DAY,
    );
  });

  test("an expired authority fails the deployment with the way out", async () => {
    const store = new FakeStore();
    const issued = new Date("2026-11-27T12:00:00Z");
    const props = parseProperties({ ...PROPS, CaValidityDays: "10" });
    await ensureCertificates(props, {
      mayCreateFromEmpty: true,
      store,
      now: issued,
    });
    store.puts.length = 0;
    await expect(
      ensureCertificates(props, {
        mayCreateFromEmpty: false,
        store,
        now: new Date(issued.getTime() + 11 * DAY),
      }),
    ).rejects.toThrow(/expired.*caGeneration/);
    expect(store.puts).toEqual([]);
  });
});

describe("additional certificates (the Launchpad console's)", () => {
  const WITH_LAUNCHPAD = { ...PROPS, AdditionalCertificates: [LAUNCHPAD] };

  test("the first deployment issues both certificates from one authority, each for its own address, into its own secret", async () => {
    const store = new FakeStore();
    const result = await handleEvent(create(WITH_LAUNCHPAD), store);

    const ca = new X509Certificate(store.secret(CA_ARN).certificate);
    const entry = new X509Certificate(store.secret(TLS_ARN).certificate);
    const launchpad = new X509Certificate(
      store.secret(LAUNCHPAD_ARN).certificate,
    );
    expect(store.puts).toEqual([CA_ARN, TLS_ARN, LAUNCHPAD_ARN]);
    expect(entry.verify(ca.publicKey)).toBe(true);
    expect(launchpad.verify(ca.publicKey)).toBe(true);
    expect(launchpad.ca).toBe(false);
    // Each certificate is valid for its own address and not for the other's.
    expect(launchpad.checkIP("203.0.113.20")).toBe("203.0.113.20");
    expect(launchpad.checkIP("203.0.113.10")).toBeUndefined();
    expect(entry.checkIP("203.0.113.10")).toBe("203.0.113.10");
    expect(entry.checkIP("203.0.113.20")).toBeUndefined();
    // Separate key pairs: the console's key is not the entry's.
    expect(
      launchpad.checkPrivateKey(
        createPrivateKey(store.secret(LAUNCHPAD_ARN).privateKey),
      ),
    ).toBe(true);
    expect(
      launchpad.checkPrivateKey(
        createPrivateKey(store.secret(TLS_ARN).privateKey),
      ),
    ).toBe(false);
    expect(Object.keys(store.secret(LAUNCHPAD_ARN)).sort()).toEqual([
      "certificate",
      "privateKey",
    ]);

    expect(result.Data?.LaunchpadCertificateFingerprintSha256).toBe(
      launchpad.fingerprint256,
    );
    expect(
      Date.parse(result.Data?.LaunchpadCertificateNotAfter),
    ).toBeGreaterThan(Date.now() + 396 * 86400 * 1000);
    expect(result.Data?.ServerCertificateFingerprintSha256).toBe(
      entry.fingerprint256,
    );
    const serialized = JSON.stringify(result);
    expect(serialized).not.toContain("PRIVATE KEY");
    expect(serialized.length).toBeLessThan(3000);
  });

  test("an update reissues both from the same authority", async () => {
    const store = new FakeStore();
    const first = await handleEvent(create(WITH_LAUNCHPAD), store);
    const second = await handleEvent(
      update(WITH_LAUNCHPAD, { ...WITH_LAUNCHPAD, CertificateGeneration: "2" }),
      store,
    );
    expect(second.Data?.CaFingerprintSha256).toBe(
      first.Data?.CaFingerprintSha256,
    );
    expect(second.Data?.LaunchpadCertificateFingerprintSha256).not.toBe(
      first.Data?.LaunchpadCertificateFingerprintSha256,
    );
    expect(second.Data?.ServerCertificateFingerprintSha256).not.toBe(
      first.Data?.ServerCertificateFingerprintSha256,
    );
    const ca = new X509Certificate(store.secret(CA_ARN).certificate);
    expect(
      new X509Certificate(store.secret(LAUNCHPAD_ARN).certificate).verify(
        ca.publicKey,
      ),
    ).toBe(true);
  });

  test("without any, nothing but the entry's certificate is written or reported", async () => {
    const store = new FakeStore();
    const result = await handleEvent(create(), store);
    expect(store.puts).toEqual([CA_ARN, TLS_ARN]);
    expect(Object.keys(result.Data ?? {}).sort()).toEqual([
      "CaCertificatePem",
      "CaFingerprintSha256",
      "CaNotAfter",
      "ServerCertificateFingerprintSha256",
      "ServerCertificateNotAfter",
    ]);
    expect(parseProperties(PROPS).additionalCertificates).toEqual([]);
  });

  test("an address no certificate can be issued for leaves every secret as it was", async () => {
    const store = new FakeStore();
    await handleEvent(create(WITH_LAUNCHPAD), store);
    const before = new Map(store.values);
    store.puts.length = 0;
    await expect(
      handleEvent(
        update(WITH_LAUNCHPAD, {
          ...WITH_LAUNCHPAD,
          AdditionalCertificates: [
            { ...LAUNCHPAD, IpAddresses: ["not-an-address"] },
          ],
        }),
        store,
      ),
    ).rejects.toThrow(/entry certificate provisioning failed/);
    expect(store.puts).toEqual([]);
    expect(store.values).toEqual(before);
  });

  test.each([
    [
      "not a list",
      { Name: "Launchpad" },
      /AdditionalCertificates must be a list/,
    ],
    ["an entry that is not an object", ["Launchpad"], /must be an object/],
    [
      "a name CloudFormation could not read back",
      [{ ...LAUNCHPAD, Name: "launch-pad" }],
      /Name must be a capitalized alphanumeric word/,
    ],
    [
      "the entry's own attribute prefix as name",
      [{ ...LAUNCHPAD, Name: "Server" }],
      /other than "Server"/,
    ],
    [
      "the same name twice",
      [LAUNCHPAD, { ...LAUNCHPAD, SecretArn: `${LAUNCHPAD_ARN}2` }],
      /Name is used twice/,
    ],
    ["no secret", [{ ...LAUNCHPAD, SecretArn: "" }], /SecretArn/],
    [
      "the entry's secret",
      [{ ...LAUNCHPAD, SecretArn: TLS_ARN }],
      /already used by another certificate/,
    ],
    [
      "the authority's secret",
      [{ ...LAUNCHPAD, SecretArn: CA_ARN }],
      /already used by another certificate/,
    ],
    [
      "no address",
      [{ ...LAUNCHPAD, IpAddresses: [] }],
      /must name at least one address/,
    ],
  ])("parseProperties refuses %s", (_what, additional, message) => {
    expect(() =>
      parseProperties({ ...PROPS, AdditionalCertificates: additional }),
    ).toThrow(message);
  });
});

describe("handler", () => {
  test("delete does nothing and keeps the physical id", async () => {
    const event = {
      ...base,
      RequestType: "Delete",
      PhysicalResourceId: "entry-certificates:x",
      ResourceProperties: PROPS,
    } as CloudFormationCustomResourceEvent;
    await expect(handler(event)).resolves.toEqual({
      PhysicalResourceId: "entry-certificates:x",
    });
  });

  test("invalid properties fail the deployment with the property named", async () => {
    await expect(
      handler(create({ ...PROPS, IpAddresses: [] })),
    ).rejects.toThrow(/IpAddresses or DnsNames/);
  });

  test.each([
    [{ ...PROPS, CaSecretArn: "" }, /CaSecretArn/],
    [{ ...PROPS, ServerValidityDays: "0" }, /ServerValidityDays/],
    [{ ...PROPS, CaValidityDays: "ten" }, /CaValidityDays/],
    [{ ...PROPS, IpAddresses: "203.0.113.10" }, /IpAddresses/],
  ])("parseProperties refuses %#", (props, message) => {
    expect(() => parseProperties(props as Record<string, unknown>)).toThrow(
      message,
    );
  });

  test("a failing secret write fails the deployment without echoing secret content", async () => {
    const store = new FakeStore();
    store.failOnPut = Object.assign(
      new Error(
        "User is not authorized to perform secretsmanager:PutSecretValue",
      ),
      {
        name: "AccessDeniedException",
      },
    );
    const failure = await handleEvent(create(), store).catch(
      (error: Error) => error,
    );
    expect(failure).toBeInstanceOf(Error);
    expect((failure as Error).message).toMatch(
      /^entry certificate provisioning failed: AccessDeniedException: /,
    );
    expect((failure as Error).message).not.toContain("PRIVATE KEY");
  });
});
