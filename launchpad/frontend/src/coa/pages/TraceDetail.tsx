// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { useNavigate, useParams } from "react-router-dom";
import { useBreadcrumbTrail } from "@api-hooks/use-breadcrumb-trail";
import {
  Badge,
  Box,
  Button,
  ColumnLayout,
  Container,
  ExpandableSection,
  Header,
  KeyValuePairs,
  SpaceBetween,
  StatusIndicator,
  Table,
} from "@cloudscape-design/components";
import { QUERY_ABORTED_STEP } from "@app-types";
import type { ExecutionMode, TraceStep } from "@app-types";
import { personLabel } from "@utils/person";
import { queryStatusLabel, queryStatusType } from "@utils/query-trace-labels";
import {
  localizeTraceStatus,
  localizeTraceStep,
  mapTraceStatus,
  tier2Title,
  FIREWALL_STEP_IDS,
  cedarStatus as cedarStatusOf,
  firewallLabel,
  firewallStatus as firewallStatusOf,
  isGraphAnswer,
} from "@components/Chat/step-labels";
import type { BoundaryStatus } from "@components/Chat/step-labels";
import { useTraceData } from "@api-hooks/use-trace-data";
import { useCurrentNamespace } from "@components/NamespaceProvider";
import { useAppI18n, type AppTranslate } from "../i18n/LocaleProvider";

function tierBadgeColor(
  tier: number,
  executionMode?: ExecutionMode,
): "green" | "blue" | "grey" | "severity-low" {
  if (executionMode === "deep-reasoning") return "severity-low";
  if (tier === 1) return "green";
  if (tier === 2) return "blue";
  return "grey";
}

/**
 * Tier outcome badge text, matching the Rationale panel: Deep Reasoning mode wins
 * over tier, and Tier 2 uses tier2Title.
 */
function tierOutcome(
  tier: number,
  trace: TraceStep[],
  t: AppTranslate,
  executionMode?: ExecutionMode,
): string {
  if (executionMode === "deep-reasoning") return t("Deep Reasoning");
  if (tier === 2) return tier2Title(t, trace);
  return t("Tier {tier} — {label}", {
    tier,
    label: tier === 1 ? t("metric") : t("knowledge"),
  });
}

function formatDurationMs(ms: number): string {
  return `${ms} ms`;
}

export function TraceDetail() {
  const { t } = useAppI18n();
  const { requestId } = useParams<{
    sessionId: string;
    requestId: string;
  }>();
  const navigate = useNavigate();
  const { setNamespace } = useCurrentNamespace();
  const {
    data: resolvedTrace,
    loading: fetching,
    error: fetchError,
    retry: fetchRetry,
  } = useTraceData();

  useBreadcrumbTrail([
    { text: t("Serve") },
    { text: t("Playground"), href: "/playground" },
    {
      text: requestId
        ? t("Trace {requestId}", { requestId })
        : t("Trace detail"),
    },
  ]);

  if (!resolvedTrace) {
    return (
      <SpaceBetween size="l">
        <Header variant="h1">{t("Trace detail")}</Header>
        <Container>
          <SpaceBetween size="m">
            {fetching ? (
              <StatusIndicator type="loading">
                {t("Loading trace for request {id}...", {
                  id: requestId ?? t("unknown"),
                })}
              </StatusIndicator>
            ) : fetchError ? (
              <SpaceBetween size="s">
                <StatusIndicator type="error">{fetchError}</StatusIndicator>
                <SpaceBetween size="xs" direction="horizontal">
                  <Button onClick={fetchRetry} iconName="refresh">
                    {t("Retry")}
                  </Button>
                  <Button
                    variant="link"
                    onClick={() => navigate("/playground")}
                  >
                    {t("Back to Playground")}
                  </Button>
                </SpaceBetween>
              </SpaceBetween>
            ) : (
              <StatusIndicator type="loading">
                {t("Loading trace...")}
              </StatusIndicator>
            )}
          </SpaceBetween>
        </Container>
      </SpaceBetween>
    );
  }

  const {
    trace,
    tier,
    content,
    queryUsed,
    sparqlGenerated,
    metadata,
    userQuery,
    executionMode,
  } = resolvedTrace;

  const totalLatencyMs =
    typeof metadata.totalMs === "number"
      ? metadata.totalMs
      : trace.reduce((sum, t) => sum + t.durationMs, 0);

  const cedarStatus = cedarStatusOf(trace);
  const firewallStatus = firewallStatusOf(trace);

  // Restore the namespace on back-nav: NamespaceProvider reads it only from /namespaces/:id paths.
  const backNamespace =
    (typeof metadata.namespace === "string" && metadata.namespace) || undefined;
  const onBack = () => {
    if (backNamespace) setNamespace(backNamespace);
    navigate("/playground");
  };

  return (
    <SpaceBetween size="l">
      <Header
        variant="h1"
        actions={
          <Button
            iconName="arrow-left"
            onClick={onBack}
            data-testid="trace-detail-back"
          >
            {t("Back to Playground")}
          </Button>
        }
      >
        {t("Trace detail")}
      </Header>

      <Container
        header={<Header variant="h2">{t("Resolution summary")}</Header>}
      >
        <SpaceBetween size="m">
          <ColumnLayout columns={3} variant="text-grid">
            <KeyValuePairs
              items={[
                { label: t("Question"), value: userQuery },
                {
                  label: t("Answer"),
                  value: content
                    ? content.length > 120
                      ? `${content.slice(0, 120)}...`
                      : content
                    : "—",
                },
              ]}
            />
            <KeyValuePairs
              items={[
                {
                  label: t("Total latency"),
                  value: formatDurationMs(totalLatencyMs),
                },
                {
                  label: t("Tier outcome"),
                  value: (
                    <Badge color={tierBadgeColor(tier, executionMode)}>
                      {tierOutcome(tier, trace, t, executionMode)}
                    </Badge>
                  ),
                },
                {
                  label: t("Request ID"),
                  value: (
                    <button
                      type="button"
                      onClick={() =>
                        navigator.clipboard.writeText(requestId ?? "")
                      }
                      style={{
                        fontFamily:
                          "ui-monospace, SFMono-Regular, Menlo, monospace",
                        fontSize: 12,
                        padding: "2px 6px",
                        background: "transparent",
                        border:
                          "1px solid var(--lp-line-control)",
                        borderRadius: 3,
                        cursor: "pointer",
                        color: "inherit",
                      }}
                    >
                      {requestId ?? "—"}
                    </button>
                  ),
                },
              ]}
            />
            <KeyValuePairs
              items={[
                {
                  label: t("Principal"),
                  value: metadata.principal ? (
                    <>
                      <Badge color="green">{t("human")}</Badge>{" "}
                      {personLabel(String(metadata.principal))}
                    </>
                  ) : (
                    "—"
                  ),
                },
                {
                  label: t("Namespace"),
                  value: metadata.namespace ? String(metadata.namespace) : "—",
                },
                {
                  label: t("Model"),
                  value: metadata.modelId ? String(metadata.modelId) : "—",
                },
                ...(isGraphAnswer(trace)
                  ? [
                      {
                        label: t("Answered from"),
                        value: (
                          <Badge color="blue">{t("Graph (SPARQL)")}</Badge>
                        ),
                      },
                    ]
                  : []),
              ]}
            />
          </ColumnLayout>
          <SpaceBetween size="xs">
            <Box variant="small" fontWeight="bold">
              {t("Boundary controls")}
            </Box>
            <SpaceBetween size="xxs" direction="horizontal">
              <Badge color={boundaryColor(cedarStatus)}>
                {t("Cedar: {status}", {
                  status: boundaryStatusLabel(cedarStatus, t),
                })}
              </Badge>
              <Badge color={boundaryColor(firewallStatus)}>
                {firewallLabel(
                  trace.find((s) => FIREWALL_STEP_IDS.has(s.step))?.step,
                ) === "SPARQL Firewall"
                  ? t("SPARQL Firewall: {status}", {
                      status: boundaryStatusLabel(firewallStatus, t),
                    })
                  : t("SQL Firewall: {status}", {
                      status: boundaryStatusLabel(firewallStatus, t),
                    })}
              </Badge>
            </SpaceBetween>
          </SpaceBetween>
        </SpaceBetween>
      </Container>

      <Container
        header={<Header variant="h2">{t("Compiled artifacts")}</Header>}
      >
        <ExpandableSection
          headerText={t("SPARQL & SQL")}
          defaultExpanded={true}
        >
          <SpaceBetween size="s">
            {sparqlGenerated && (
              <Box>
                <Box
                  variant="small"
                  fontWeight="bold"
                  padding={{ bottom: "xxs" }}
                >
                  SPARQL
                </Box>
                <Box variant="code">
                  <pre className="coa-code-block">{sparqlGenerated}</pre>
                </Box>
              </Box>
            )}
            {queryUsed && (
              <Box>
                <Box
                  variant="small"
                  fontWeight="bold"
                  padding={{ bottom: "xxs" }}
                >
                  SQL
                </Box>
                <Box variant="code">
                  <pre className="coa-code-block">{queryUsed}</pre>
                </Box>
              </Box>
            )}
            {!sparqlGenerated && !queryUsed && (
              <Box color="text-body-secondary">
                {t("No compiled artifacts for this request.")}
              </Box>
            )}
          </SpaceBetween>
        </ExpandableSection>
      </Container>

      <TraceTable trace={trace} />
    </SpaceBetween>
  );
}

interface IndexedTraceStep extends TraceStep {
  _index: number;
}

/**
 * The step list. Also used by the query history detail page, which passes
 * `hideDetail` when the viewer's role may not see step details: the column is
 * left out instead of showing a dash for every step. `wrapDetail` wraps long
 * detail text (also inside one unbroken run) instead of letting it run off
 * the page; the Playground's trace page keeps its single-line rows.
 */
export function TraceTable({
  trace,
  hideDetail = false,
  wrapDetail = false,
}: {
  trace: TraceStep[];
  hideDetail?: boolean;
  wrapDetail?: boolean;
}) {
  const { t } = useAppI18n();
  const items: IndexedTraceStep[] = trace.map((step, i) => ({
    ...step,
    _index: i,
  }));

  return (
    <Table
      variant="borderless"
      header={
        <Header
          variant="h2"
          description={t(
            "Every tier the request passed through, with the MCP tool invoked and the per-step latency.",
          )}
        >
          {t("Tier trace")}
        </Header>
      }
      columnDefinitions={[
        {
          id: "step",
          header: t("Step"),
          cell: (item: IndexedTraceStep) => item._index + 1,
          width: 60,
        },
        {
          id: "tier",
          header: t("Tier"),
          cell: (item: IndexedTraceStep) => {
            const tierNum = extractTier(item.step);
            return tierNum ? (
              <Badge color={tierBadgeColor(tierNum)}>
                {t("Tier {tier}", { tier: tierNum })}
              </Badge>
            ) : (
              "—"
            );
          },
        },
        {
          id: "stage",
          header: t("Stage"),
          cell: (item: IndexedTraceStep) => localizeTraceStep(t, item.step),
        },
        {
          id: "status",
          header: t("Status"),
          cell: (item: IndexedTraceStep) => (
            <StatusIndicator
              type={
                item.step === QUERY_ABORTED_STEP
                  ? queryStatusType(item.status)
                  : mapTraceStatus(item.status)
              }
              // With wrapping rows the status word must not break mid-word.
              wrapText={wrapDetail ? false : undefined}
            >
              {/* The closing step of a stored record carries the query's
                  status (no_result, cancelled, …), not a step status. */}
              {item.step === QUERY_ABORTED_STEP
                ? queryStatusLabel(item.status, t)
                : localizeTraceStatus(t, item.status)}
            </StatusIndicator>
          ),
        },
        {
          id: "duration",
          header: t("Duration"),
          cell: (item: IndexedTraceStep) => formatDurationMs(item.durationMs),
          width: 100,
        },
        ...(hideDetail
          ? []
          : [
              {
                id: "detail",
                header: t("Detail"),
                cell: (item: IndexedTraceStep) =>
                  wrapDetail ? (
                    <span className="coa-break-anywhere">
                      {formatDetail(item.detail)}
                    </span>
                  ) : (
                    formatDetail(item.detail)
                  ),
              },
            ]),
      ]}
      items={items}
      wrapLines={wrapDetail}
      trackBy={(item) => `${item.step}-${item._index}`}
    />
  );
}

function boundaryColor(
  status: BoundaryStatus | string,
): "green" | "red" | "grey" {
  if (status === "allow" || status === "ok" || status === "passed")
    return "green";
  if (status === "blocked") return "red";
  return "grey";
}

function boundaryStatusLabel(status: BoundaryStatus, t: AppTranslate): string {
  switch (status) {
    case "allow":
      return t("allow");
    case "ok":
      return t("ok");
    case "passed":
      return t("passed");
    case "blocked":
      return t("blocked");
    default:
      return t("n/a");
  }
}

function extractTier(stepId: string): number | null {
  if (stepId.startsWith("t1.") || stepId.startsWith("tier1")) return 1;
  if (stepId.startsWith("t2.") || stepId.startsWith("tier2")) return 2;
  if (stepId.startsWith("t3.") || stepId.startsWith("tier3")) return 3;
  return null;
}

function formatDetail(
  detail: string | Record<string, unknown> | undefined,
): string {
  if (!detail) return "—";
  if (typeof detail === "string") return detail;
  const entries = Object.entries(detail);
  if (entries.length === 0) return "—";
  return entries
    .map(([k, v]) => `${k}: ${typeof v === "string" ? v : JSON.stringify(v)}`)
    .join(", ");
}
