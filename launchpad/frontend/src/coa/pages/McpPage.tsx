// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/**
 * MCP page (route /mcp): how to connect an MCP client to this deployment's MCP
 * server through packages/mcp-proxy, which signs in with a browser PKCE login and
 * connects to the MCP address of the entry. When runtime-config.json names no
 * mcpEndpoint the page shows "not configured" guidance.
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
        {/* room for the copy button, so a long line never wraps under it */}
        <pre className="coa-code-block" style={{ paddingRight: 44 }}>
          {code}
        </pre>
      </Box>
    </div>
  );
}

/**
 * The proxy command every client runs. The proxy is not published, so it runs
 * from a copy the user built.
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

/**
 * Amazon Quick's desktop app starts a local connector with only part of its
 * own environment, so the proxy is given a PATH on which it finds `uvx`, and
 * the command is node's real install path: under fnm or nvm, `which node`
 * names a per-shell link that is gone when Quick starts the connector.
 */
const QUICK_NODE_PLACEHOLDER = "/absolute/path/to/node";
const QUICK_PATH = "/opt/homebrew/bin:/usr/bin:/bin";
const NODE_PATH_COMMAND = 'node -e "console.log(process.execPath)"';

function buildQuickEnv(env: Record<string, string>): Record<string, string> {
  return { ...env, PATH: QUICK_PATH };
}

/** The configuration file Quick imports: the Kiro format with node's real path. */
function buildQuickJsonConfig(env: Record<string, string>): string {
  return JSON.stringify(
    {
      mcpServers: {
        coa: {
          command: QUICK_NODE_PLACEHOLDER,
          args: PROXY_ARGS,
          env: buildQuickEnv(env),
          autoApprove: MCP_TOOLS.map((t) => t.name),
        },
      },
    },
    null,
    2,
  );
}

/** The same variables as NAME=value lines, for Quick's form entered by hand. */
function buildQuickEnvLines(env: Record<string, string>): string {
  return Object.entries(buildQuickEnv(env))
    .map(([name, value]) => `${name}=${value}`)
    .join("\n");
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
  const endpoint = runtimeContext?.mcpEndpoint;

  if (!endpoint) {
    return (
      <ContentLayout header={<Header variant="h1">{t("MCP Server")}</Header>}>
        <Container>
          <StatusIndicator type="warning">
            {t(
              "MCP endpoint not configured. Deploy the MCP stack and ensure mcpEndpoint is present in runtime-config.json.",
            )}
          </StatusIndicator>
        </Container>
      </ContentLayout>
    );
  }

  const caCertificateUrl = runtimeContext!.entryCaCertificateUrl;
  const proxyEnv = buildProxyEnv({ ...runtimeContext!, mcpEndpoint: endpoint });
  const jsonConfig = buildJsonConfig(proxyEnv);
  const claudeCodeCmd = buildClaudeCodeCommand(proxyEnv);
  const quickJsonConfig = buildQuickJsonConfig(proxyEnv);
  const quickEnvLines = buildQuickEnvLines(proxyEnv);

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

  const quickPrompt = t(
    "Use the coa connector to answer data questions. The namespace id is {namespaceId}. Pass this id to its tools, not the name. Start by listing the metrics you can see.",
    { namespaceId: hasNamespace ? namespaceId : t("<namespace id>") },
  );

  const addClientDescription: AppMessage = caCertificateUrl
    ? "Pick your client, point command at your built proxy path, and paste. The addresses are pre-filled for this deployment; set SCL_CA_FILE to where you saved the CA certificate."
    : "Pick your client, point command at your built proxy path, and paste. The addresses are pre-filled for this deployment.";

  const code = (text: string) => <Box variant="code">{text}</Box>;
  // A field or button of Amazon Quick, named as its English interface names it.
  const ui = (name: string) => <strong>{name}</strong>;
  const source = <strong>{t("source")}</strong>;

  return (
    <ContentLayout
      header={
        <Header
          variant="h1"
          description={t(
            "Connect an MCP client (Amazon Quick, Kiro, Claude Code, Claude Desktop, Cursor, or any streamable-http client) to this deployment's Model Context Protocol server.",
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
        <Box variant="p">
          {t(
            "Clients that run on your own computer connect through the proxy below. Amazon Quick connects through a local connector of its desktop app. MCP clients that run in a cloud service, such as Quick's cloud connectors, cannot connect to this environment for now. The entry's certificate is issued by this environment's own CA, and the entry accepts only the ID token of the proxy's sign-in.",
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
                "{tool}, which provides {command}: the proxy starts its bridge with it. Install it before the first run. Without it the proxy stops before the sign-in, opens no browser, and says where it looked for uvx.",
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
                id: "quick",
                label: "Amazon Quick",
                content: (
                  <SpaceBetween size="s">
                    <Box variant="p">
                      {t(
                        "Use a local connector of the Amazon Quick desktop app. In the app, open Customize → Connectors → Create → Local connector. The menu names follow the AWS documentation and may differ in your version of Quick.",
                      )}
                    </Box>
                    <ol className="coa-mcp-prereqs">
                      <li>
                        {rich(
                          "Find where node is installed. Run {command} in a terminal and use the path it prints as the command. Under a version manager such as fnm or nvm, {which} prints a path that is only valid in that terminal.",
                          {
                            command: code(NODE_PATH_COMMAND),
                            which: code("which node"),
                          },
                        )}
                      </li>
                      <li>
                        <SpaceBetween size="xs">
                          <Box variant="p">
                            {rich(
                              "To import the configuration below, save it as a file such as {file}, choose {import}, and enter the file's path. In the file, replace {node} with the path from step 1 and {proxy} with the absolute path of your built proxy.",
                              {
                                file: code("~/coa-quick-mcp.json"),
                                import: ui("Import"),
                                node: code(QUICK_NODE_PLACEHOLDER),
                                proxy: code(PROXY_ARGS[0]),
                              },
                            )}
                          </Box>
                          <CopyableCode
                            code={quickJsonConfig}
                            ariaLabel={t(
                              "Copy the configuration file for Amazon Quick",
                            )}
                          />
                          <Box variant="p">
                            {rich(
                              "To fill in the fields by hand instead, choose {local}. Enter coa as {name}, the path from step 1 as {command}, and the absolute path of your built proxy as {arguments}. Add these environment variables with {add}:",
                              {
                                local: ui("Local"),
                                name: ui("Name"),
                                command: ui("Command"),
                                arguments: ui("Arguments"),
                                add: ui("+ Add variable"),
                              },
                            )}
                          </Box>
                          <CopyableCode
                            code={quickEnvLines}
                            ariaLabel={t(
                              "Copy the environment variables for Amazon Quick",
                            )}
                          />
                        </SpaceBetween>
                      </li>
                      <li>
                        {rich(
                          "Either way, set {timeout} to 300. The first start waits while you sign in in the browser, and the default of 30 seconds is too short.",
                          { timeout: ui("Timeout (seconds)") },
                        )}
                      </li>
                      <li>
                        {rich(
                          "Quick gives a local command only part of its environment. {path} in the configuration lets the proxy find {uvx}. If {which} prints a directory that is not in it, add that directory at the front.",
                          {
                            path: code("PATH"),
                            uvx: code("uvx"),
                            which: code("which uvx"),
                          },
                        )}
                      </li>
                      <li>
                        {rich(
                          "The first time, and after a while without use, run the proxy once in a terminal before you open Quick: {command} with the same environment variables. It downloads the Python dependencies of its bridge, which can take longer than Quick waits for a connector to start. When it prints {signedIn} and a line with {ok}, press Ctrl+C. In mainland China, set {index} to the address of the PyPI mirror you use, in the terminal and among the connector's environment variables.",
                          {
                            command: code(`node ${PROXY_ARGS[0]}`),
                            signedIn: code("Authenticated."),
                            ok: code("200 OK"),
                            index: code("UV_INDEX_URL"),
                          },
                        )}
                      </li>
                      <li>
                        {t(
                          "If Quick says that the client session is not running, one of two things happened: the dependencies were still downloading, or the proxy stopped after its sign-in expired. Close the connector and open it again. If that does not help, run the proxy in a terminal as in the step above and read what it prints.",
                        )}
                      </li>
                      <li>
                        <SpaceBetween size="xs">
                          <Box variant="p">
                            {t(
                              "In a Quick chat, give it the namespace id first. The tools take the id, not the name. The id is under Active namespace in step 3. Start like this:",
                            )}
                          </Box>
                          <CopyableCode
                            code={quickPrompt}
                            ariaLabel={t(
                              "Copy the opening message for Amazon Quick",
                            )}
                          />
                        </SpaceBetween>
                      </li>
                    </ol>
                  </SpaceBetween>
                ),
              },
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
            {caCertificateUrl && (
              <Box variant="p">
                {rich(
                  "{title} The proxy only trusts this site through the CA certificate in {variable}. Check that the path is absolute and that the file is the CA certificate of this deployment (a re-issued CA needs a new download).",
                  {
                    title: <strong>{t("Certificate errors.")}</strong>,
                    variable: code("SCL_CA_FILE"),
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
                "{title} The proxy renews its token by itself while it runs, so a client can keep it connected for days. The sign-in ends after 24 hours without use, or 30 days after you signed in. A tool call then fails with “Your sign-in has expired: reconnect this connector to sign in again.” Reconnect the connector or restart the client, then sign in again in the browser. To force a fresh login, delete {file}.",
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
          headerDescription={t(
            "Reference values. Expand only if you are hand-assembling a request.",
          )}
        >
          <SpaceBetween size="s">
            <Box variant="p">
              {t(
                "The MCP server is an AgentCore Runtime behind this site's entry, invoked over streamable-http (POST). The proxy sends each request with your ID token (Authorization: Bearer <IdToken>) obtained via the browser PKCE login; the entry verifies it and calls the runtime on your behalf.",
              )}
            </Box>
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
