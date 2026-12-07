// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

// The transport of the generated control-plane client. Every request the client builds
// leaves through `dataFetch` (@auth), as every other data request does: to this origin
// only, with the console's session cookie as the one credential, the marker header, and
// no `Authorization` header whatever the client's signer wrote into the request.
//
// It is the client's whole request handler, not an option of the one it would pick itself:
// which handler that is depends on how the bundle was resolved (browser or Node), and this
// must hold either way.
import { dataFetch } from "@auth";

type QueryValue = string | string[] | null | undefined;

interface BuiltRequest {
  method: string;
  protocol: string;
  hostname: string;
  port?: number;
  path: string;
  query?: Record<string, QueryValue>;
  headers: Record<string, string>;
  body?: unknown;
}

/** RFC 3986 escaping, as the client's own handlers apply it to a query. */
function escapeUri(value: string): string {
  return encodeURIComponent(value).replace(
    /[!'()*]/g,
    (char) => `%${char.charCodeAt(0).toString(16).toUpperCase()}`,
  );
}

function queryString(query: Record<string, QueryValue> = {}): string {
  const parts: string[] = [];
  for (const key of Object.keys(query).sort()) {
    const value = query[key];
    const name = escapeUri(key);
    if (Array.isArray(value)) {
      for (const item of value) parts.push(`${name}=${escapeUri(item)}`);
    } else if (typeof value === "string") {
      parts.push(`${name}=${escapeUri(value)}`);
    } else if (value === null) {
      parts.push(name);
    }
  }
  return parts.join("&");
}

/** The address the client built, as one string. */
export function addressOf(request: BuiltRequest): string {
  const port = request.port ? `:${request.port}` : "";
  const query = queryString(request.query);
  return `${request.protocol}//${request.hostname}${port}${request.path}${query ? `?${query}` : ""}`;
}

/** The generated client's `requestHandler`. */
export function sessionRequestHandler() {
  return {
    metadata: { handlerProtocol: "http/1.1" },
    async handle(
      request: BuiltRequest,
      options: { abortSignal?: unknown } = {},
    ) {
      const bodiless = request.method === "GET" || request.method === "HEAD";
      // throws, before anything is sent, for an endpoint that is not this site
      const response = await dataFetch(addressOf(request), {
        method: request.method,
        headers: request.headers,
        body: bodiless ? undefined : (request.body as BodyInit | undefined),
        signal: options.abortSignal as AbortSignal | undefined,
      });
      const headers: Record<string, string> = {};
      response.headers.forEach((value, name) => {
        headers[name] = value;
      });
      return {
        response: {
          statusCode: response.status,
          reason: response.statusText,
          headers,
          body: new Uint8Array(await response.arrayBuffer()),
        },
      };
    },
    updateHttpClientConfig(): void {},
    httpHandlerConfigs(): Record<string, never> {
      return {};
    },
    destroy(): void {},
  };
}
