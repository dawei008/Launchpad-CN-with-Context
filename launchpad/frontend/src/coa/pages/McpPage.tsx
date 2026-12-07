// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/**
 * MCP page (route /mcp): how to connect an MCP client to this deployment's MCP
 * server through packages/mcp-proxy, which signs in with a browser PKCE login and
 * discovers the runtime ARN, client id and issuer from SSM. When mcpRuntimeArn is
 * absent the page shows the same "not configured" guidance as the Playground.
 */
import React, { useContext, useState } from "react";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import ContentLayout from "@cloudscape-design/components/content-layout";
import ExpandableSection from "@cloudscape-design/components/expandable-section";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import Tabs from "@cloudscape-design/components/tabs";
import { RuntimeConfigContext, useCurrentNamespace } from "@components";
import { buildMcpEndpoint } from "@utils/build-mcp-endpoint";
import type { AppMessage } from "../i18n/appMessages";
import { useAppI18n } from "../i18n/LocaleProvider";
import { buildProxyEnv } from "./mcp-proxy-env";
import {
  PROXY_BUILD_COMMAND,
  PROXY_CHECKSUM_SCOPE,
  PROXY_REPO_BUILD_COMMAND,
} from "./mcp-proxy-build";

/**
 * Tools exposed by the MCP server: a manual copy of the @mcp.tool() functions in
 * packages/mcp-server/src/coa_mcp/server.py, to be updated with them.
 */
const MCP_TOOLS: readonly { name: string; description: AppMessage }[] = [
  {
    name: "list_metrics",
    description: "List governed metric definitions in the namespace.",
  },
  {
    name: "describe_schema",
    description:
      "Describe available ontology classes, properties, and data source tables.",
  },
  {
    name: "query",
    description: "End-to-end natural language query with tiered resolution.",
  },
  {
    name: "translate_sparql",
    description:
      "Translate a natural language query to SPARQL using the published ontology.",
  },
  {
    name: "rag_retrieval",
    description:
      "Retrieve semantically similar document chunks from the knowledge base.",
  },
  {
    name: "graph_traversal",
    description:
      "Traverse the semantic graph for entity relationships and context.",
  },
];

/** The SSM prefix this deployment publishes MCP config under. The proxy reads
 * `${prefix}/mcp-client-id`, `${prefix}/issuer`, and `${prefix}/mcp/runtime-arn`
 * (see packages/mcp-proxy/src/config.ts); default aligns with the proxy's own
 * default so a reader who leaves it unset still resolves. */
const SSM_RESOURCE_PREFIX = "coa";

/** A labelled, copy-enabled code block. Mirrors ChatBubble's CodeBlock styling
 * (Box variant="code" + .coa-code-block) plus a copy button, so code surfaces
 * look the same across the console. */
function CopyableCode({
  code,
  ariaLabel,
}: {
  code: string;
  ariaLabel: string;
}) {
  const [copied, setCopied] = useState(false);
  const handleCopy = () => {
    navigator.clipboard.writeText(code).catch(() => {
      // Silently ignore denied clipboard access — the code is still visible.
    });
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };
  return (
    <div style={{ position: "relative" }}>
      <div style={{ position: "absolute", top: 4, right: 4, zIndex: 1 }}>
        <Button
          iconName={copied ? "status-positive" : "copy"}
          variant="icon"
          ariaLabel={ariaLabel}
          onClick={handleCopy}
        />
      </div>
      <Box variant="code">
        <pre className="coa-code-block">{code}</pre>
      </Box>
    </div>
  );
}

/**
 * The proxy command every client runs. The proxy is not published, so it runs
 * from a checkout. AWS_PROFILE is deliberately unset: the proxy uses the default
 * credential chain, and a placeholder profile breaks default credentials.
 */
const PROXY_COMMAND = "node";
const PROXY_ARGS = ["/absolute/path/to/mcp-proxy/dist/index.js"];

/**
 * The proxy source bundle, packed by COA's `packages/mcp-proxy` build
 * (`scripts/pack-source.mjs`) and served by COA's entry as a public file; the
 * console's host forwards `/downloads/` there. Public files are not gated by
 * the console sign-in, which is fine: the bundle is source only, with no secrets.
 * The `.sha256` sidecar comes from the same origin, so it proves integrity, not
 * who published it.
 */
const PROXY_SRC_ZIP = "/downloads/coa-mcp-proxy-src.zip";
const PROXY_SRC_SHA = "/downloads/coa-mcp-proxy-src.zip.sha256";

/**
 * Shows the published SHA-256 of the source bundle, fetched at runtime from its
 * `.sha256` sidecar so it is always correct for the deployed artifact and never
 * hardcoded (which would silently go stale). A copy button lets the user paste
 * it into `sha256sum -c`. Degrades quietly if the sidecar is absent.
 */
function BundleChecksum() {
  const { t } = useAppI18n();
  const [sha, setSha] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  React.useEffect(() => {
    let cancelled = false;
    fetch(PROXY_SRC_SHA)
      .then((r) => (r.ok ? r.text() : Promise.reject(new Error("no sha"))))
      .then((text) => {
        if (cancelled) return;
        // Sidecar format: "<hex>  <filename>"; keep just the hex digest.
        const digest = text.trim().split(/\s+/)[0] ?? "";
        // A missing sidecar is served as the SPA index.html with HTTP 200
        // (not a 404), so r.ok is not enough: reject anything that is not a
        // real 64-char hex SHA-256 rather than rendering "<!DOCTYPE" as the sum.
        if (!/^[0-9a-f]{64}$/i.test(digest)) {
          setFailed(true);
          return;
        }
        setSha(digest);
      })
      .catch(() => {
        if (!cancelled) setFailed(true);
      });
    return () => {
      cancelled = true;
    };
  }, []);
  if (failed || !sha) return null;
  return (
    <SpaceBetween size="xxs">
      <Box variant="awsui-key-label">{t("SHA-256 (verify your download)")}</Box>
      <CopyableCode
        code={sha}
        ariaLabel={t("Copy the bundle SHA-256 checksum")}
      />
    </SpaceBetween>
  );
}

/** Build the mcp.json-style block Kiro / Claude Desktop / Cursor all share. */
function buildJsonConfig(env: Record<string, string>): string {
  return JSON.stringify(
    {
      mcpServers: {
        coa: {
          command: PROXY_COMMAND,
          args: PROXY_ARGS,
          env,
          autoApprove: MCP_TOOLS.map((t) => t.name),
        },
      },
    },
    null,
    2,
  );
}

/** Claude Code adds servers via a CLI command rather than an edited file. */
function buildClaudeCodeCommand(env: Record<string, string>): string {
  const assignments = Object.entries(env)
    .map(([name, value]) => `${name}=${value}`)
    .join(" ");
  return `claude mcp add coa -- \\
  env ${assignments} \\
  ${PROXY_COMMAND} ${PROXY_ARGS[0]}`;
}

export const McpPage: React.FC = () => {
  const { t, rich } = useAppI18n();
  const runtimeContext = useContext(RuntimeConfigContext);
  const { namespaceId, current } = useCurrentNamespace();
  const endpoint = buildMcpEndpoint(runtimeContext);

  if (!endpoint) {
    return (
      <ContentLayout header={<Header variant="h1">{t("MCP Server")}</Header>}>
        <Container>
          <StatusIndicator type="warning">
            {t(
              "MCP endpoint not configured. Deploy the MCP stack and ensure mcpRuntimeArn is present in runtime-config.json.",
            )}
          </StatusIndicator>
        </Container>
      </ContentLayout>
    );
  }

  // A deployment reached through a self-built entry names its MCP URL in
  // runtime-config.json; the proxy is then configured with addresses and a CA
  // file instead of AWS credentials and SSM discovery.
  const viaEntry = Boolean(runtimeContext!.mcpEndpoint);
  const caCertificateUrl = runtimeContext!.entryCaCertificateUrl;
  const proxyEnv = buildProxyEnv(runtimeContext!, SSM_RESOURCE_PREFIX);
  const jsonConfig = buildJsonConfig(proxyEnv);
  const claudeCodeCmd = buildClaudeCodeCommand(proxyEnv);

  // The id the agent needs to scope every tool call. The header shows the name;
  // the id lives only in the switcher (hidden on narrow screens), so surface it
  // here where setup happens.
  const hasNamespace = namespaceId !== "";
  const nsLabel = current?.name
    ? `${current.name} (${namespaceId})`
    : namespaceId;
  const verifyPrompt = hasNamespace
    ? t("Using namespace {namespaceId}, list the metrics you can see.", {
        namespaceId,
      })
    : t(
        "List the metrics you can see. (Open a namespace first so the agent has an id to scope to.)",
      );

  const addClientDescription: AppMessage = !viaEntry
    ? "Pick your client, point command at your built proxy path, and paste. Region and SSM prefix are pre-filled for this deployment; everything else is auto-discovered."
    : caCertificateUrl
      ? "Pick your client, point command at your built proxy path, and paste. The addresses are pre-filled for this deployment; set SCL_CA_FILE to where you saved the CA certificate."
      : "Pick your client, point command at your built proxy path, and paste. The addresses are pre-filled for this deployment.";

  const code = (text: string) => <Box variant="code">{text}</Box>;
  const source = <strong>{t("source")}</strong>;

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          description={t(
            "Connect an MCP client (Kiro, Claude Code, Claude Desktop, Cursor, or any streamable-http client) to this deployment's Model Context Protocol server.",
          )}
        >
          {t("MCP Server")}
        </Header>
      }
    >
      <SpaceBetween size="l">
        <Box variant="p">
          {t(
            "Each request is signed in with your own browser login at the identity source (OpenID Connect with PKCE). The bundled proxy opens a browser the first time, then keeps you signed in for 30 days — no passwords stored, and your access and the audit log reflect you, not a shared account.",
          )}
        </Box>

        <ExpandableSection
          variant="container"
          headerText={t("1. Before you start")}
          headerDescription={t(
            "One-time prerequisites. Download the proxy source below (no repo access needed) and build it, or build it from a repo checkout.",
          )}
        >
          <ul className="coa-mcp-prereqs">
            <li>{t("Node.js 18+ (the proxy runs on Node).")}</li>
            <li>
              {rich(
                "{tool}, which provides {command}: after you sign in, the proxy starts its bridge with it. Install it before the first run; without it the proxy stops after the sign-in with “uvx not found”.",
                {
                  tool: (
                    <Link
                      external
                      href="https://docs.astral.sh/uv/"
                      target="_blank"
                    >
                      uv
                    </Link>
                  ),
                  command: code("uvx"),
                },
              )}
            </li>
            {viaEntry ? (
              <li>
                {t(
                  "No AWS credentials are needed: the proxy signs in through this site.",
                )}
                {caCertificateUrl && (
                  <SpaceBetween size="xs">
                    <Box variant="p">
                      {rich(
                        "This site uses a certificate from its own certificate authority. Save the CA certificate and point {variable} at it in the config below:",
                        { variable: code("SCL_CA_FILE") },
                      )}
                    </Box>
                    <Box variant="p">
                      <Button
                        iconName="download"
                        href={caCertificateUrl}
                        download="coa-entry-ca.pem"
                        target="_blank"
                      >
                        {t("Download CA certificate (.pem)")}
                      </Button>
                    </Box>
                    <Box variant="p" color="text-body-secondary">
                      {rich(
                        "Before using it, compare its fingerprint with the one your administrator gives you: {command}. The proxy never disables certificate verification.",
                        {
                          command: code(
                            "openssl x509 -in coa-entry-ca.pem -noout -fingerprint -sha256",
                          ),
                        },
                      )}
                    </Box>
                  </SpaceBetween>
                )}
              </li>
            ) : (
              <li>
                {t(
                  "AWS credentials for this account on your default profile (any read-only role that can read SSM). The proxy uses your default credential chain — no profile name to configure.",
                )}
              </li>
            )}
            <li>
              {rich(
                "A built copy of the proxy. You do not need repo access — download the proxy {source} and build it locally:",
                { source },
              )}
              <SpaceBetween size="xs">
                <Box variant="p">
                  <SpaceBetween direction="horizontal" size="xs">
                    <Button
                      iconName="download"
                      href={PROXY_SRC_ZIP}
                      download="coa-mcp-proxy-src.zip"
                      target="_blank"
                    >
                      {t("Download proxy source (.zip)")}
                    </Button>
                    {/* the file the verify command below reads */}
                    <Button
                      iconName="download"
                      href={PROXY_SRC_SHA}
                      download="coa-mcp-proxy-src.zip.sha256"
                      target="_blank"
                    >
                      {t("Download checksum (.sha256)")}
                    </Button>
                  </SpaceBetween>
                </Box>
                <Box variant="p">
                  {rich(
                    "It is the proxy's TypeScript {source} (not a prebuilt binary) so you — or your security team — can read exactly what runs on your machine before trusting it. Unzip, then build:",
                    { source },
                  )}
                </Box>
                <Box variant="code">{PROXY_BUILD_COMMAND}</Box>
                <BundleChecksum />
                <Box variant="p" color="text-body-secondary">
                  {rich(
                    "Verify the download with {command} (download the {extension} file with the button beside the zip and save it into the same folder as the zip). {scope}",
                    {
                      command: code(
                        "sha256sum -c coa-mcp-proxy-src.zip.sha256",
                      ),
                      extension: code(".sha256"),
                      scope: t(PROXY_CHECKSUM_SCOPE),
                    },
                  )}
                </Box>
                <Box variant="p" color="text-body-secondary">
                  {rich(
                    "If you already have a repo checkout, run this from its root instead: {command}",
                    { command: code(PROXY_REPO_BUILD_COMMAND) },
                  )}
                </Box>
                <Box variant="p">
                  {rich(
                    "Use the absolute path to the resulting {file} in the config below.",
                    { file: code("dist/index.js") },
                  )}
                </Box>
              </SpaceBetween>
            </li>
          </ul>
        </ExpandableSection>

        <ExpandableSection
          variant="container"
          defaultExpanded
          headerText={t("2. Add the MCP server to your client")}
          headerDescription={t(addClientDescription)}
        >
          <Tabs
            tabs={[
              {
                id: "kiro",
                label: "Kiro",
                content: (
                  <SpaceBetween size="xs">
                    <Box variant="p">
                      {rich("Add to {file}.", {
                        file: code(".kiro/settings/mcp.json"),
                      })}
                    </Box>
                    <CopyableCode
                      code={jsonConfig}
                      ariaLabel={t("Copy Kiro MCP configuration")}
                    />
                  </SpaceBetween>
                ),
              },
              {
                id: "claude-code",
                label: "Claude Code",
                content: (
                  <SpaceBetween size="xs">
                    <Box variant="p">
                      {t(
                        "Run from your terminal (registers the server globally).",
                      )}
                    </Box>
                    <CopyableCode
                      code={claudeCodeCmd}
                      ariaLabel={t("Copy the claude mcp add command")}
                    />
                  </SpaceBetween>
                ),
              },
              {
                id: "claude-desktop",
                label: "Claude Desktop",
                content: (
                  <SpaceBetween size="xs">
                    <Box variant="p">
                      {rich(
                        "Add to {file} (Settings → Developer → Edit Config).",
                        { file: code("claude_desktop_config.json") },
                      )}
                    </Box>
                    <CopyableCode
                      code={jsonConfig}
                      ariaLabel={t("Copy Claude Desktop MCP configuration")}
                    />
                  </SpaceBetween>
                ),
              },
              {
                id: "cursor",
                label: "Cursor",
                content: (
                  <SpaceBetween size="xs">
                    <Box variant="p">
                      {rich(
                        "Add to {file} (or a project-level {projectFile}).",
                        {
                          file: code("~/.cursor/mcp.json"),
                          projectFile: code(".cursor/mcp.json"),
                        },
                      )}
                    </Box>
                    <CopyableCode
                      code={jsonConfig}
                      ariaLabel={t("Copy Cursor MCP configuration")}
                    />
                  </SpaceBetween>
                ),
              },
            ]}
          />
        </ExpandableSection>

        <ExpandableSection
          variant="container"
          defaultExpanded
          headerText={t("3. Verify it works")}
          headerDescription={t(
            "Ask the agent a question that uses a tool. The first call opens a browser to sign you in.",
          )}
        >
          <SpaceBetween size="s">
            <Box variant="p">
              {t(
                "This deployment scopes tools to a namespace. Use this namespace id:",
              )}
            </Box>
            <Box variant="awsui-key-label">{t("Active namespace")}</Box>
            {hasNamespace ? (
              <CopyableCode
                code={nsLabel}
                ariaLabel={t("Copy the active namespace id")}
              />
            ) : (
              <StatusIndicator type="info">
                {t(
                  "No namespace yet — create one (Administration → Namespaces) first, then its id appears here.",
                )}
              </StatusIndicator>
            )}
            <Box variant="p">{t("Then ask your agent:")}</Box>
            <CopyableCode
              code={verifyPrompt}
              ariaLabel={t("Copy the verification prompt")}
            />
            <Box variant="p">
              {t(
                "A working setup returns a list of governed metrics for the namespace (not an error and not an empty refusal). If the browser login did not open, the proxy path in your config is likely wrong.",
              )}
            </Box>
          </SpaceBetween>
        </ExpandableSection>

        <ExpandableSection
          variant="container"
          headerText={t("Troubleshooting")}
          headerDescription={t("The three failures people actually hit.")}
        >
          <SpaceBetween size="s">
            {viaEntry ? (
              caCertificateUrl && (
                <Box variant="p">
                  {rich(
                    "{title} The proxy only trusts this site through the CA certificate in {variable}. Check that the path is absolute and that the file is the CA certificate of this deployment (a re-issued CA needs a new download).",
                    {
                      title: <strong>{t("Certificate errors.")}</strong>,
                      variable: code("SCL_CA_FILE"),
                    },
                  )}
                </Box>
              )
            ) : (
              <Box variant="p">
                {rich(
                  "{title} The proxy uses your default AWS credential chain. Don't set an AWS_PROFILE you don't have; run {command} to confirm your default credentials resolve for this account.",
                  {
                    title: (
                      <strong>
                        {t('"profile not found" / credential errors.')}
                      </strong>
                    ),
                    command: code("aws sts get-caller-identity"),
                  },
                )}
              </Box>
            )}
            <Box variant="p">
              {rich(
                "{title} Your own account is now your identity (not a shared account), so you only see namespaces you are granted. Ask a namespace owner to grant your account, or switch to a namespace you own.",
                {
                  title: (
                    <strong>{t('"access denied" on a namespace.')}</strong>
                  ),
                },
              )}
            </Box>
            <Box variant="p">
              {rich(
                "{title} The PKCE session lasts 30 days and refreshes silently; if it lapses after long inactivity, the next call reopens the browser login. To force a fresh login, delete {file}.",
                {
                  title: (
                    <strong>{t("Tools stop working mid-session.")}</strong>
                  ),
                  file: code("~/.scl/tokens.json"),
                },
              )}
            </Box>
          </SpaceBetween>
        </ExpandableSection>

        <ExpandableSection
          variant="container"
          headerText={t("Connection details")}
          headerDescription={
            viaEntry
              ? t(
                  "Reference values. Expand only if you are hand-assembling a request.",
                )
              : t(
                  "Reference values — the proxy discovers these from SSM automatically. Expand only if you are hand-assembling a request or overriding discovery.",
                )
          }
        >
          <SpaceBetween size="s">
            {viaEntry ? (
              <Box variant="p">
                {t(
                  "The MCP server is an AgentCore Runtime behind this site's entry, invoked over streamable-http (POST). The proxy sends each request with your ID token (Authorization: Bearer <IdToken>) obtained via the browser PKCE login; the entry verifies it and calls the runtime on your behalf.",
                )}
              </Box>
            ) : (
              <Box variant="p">
                {rich(
                  "The MCP server is exposed as an AgentCore Runtime, invoked over streamable-http. The proxy signs each request with the bearer token of your own sign-in (Authorization: Bearer <IdToken>) obtained via the browser PKCE login. It auto-discovers the runtime ARN, MCP client id, and issuer from SSM under {path}.",
                  { path: code(`/${SSM_RESOURCE_PREFIX}`) },
                )}
              </Box>
            )}
            <Box variant="awsui-key-label">{t("Endpoint")}</Box>
            <CopyableCode
              code={endpoint}
              ariaLabel={t("Copy MCP endpoint URL")}
            />
          </SpaceBetween>
        </ExpandableSection>

        <ExpandableSection
          variant="container"
          headerText={t("Available tools ({count})", {
            count: MCP_TOOLS.length,
          })}
          headerDescription={t(
            "The tools this MCP server exposes, for reference while you use it.",
          )}
        >
          <Table
            variant="embedded"
            items={[...MCP_TOOLS]}
            columnDefinitions={[
              {
                id: "name",
                header: t("Tool"),
                cell: (tool) => <Box variant="code">{tool.name}</Box>,
              },
              {
                id: "description",
                header: t("Description"),
                cell: (tool) => t(tool.description),
              },
            ]}
          />
        </ExpandableSection>
      </SpaceBetween>
    </ContentLayout>
  );
};
