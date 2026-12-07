// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React, { useState } from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  Alert,
  Badge,
  Box,
  Button,
  ExpandableSection,
  KeyValuePairs,
  SpaceBetween,
  StatusIndicator,
  Table,
  TextContent,
} from "@cloudscape-design/components";
import type {
  TraceStep,
  SupportingContentItem,
  GraphContextItem,
  ExecutionMode,
} from "@app-types";
import { LiveSteps } from "./LiveSteps";
import { EvidencePanel } from "./EvidencePanel";
import { describePlaygroundError } from "../playground-errors";
import { useAppI18n } from "../../../i18n/LocaleProvider";
import type { AppTranslate } from "../../../i18n/LocaleProvider";
import { remarkCjkStrong } from "../../../../lib/remark-cjk-strong";
import "../chat.css";

export type ChatBubbleState = "loading" | "error" | "success";

export interface ChatBubbleProps {
  role: "user" | "assistant";
  state: ChatBubbleState;
  content: string;
  timestamp: Date;
  /** Message ID for memoization keys. */
  messageId?: string;
  response?: {
    tier: number;
    confidence: number;
    rationale?: string;
    synthesizedAnswer?: string;
    resultRows?: Record<string, unknown>[];
    queryUsed?: string;
    sparqlGenerated?: string;
    executionMode?: ExecutionMode;
    latencyMs?: number;
    suppressedRows?: number;
    /** What a follow-up was read as, when it differs from what was asked. */
    interpretedQuery?: string;
    trace?: TraceStep[];
    supportingContent?: SupportingContentItem[];
    graphContext?: GraphContextItem;
    /** A turn restored from the conversation history (which keeps no result row). */
    restored?: boolean;
    /** How many rows a restored table answer was, when the history says. */
    restoredRowCount?: number;
  };
  errorMessage?: string;
  errorDetails?: {
    error: string;
    statusCode: number;
    requestId?: string;
    details?: { field: string; type: string }[];
  };
  // Streaming state
  stage?: string;
  streamingTokens?: string;
  liveTraceSteps?: TraceStep[];
  /** Callback to open the rationale panel for this message. */
  onRationaleClick?: () => void;
  /** Callback to open the stored record of this query (a restored turn has no
   *  live trace to show; its record in the query history has the steps). */
  onOpenRecord?: () => void;
  /** Callback to retry the query when an error occurs. */
  onRetry?: () => void;
}

export const ChatBubble: React.FC<ChatBubbleProps> = ({
  role,
  state,
  content,
  response,
  errorMessage,
  errorDetails,
  liveTraceSteps,
  onRationaleClick,
  onOpenRecord,
  onRetry,
}) => {
  const { locale, t } = useAppI18n();
  const isUser = role === "user";

  if (isUser) {
    return <Box variant="p">{content}</Box>;
  }

  if (state === "loading") {
    return <LiveSteps steps={liveTraceSteps} />;
  }

  if (state === "error") {
    if (errorDetails && errorDetails.statusCode === 400) {
      return (
        <ValidationErrorBubble
          message={errorMessage || content}
          errorDetails={errorDetails}
        />
      );
    }
    const errorText = describePlaygroundError(
      errorDetails?.error,
      errorMessage || content,
      locale,
      t,
    );
    return (
      <SpaceBetween size="xs">
        <StatusIndicator type="error">{errorText.summary}</StatusIndicator>
        {errorText.detail && (
          <Box variant="small" color="text-body-secondary">
            {errorText.detail}
          </Box>
        )}
        {onRetry && errorText.retryable && (
          <Button variant="inline-link" onClick={onRetry}>
            {t("Retry")}
          </Button>
        )}
      </SpaceBetween>
    );
  }

  if (!response) return null;

  const suppressedText = response.suppressedRows
    ? t(" ({count} suppressed by SQL Firewall)", {
        count: new Intl.NumberFormat(locale).format(response.suppressedRows),
      })
    : "";

  // An answer in words is shown as it is. An answer of rows gets a sentence that
  // says what was found, so that the bubble is never a bare table or blank.
  const displayAnswer =
    response.synthesizedAnswer || content || resultSummary(response, t);

  // Which engine actually executed the SQL, read from the execute trace step's
  // engine tag (athena | redshift | jdbc). Falls back to a neutral label when the
  // tag is absent (older responses / non-SQL paths).
  const executionEngineLabel = ((): string => {
    const engineTag = (response.trace ?? [])
      .map((s) =>
        s && typeof s.detail === "object" && s.detail
          ? (s.detail as Record<string, unknown>).engine
          : undefined,
      )
      .find((e): e is string => typeof e === "string" && e.length > 0);
    switch ((engineTag ?? "").toLowerCase()) {
      case "athena":
        return "Athena";
      case "redshift":
        return "Redshift";
      case "jdbc":
        return t("the JDBC engine");
      default:
        return t("the query engine");
    }
  })();

  // Standard mode's Tier-2 VKG strategy emits SPARQL that Ontop compiles to SQL.
  // Deep Reasoning emits SPARQL/SQL through its agentic loop, not the Tier-2
  // cascade. A native graph answer carries SPARQL and no SQL.
  const isDeepReasoning = response.executionMode === "deep-reasoning";
  const sqlArtifactCaption = response.sparqlGenerated
    ? isDeepReasoning
      ? t(
          "The SPARQL and SQL Deep Reasoning generated and {engine} executed.",
          { engine: executionEngineLabel },
        )
      : response.queryUsed
        ? t(
            "The SPARQL the LLM emitted (Tier 2) and the SQL {engine} executed.",
            {
              engine: executionEngineLabel,
            },
          )
        : t(
            "The SPARQL the LLM emitted (Tier 2), executed directly against the graph.",
          )
    : t("The SQL {engine} executed.", { engine: executionEngineLabel });

  return (
    <SpaceBetween size="s">
      <div style={{ fontSize: "14px", lineHeight: "20px" }}>
        {/* A follow-up answered as a restated question: say which, quietly,
            before the answer to it. */}
        {response.interpretedQuery && (
          <Box
            fontSize="body-s"
            color="text-body-secondary"
            margin={{ bottom: "xxs" }}
            data-testid="chat-interpreted-query"
          >
            {t("Read as: {question}", { question: response.interpretedQuery })}
          </Box>
        )}
        <TextContent>
          <Markdown remarkPlugins={[remarkGfm, remarkCjkStrong]}>
            {displayAnswer}
          </Markdown>
        </TextContent>
        {suppressedText && (
          <Box variant="span" fontSize="body-s" color="text-body-secondary">
            {suppressedText}
          </Box>
        )}
      </div>

      {response.resultRows && response.resultRows.length > 0 && (
        <ResultTable rows={response.resultRows} />
      )}

      <EvidencePanel
        supportingContent={response.supportingContent}
        graphContext={response.graphContext}
      />

      {(response.sparqlGenerated || response.queryUsed) && (
        <ExpandableSection
          headerText={t("Compiled artifacts")}
          headerDescription={sqlArtifactCaption}
          variant="footer"
        >
          <SpaceBetween size="s">
            {response.sparqlGenerated && (
              <Box>
                <Box
                  variant="small"
                  fontWeight="bold"
                  padding={{ bottom: "xxs" }}
                >
                  SPARQL
                </Box>
                <CodeBlock code={response.sparqlGenerated} />
              </Box>
            )}
            {response.queryUsed && (
              <Box>
                <Box
                  variant="small"
                  fontWeight="bold"
                  padding={{ bottom: "xxs" }}
                >
                  SQL
                </Box>
                <CodeBlock code={response.queryUsed} />
              </Box>
            )}
          </SpaceBetween>
        </ExpandableSection>
      )}

      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
        }}
      >
        {onRationaleClick ? (
          <div style={{ marginLeft: "-12px" }}>
            <Button
              variant="link"
              iconName="angle-right"
              onClick={onRationaleClick}
            >
              {t("Show trace")}
            </Button>
          </div>
        ) : onOpenRecord ? (
          <div style={{ marginLeft: "-12px" }}>
            <Button
              variant="link"
              iconName="angle-right"
              onClick={onOpenRecord}
            >
              {t("View this query's record")}
            </Button>
          </div>
        ) : (
          <span />
        )}
        <CopyButton content={displayAnswer} />
      </div>
    </SpaceBetween>
  );
};

function ValidationErrorBubble({
  message,
  errorDetails,
}: {
  message: string;
  errorDetails: {
    error: string;
    statusCode: number;
    requestId?: string;
    details?: { field: string; type: string }[];
  };
}) {
  const { t } = useAppI18n();

  return (
    <SpaceBetween size="s">
      <Badge color="red">{t("Validation error")}</Badge>
      <Alert
        type="error"
        header={`${errorDetails.statusCode} ${errorDetails.error}`}
      >
        <SpaceBetween size="s">
          <Box variant="p">{message}</Box>
          {errorDetails.details && errorDetails.details.length > 0 && (
            <KeyValuePairs
              columns={2}
              items={errorDetails.details.flatMap((d) => [
                { label: t("Field"), value: d.field },
                { label: t("Type"), value: d.type },
              ])}
            />
          )}
          <Box variant="small" color="text-body-secondary">
            {t(
              "Zero compute consumed. Boundary checks: namespace regex, query length, character allowlist.",
            )}
          </Box>
        </SpaceBetween>
      </Alert>
      {errorDetails.requestId && (
        <Box variant="small" color="text-body-secondary">
          {errorDetails.requestId}
        </Box>
      )}
    </SpaceBetween>
  );
}

const MAX_DISPLAY_ROWS = 50;

/** A column name as a heading: `sum_amount` reads "Sum Amount". */
function columnTitle(column: string): string {
  return column.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
}

/**
 * The sentence for an answer that has no words of its own: what a table answer
 * found, or what a restored table answer was (the history keeps no result row).
 */
function resultSummary(
  response: NonNullable<ChatBubbleProps["response"]>,
  t: AppTranslate,
): string {
  const rows = response.resultRows ?? [];
  if (rows.length === 1) {
    const cells = Object.entries(rows[0]);
    if (cells.length === 1) {
      const [column, value] = cells[0];
      return t("Result: {column} is {value}.", {
        column: columnTitle(column),
        value: String(value ?? ""),
      });
    }
    return t("Found 1 row of results; see the table below.");
  }
  if (rows.length > 1) {
    return t("Found {count} rows of results; see the table below.", {
      count: rows.length,
    });
  }
  if (response.restoredRowCount !== undefined && response.restoredRowCount > 0) {
    return t(
      "This answer was {count} row(s) of query results. The conversation history does not keep result data; ask again to run the query again.",
      { count: response.restoredRowCount },
    );
  }
  if (response.restored && response.restoredRowCount === undefined) {
    return t(
      "This answer was a table of query results. The conversation history does not keep result data; ask again to run the query again.",
    );
  }
  return t("The query returned no rows.");
}

function ResultTable({ rows }: { rows: Record<string, unknown>[] }) {
  const { t } = useAppI18n();
  const firstRow = rows[0];
  if (!firstRow || Object.keys(firstRow).length === 0) return null;
  const columns = Object.keys(firstRow);
  const displayRows = rows.slice(0, MAX_DISPLAY_ROWS);
  const truncated = rows.length > MAX_DISPLAY_ROWS;

  return (
    <SpaceBetween size="xs">
      <Table
        items={displayRows}
        columnDefinitions={columns.map((col) => ({
          id: col,
          header: columnTitle(col),
          cell: (item: Record<string, unknown>) => String(item[col] ?? ""),
        }))}
        variant="embedded"
        wrapLines
        stripedRows
        contentDensity="compact"
      />
      {truncated && (
        <Box variant="span" fontSize="body-s" color="text-body-secondary">
          {t("Showing {shown} of {total} rows", {
            shown: MAX_DISPLAY_ROWS,
            total: rows.length,
          })}
        </Box>
      )}
    </SpaceBetween>
  );
}

function CodeBlock({ code }: { code: string }) {
  return (
    <Box variant="code">
      <pre className="coa-code-block">{code}</pre>
    </Box>
  );
}

function CopyButton({ content }: { content: string }) {
  const { t } = useAppI18n();
  const [copied, setCopied] = useState(false);

  const handleCopy = () => {
    navigator.clipboard.writeText(content).catch(() => {
      // Silently fail if clipboard access is denied
    });
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };

  return (
    <Button
      iconName={copied ? "status-positive" : "copy"}
      variant="icon"
      ariaLabel={t("Copy answer")}
      onClick={handleCopy}
    />
  );
}
