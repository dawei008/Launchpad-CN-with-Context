// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React, {
  createContext,
  PropsWithChildren,
  useContext,
  useMemo,
  useRef,
} from "react";
import { RuntimeConfigContext } from "../RuntimeContext";
import { dataFetch } from "@auth";
import { fetchDownloadReference } from "../../utils/download-reference";
import { isRefusalBoilerplate, REFUSAL_SENTENCE } from "../../utils/errors";
import { useAppI18n } from "../../i18n/LocaleProvider";

export interface ApiClient {
  get: <T>(path: string) => Promise<T>;
  post: <T>(path: string, body: unknown) => Promise<T>;
  put: <T>(path: string, body: unknown) => Promise<T>;
  del: <T>(path: string) => Promise<T>;
  /** Fetch a non-JSON `text/*` response body as a raw string (e.g. an
   *  ontology exported as `text/turtle` from `/download`). Optional so the
   *  many JSON-only mock clients in tests stay valid. */
  getText?: (path: string) => Promise<string>;
  /** Redeem a download reference (`/files/<ticket>`, see
   *  utils/download-reference) on the page's own origin. Optional for the
   *  same reason as `getText`. */
  fetchDownload?: (reference: string) => Promise<Response>;
}

/** Structured API error with status code and optional server-provided details. */
export class ApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly code: string,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

const ApiClientContext = createContext<ApiClient | undefined>(undefined);

export const useApiClient = (): ApiClient => {
  const ctx = useContext(ApiClientContext);
  if (!ctx)
    throw new Error("useApiClient must be used within ApiClientProvider");
  return ctx;
};

export const ApiClientProvider: React.FC<PropsWithChildren> = ({
  children,
}) => {
  const runtimeContext = useContext(RuntimeConfigContext);
  // The client outlives a language switch: it reads the sentence when it needs it.
  const { t } = useAppI18n();
  const refusal = useRef(() => t(REFUSAL_SENTENCE));
  refusal.current = () => t(REFUSAL_SENTENCE);

  const client = useMemo<ApiClient | undefined>(() => {
    if (!runtimeContext?.apiEndpoint) return undefined;
    const baseUrl = runtimeContext.apiEndpoint.replace(/\/$/, "");

    const request = async <T,>(
      method: string,
      path: string,
      body?: unknown,
    ): Promise<T> => {
      // No credential here: the console's session authorizes the request (@auth).
      const headers: Record<string, string> = {};
      if (body) {
        headers["Content-Type"] = "application/json";
      }
      const res = await dataFetch(`${baseUrl}${path}`, {
        method,
        headers,
        body: body ? JSON.stringify(body) : undefined,
      });
      if (!res.ok) {
        const text = await res.text().catch(() => "");
        const rawFallback = `API ${method} ${path} failed (${res.status}): ${text}`;
        // Undefined until the body supplies them, so the 403 default below
        // applies when the server said nothing.
        let code: string | undefined;
        let message: string | undefined;

        try {
          const parsed = JSON.parse(text);
          code = parsed.code ?? code;
          // Smithy-modeled errors carry `message`; FastAPI uses `detail`. A
          // non-string `detail` keeps the fallback.
          const detail =
            typeof parsed.detail === "string" ? parsed.detail : undefined;
          message = parsed.message ?? detail;
          // Fold string entries of a structured `errors` array (e.g. OSI
          // import parse errors) into the message.
          if (Array.isArray(parsed.errors)) {
            const details = parsed.errors.filter(
              (e: unknown): e is string => typeof e === "string",
            );
            if (details.length > 0) {
              message = `${message ?? rawFallback}: ${details.join("; ")}`;
            }
          }
        } catch {
          // not JSON, use defaults
        }

        if (res.status === 403) {
          // A refusal that says no more than "refused" is told in the reader's
          // language, with what to do next (utils/errors).
          throw new ApiError(
            403,
            code ?? "FORBIDDEN",
            isRefusalBoilerplate(message) ? refusal.current() : message!,
          );
        }

        throw new ApiError(
          res.status,
          code ?? "UNKNOWN_ERROR",
          message ?? rawFallback,
        );
      }
      if (res.status === 204 || res.headers.get("content-length") === "0") {
        return undefined as T;
      }
      return res.json();
    };

    return {
      get: <T,>(path: string) => request<T>("GET", path),
      post: <T,>(path: string, body: unknown) => request<T>("POST", path, body),
      put: <T,>(path: string, body: unknown) => request<T>("PUT", path, body),
      del: <T,>(path: string) => request<T>("DELETE", path),
      fetchDownload: (reference: string) => fetchDownloadReference(reference),
      getText: async (path: string): Promise<string> => {
        const res = await dataFetch(`${baseUrl}${path}`, { method: "GET" });
        if (!res.ok) {
          const text = await res.text().catch(() => "");
          let code = "UNKNOWN_ERROR";
          let message = `API GET ${path} failed (${res.status}): ${text}`;
          try {
            const parsed = JSON.parse(text);
            code = parsed.code ?? code;
            // Same two envelopes as `request`; see the comment there.
            const detail =
              typeof parsed.detail === "string" ? parsed.detail : undefined;
            message = parsed.message ?? detail ?? message;
          } catch {
            // not JSON, use defaults
          }
          throw new ApiError(res.status, code, message);
        }
        return res.text();
      },
    };
  }, [runtimeContext]);

  return (
    <ApiClientContext.Provider value={client}>
      {children}
    </ApiClientContext.Provider>
  );
};
