// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Connecting through an entry whose certificate comes from a private CA: the login
 * requests must succeed when the user supplies the CA file, and must keep failing
 * when they do not. Certificates are generated at test time (nothing is committed),
 * with the same issuer code the deployment uses.
 */

import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createServer, Server } from "node:https";
import { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";

import {
  createCertificateAuthority,
  issueServerCertificate,
} from "../../../infra/lib/constructs/cn/entry/lambda/x509";

const DIR = mkdtempSync(join(tmpdir(), "coa-mcp-proxy-trust-"));
process.env.SCL_CACHE_DIR = join(DIR, "cache");

const { caOptions, http, ignoreTlsSwitch, loadCaFile, setTrustedCa, trustedCa } = await import("../src/trust.js");
const { discoverEndpoints, refreshToken, loadCache } = await import("../src/auth.js");
const { buildProxyArgs } = await import("../src/index.js");
const { resolveConfig } = await import("../src/config.js");

const ca = createCertificateAuthority({ commonName: "COA entry test CA", validityDays: 2 });
const leaf = issueServerCertificate({
  caCertificatePem: ca.certificatePem,
  caPrivateKeyPem: ca.privateKeyPem,
  ipAddresses: ["127.0.0.1"],
  validityDays: 1,
});
const otherCa = createCertificateAuthority({ commonName: "Some other CA", validityDays: 2 });
const CA_FILE = join(DIR, "coa-entry-ca.pem");
writeFileSync(CA_FILE, ca.certificatePem);

/** A stand-in for the entry: identity provider discovery and token endpoint behind the private-CA certificate. */
let entry: Server;
let origin: string;
const received: Array<{ method: string; url: string; headers: Record<string, unknown>; body: string }> = [];

beforeAll(async () => {
  entry = createServer({ cert: leaf.certificatePem, key: leaf.privateKeyPem }, (req, res) => {
    let body = "";
    req.on("data", (chunk) => (body += chunk));
    req.on("end", () => {
      received.push({ method: req.method ?? "", url: req.url ?? "", headers: req.headers, body });
      const issuer = `${origin}/idp/realms/coa`;
      if (req.url === "/idp/realms/coa/.well-known/openid-configuration") {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(
          JSON.stringify({
            issuer,
            authorization_endpoint: `${issuer}/protocol/openid-connect/auth`,
            token_endpoint: `${issuer}/protocol/openid-connect/token`,
          }),
        );
      } else if (req.url === "/idp/realms/coa/protocol/openid-connect/token") {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ access_token: "access", id_token: "fresh.id.token", refresh_token: "next" }));
      } else if (req.url === "/big") {
        res.writeHead(200);
        res.end("x".repeat(2 * 1024 * 1024));
      } else {
        res.writeHead(404, { "Content-Type": "text/plain" });
        res.end("nope");
      }
    });
  });
  await new Promise<void>((resolve) => entry.listen(0, "127.0.0.1", resolve));
  origin = `https://127.0.0.1:${(entry.address() as AddressInfo).port}`;
});

afterAll(async () => {
  await new Promise((resolve) => entry.close(resolve));
  rmSync(DIR, { recursive: true, force: true });
});

afterEach(() => {
  setTrustedCa(undefined);
  received.length = 0;
  delete process.env.SCL_CA_FILE;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("loadCaFile", () => {
  it("returns the certificate text of a CA file", () => {
    expect(loadCaFile(CA_FILE)).toBe(ca.certificatePem);
  });

  it("names the file when it cannot be read", () => {
    expect(() => loadCaFile(join(DIR, "missing.pem"))).toThrow(/SCL_CA_FILE: cannot read .*missing\.pem/);
  });

  it("refuses a file that is not a certificate", () => {
    const path = join(DIR, "not-a-cert.pem");
    writeFileSync(path, "hello");
    expect(() => loadCaFile(path)).toThrow(/does not contain a PEM certificate/);
  });

  it("refuses a file that holds a private key", () => {
    const path = join(DIR, "with-key.pem");
    writeFileSync(path, ca.certificatePem + ca.privateKeyPem);
    expect(() => loadCaFile(path)).toThrow(/contains a private key/);
  });
});

describe("http without an extra CA", () => {
  it("is the global fetch with exactly the arguments given", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200 });
    vi.stubGlobal("fetch", fetchMock);
    await http("https://idp.example/x");
    const init = { method: "POST", headers: { a: "b" }, body: new URLSearchParams({ k: "v" }) };
    await http("https://idp.example/y", init);
    expect(fetchMock.mock.calls).toEqual([["https://idp.example/x"], ["https://idp.example/y", init]]);
    expect(trustedCa()).toBeUndefined();
  });

  it("does not trust the private-CA server", async () => {
    await expect(http(`${origin}/idp/realms/coa/.well-known/openid-configuration`)).rejects.toThrow();
    expect(received).toHaveLength(0);
  });
});

// Set to 0 it turns verification off for every TLS connection that does not say otherwise.
describe("NODE_TLS_REJECT_UNAUTHORIZED=0", () => {
  const withSwitch = async (body: () => Promise<void>) => {
    const saved = process.env.NODE_TLS_REJECT_UNAUTHORIZED;
    vi.spyOn(process, "emitWarning").mockImplementation(() => undefined);
    process.env.NODE_TLS_REJECT_UNAUTHORIZED = "0";
    try {
      await body();
    } finally {
      if (saved === undefined) delete process.env.NODE_TLS_REJECT_UNAUTHORIZED;
      else process.env.NODE_TLS_REJECT_UNAUTHORIZED = saved;
    }
  };

  it("is removed at start, after which the sign-in requests without a CA file verify again", async () => {
    await withSwitch(async () => {
      expect(ignoreTlsSwitch()).toBe(true);
      expect(process.env.NODE_TLS_REJECT_UNAUTHORIZED).toBeUndefined();
      await expect(http(`${origin}/idp/realms/coa/.well-known/openid-configuration`)).rejects.toThrow();
      expect(received).toHaveLength(0);
    });
    expect(ignoreTlsSwitch({})).toBe(false);
  });

  it("does not switch verification off for the sign-in requests with a CA file: another CA's server is refused", async () => {
    await withSwitch(async () => {
      setTrustedCa(otherCa.certificatePem);
      await expect(http(`${origin}/idp/realms/coa/.well-known/openid-configuration`)).rejects.toThrow();
      expect(received).toHaveLength(0);
    });
  });

  it("is overruled in the options of every request the proxy makes itself", () => {
    expect(caOptions()).toEqual({ rejectUnauthorized: true });
    setTrustedCa(ca.certificatePem);
    expect(caOptions().rejectUnauthorized).toBe(true);
    expect(caOptions().ca).toContain(ca.certificatePem);
  });
});

describe("http with the CA file", () => {
  it("reaches the server and reads JSON", async () => {
    setTrustedCa(loadCaFile(CA_FILE));
    const resp = await http(`${origin}/idp/realms/coa/.well-known/openid-configuration`);
    expect(resp.ok).toBe(true);
    expect(resp.status).toBe(200);
    expect(await resp.json()).toMatchObject({ issuer: `${origin}/idp/realms/coa` });
  });

  it("sends form bodies with their length and headers", async () => {
    setTrustedCa(ca.certificatePem);
    const resp = await http(`${origin}/idp/realms/coa/protocol/openid-connect/token`, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({ grant_type: "refresh_token", client_id: "coa-web" }),
    });
    expect(resp.ok).toBe(true);
    expect(received[0]).toMatchObject({
      method: "POST",
      body: "grant_type=refresh_token&client_id=coa-web",
      headers: { "content-type": "application/x-www-form-urlencoded", "content-length": "42" },
    });
  });

  it("reports non-2xx answers as not ok, with the body available as text", async () => {
    setTrustedCa(ca.certificatePem);
    const resp = await http(`${origin}/missing`);
    expect(resp.ok).toBe(false);
    expect(resp.status).toBe(404);
    expect(await resp.text()).toBe("nope");
  });

  it("still verifies: a server signed by a different CA is refused", async () => {
    setTrustedCa(otherCa.certificatePem);
    await expect(http(`${origin}/idp/realms/coa/.well-known/openid-configuration`)).rejects.toThrow(
      /certificate|self.signed|issuer/i,
    );
    expect(received).toHaveLength(0);
  });

  it("still verifies the name: the certificate is for 127.0.0.1, not for localhost", async () => {
    setTrustedCa(ca.certificatePem);
    const viaName = origin.replace("127.0.0.1", "localhost");
    await expect(http(`${viaName}/idp/realms/coa/.well-known/openid-configuration`)).rejects.toThrow();
  });

  it("refuses an oversized response", async () => {
    setTrustedCa(ca.certificatePem);
    await expect(http(`${origin}/big`)).rejects.toThrow(/too large/);
  });

  it("leaves plain http URLs (the loopback callback, never the entry) to fetch", async () => {
    setTrustedCa(ca.certificatePem);
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200 });
    vi.stubGlobal("fetch", fetchMock);
    await http("http://localhost:9876/x");
    expect(fetchMock).toHaveBeenCalledWith("http://localhost:9876/x");
  });
});

describe("the login flow through an entry with a private CA", () => {
  it("discovery and token refresh succeed once the CA file is trusted", async () => {
    setTrustedCa(loadCaFile(CA_FILE));
    const issuer = `${origin}/idp/realms/coa`;
    const endpoints = await discoverEndpoints(issuer);
    expect(endpoints.token_endpoint).toBe(`${issuer}/protocol/openid-connect/token`);

    const token = await refreshToken("coa-web", issuer, "cached-refresh-token");
    expect(token).toBe("fresh.id.token");
    expect(loadCache()).toMatchObject({ id_token: "fresh.id.token", refresh_token: "next" });
    const tokenCall = received.find((call) => call.url.endsWith("/token"));
    expect(tokenCall?.body).toBe("grant_type=refresh_token&client_id=coa-web&refresh_token=cached-refresh-token");
  });

  it("without the CA file the refresh fails closed (falls back to a new login) instead of trusting blindly", async () => {
    const stderr = vi.spyOn(process.stderr, "write").mockImplementation(() => true);
    const token = await refreshToken("coa-web", `${origin}/idp/realms/coa`, "cached-refresh-token");
    expect(token).toBeNull();
    expect(received).toHaveLength(0);
    expect(stderr).toHaveBeenCalledWith(expect.stringContaining("Token refresh failed"));
  });
});

describe("a CA file can never switch verification off", () => {
  it.each(["off", "false", "0", "no", "OFF", "False"])(
    "SCL_CA_FILE=%s is a file of that name, read as a certificate file and nothing else",
    async (name) => {
      Object.assign(process.env, {
        SCL_CLIENT_ID: "coa-web",
        SCL_ISSUER: "https://203.0.113.10:8443/idp/realms/coa",
        SCL_RUNTIME_URL: "https://203.0.113.10:8443/agentcore/mcp/",
        SCL_CA_FILE: name,
      });
      try {
        const { caFile } = await resolveConfig();
        expect(caFile).toBe(join(process.cwd(), name));
        // No such file here: the word is a file name that cannot be read, never a switch.
        expect(() => loadCaFile(caFile as string)).toThrow(new RegExp(`cannot read .*${name}`));
      } finally {
        for (const key of ["SCL_CLIENT_ID", "SCL_ISSUER", "SCL_RUNTIME_URL", "SCL_CA_FILE"]) delete process.env[key];
      }
    },
  );

  it("the bridge gets no certificate option at all: it speaks plain HTTP to the forwarder on the loopback address", () => {
    const args = buildProxyArgs("http://127.0.0.1:41234/");
    for (const word of ["--verify-ssl", "--no-verify-ssl", "false", CA_FILE]) expect(args).not.toContain(word);
  });
});

describe("configuration", () => {
  const ENV = { SCL_CLIENT_ID: "coa-web", SCL_ISSUER: "https://203.0.113.10:8443/idp/realms/coa" };

  it("targets the entry from environment variables alone, with the CA file", async () => {
    Object.assign(process.env, ENV, {
      SCL_RUNTIME_URL: "https://203.0.113.10:8443/agentcore/mcp/",
      SCL_CA_FILE: CA_FILE,
    });
    try {
      expect(await resolveConfig()).toMatchObject({
        clientId: "coa-web",
        issuer: "https://203.0.113.10:8443/idp/realms/coa",
        runtimeUrl: "https://203.0.113.10:8443/agentcore/mcp/",
        caFile: CA_FILE,
      });
    } finally {
      for (const key of [...Object.keys(ENV), "SCL_RUNTIME_URL"]) delete process.env[key];
    }
  });

  it("has no caFile key when SCL_CA_FILE is not set", async () => {
    Object.assign(process.env, ENV, { SCL_RUNTIME_URL: "https://rt.example/mcp" });
    try {
      expect("caFile" in (await resolveConfig())).toBe(false);
    } finally {
      for (const key of [...Object.keys(ENV), "SCL_RUNTIME_URL"]) delete process.env[key];
    }
  });
});
