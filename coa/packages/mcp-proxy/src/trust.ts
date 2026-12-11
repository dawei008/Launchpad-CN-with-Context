// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Trusting a private certificate authority, explicitly.
 *
 * A deployment without a public domain serves HTTPS with a certificate from its
 * own CA. The user gives the proxy that CA's certificate file (`SCL_CA_FILE`); the
 * proxy then trusts it *in addition to* the public roots for its own requests to
 * the identity provider, and hands the same file to the bridge process. There is
 * no option that turns certificate verification off.
 */

import { readFileSync } from "node:fs";
import { request } from "node:https";
import { rootCertificates } from "node:tls";

let trustedCaPem: string | undefined;

/** Read and sanity-check a CA certificate file (PEM). Throws with a message that names the file. */
export function loadCaFile(path: string): string {
  let pem: string;
  try {
    pem = readFileSync(path, "utf-8");
  } catch (err) {
    throw new Error(
      `SCL_CA_FILE: cannot read ${path}: ${err instanceof Error ? err.message : String(err)}`,
    );
  }
  if (!/-----BEGIN CERTIFICATE-----[\s\S]+?-----END CERTIFICATE-----/.test(pem)) {
    throw new Error(`SCL_CA_FILE: ${path} does not contain a PEM certificate`);
  }
  if (/PRIVATE KEY-----/.test(pem)) {
    throw new Error(`SCL_CA_FILE: ${path} contains a private key; it must hold the CA certificate only`);
  }
  return pem;
}

/** Trust `pem` (in addition to the public roots) for this process's requests; `undefined` restores the default. */
export function setTrustedCa(pem: string | undefined): void {
  trustedCaPem = pem;
}

/** The extra CA currently trusted, if any. */
export function trustedCa(): string | undefined {
  return trustedCaPem;
}

/**
 * TLS options for a request of this process's own: verification on, and the extra CA in addition to the public
 * roots when one is trusted. `rejectUnauthorized` is written out so that NODE_TLS_REJECT_UNAUTHORIZED=0 in the
 * environment cannot turn verification off for the request.
 */
export function caOptions(): { rejectUnauthorized: true; ca?: string[] } {
  return trustedCaPem === undefined
    ? { rejectUnauthorized: true }
    : { rejectUnauthorized: true, ca: [...rootCertificates, trustedCaPem] };
}

/**
 * Remove NODE_TLS_REJECT_UNAUTHORIZED from this process's environment. Set to 0 it turns certificate verification
 * off for every TLS connection that does not say otherwise, the global `fetch` of the sign-in requests included.
 * Node reads it at each connection, so after this nothing here connects without verifying. Returns whether it was
 * set.
 */
export function ignoreTlsSwitch(env: NodeJS.ProcessEnv = process.env): boolean {
  if (env.NODE_TLS_REJECT_UNAUTHORIZED === undefined) return false;
  delete env.NODE_TLS_REJECT_UNAUTHORIZED;
  return true;
}

/** The subset of the Fetch API's request options the proxy uses. */
export interface HttpInit {
  method?: string;
  headers?: Record<string, string>;
  body?: URLSearchParams | string;
  signal?: AbortSignal;
}

/** The subset of the Fetch API's `Response` the proxy uses. */
export interface HttpResponse {
  ok: boolean;
  status: number;
  json(): Promise<unknown>;
  text(): Promise<string>;
}

const RESPONSE_LIMIT_BYTES = 1024 * 1024;
const REQUEST_TIMEOUT_MS = 30_000;

function requestWithCa(url: URL, ca: string, init: HttpInit): Promise<HttpResponse> {
  const body = init.body === undefined ? undefined : init.body.toString();
  return new Promise((resolve, reject) => {
    const req = request(
      url,
      {
        method: init.method ?? "GET",
        headers: {
          ...init.headers,
          ...(body === undefined ? {} : { "Content-Length": Buffer.byteLength(body).toString() }),
        },
        // Public roots plus the given CA, verified whatever NODE_TLS_REJECT_UNAUTHORIZED says.
        ca: [...rootCertificates, ca],
        rejectUnauthorized: true,
        timeout: REQUEST_TIMEOUT_MS,
        ...(init.signal === undefined ? {} : { signal: init.signal }),
      },
      (res) => {
        const chunks: Buffer[] = [];
        let size = 0;
        res.on("data", (chunk: Buffer) => {
          size += chunk.length;
          if (size > RESPONSE_LIMIT_BYTES) {
            req.destroy(new Error("response too large"));
            return;
          }
          chunks.push(chunk);
        });
        res.on("end", () => {
          const text = Buffer.concat(chunks).toString("utf-8");
          const status = res.statusCode ?? 0;
          resolve({
            ok: status >= 200 && status < 300,
            status,
            json: async () => JSON.parse(text) as unknown,
            text: async () => text,
          });
        });
        res.on("error", reject);
      },
    );
    req.on("timeout", () => req.destroy(new Error("request timed out")));
    req.on("error", reject);
    if (body !== undefined) req.write(body);
    req.end();
  });
}

/**
 * `fetch`, except that with an extra CA configured an `https:` request is made
 * with that CA trusted as well. Without one, this is exactly the global `fetch`
 * with the arguments given.
 */
export function http(url: string, init?: HttpInit): Promise<HttpResponse> {
  const ca = trustedCaPem;
  if (ca !== undefined) {
    const parsed = new URL(url);
    if (parsed.protocol === "https:") return requestWithCa(parsed, ca, init ?? {});
  }
  return init === undefined ? fetch(url) : fetch(url, init);
}
