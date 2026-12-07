// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { RUNTIME_CONFIG_FILENAME } from "@coa/shared";
import { Spinner } from "@cloudscape-design/components";
import React, {
  createContext,
  PropsWithChildren,
  useEffect,
  useState,
} from "react";
import { useAppI18n } from "../../i18n/LocaleProvider";
import { resolveRuntimeEndpoints } from "../../utils/runtime-endpoints";

export interface RuntimeContext {
  readonly region: string;
  /** The identity provider's issuer and COA's public client id. Shown on the MCP page for
   *  people who set up an MCP client of their own; these pages sign in nowhere with them. */
  readonly authority: string;
  readonly clientId: string;
  /** COA's API, on this origin (given as a path, made absolute here). */
  readonly apiEndpoint?: string;
  /** Where Playground questions are posted, on this origin (given as a path). */
  readonly agentCoreEndpoint?: string;
  /** MCP Server AgentCore Runtime ARN: the MCP page shows the endpoint built from it. */
  readonly mcpRuntimeArn?: string;
  /** The MCP endpoint to show: the address of COA's entry itself. Never requested here. */
  readonly mcpEndpoint?: string;
  /** The entry's CA certificate, on this origin (given as a path). */
  readonly entryCaCertificateUrl?: string;
  /** Monorepo version (from VERSION), rendered as a badge in the UI. */
  readonly version?: string;
  /** True only when the deployment turns on graph sources; absent means off. */
  readonly graphSourcesEnabled?: boolean;
}

export const RuntimeConfigContext = createContext<RuntimeContext | undefined>(
  undefined,
);

/**
 * Loads `/runtime-config.json` at mount and provides it via {@link RuntimeConfigContext}.
 *
 * Required fields: `region`, `authority`, `clientId`.
 *
 * Renders an error message if the config is missing or invalid.
 */
export const RuntimeContextProvider: React.FC<PropsWithChildren> = ({
  children,
}) => {
  const { t } = useAppI18n();
  const [runtimeContext, setRuntimeContext] = useState<
    RuntimeContext | undefined
  >();
  const [error, setError] = useState<string | undefined>();

  useEffect(() => {
    fetch(`/${RUNTIME_CONFIG_FILENAME}`)
      .then((response) => {
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.json();
      })
      .then((config: Record<string, string>) => {
        if (!config.region || !config.authority || !config.clientId) {
          setError(
            t("runtime-config.json must have region, authority, and clientId."),
          );
          return;
        }
        setRuntimeContext(
          // Same-origin paths become absolute here, once, so every consumer keeps
          // receiving absolute URLs; an endpoint that is not one is dropped.
          resolveRuntimeEndpoints(
            config,
            window.location.origin,
          ) as unknown as RuntimeContext,
        );
      })
      .catch(() => setError(t("No runtime-config.json detected")));
  }, [t]);

  if (error) {
    return <div style={{ padding: "2rem", color: "var(--lp-err)" }}>{error}</div>;
  }

  return runtimeContext ? (
    <RuntimeConfigContext.Provider value={runtimeContext}>
      {children}
    </RuntimeConfigContext.Provider>
  ) : (
    <Spinner />
  );
};
