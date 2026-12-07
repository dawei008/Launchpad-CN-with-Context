// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import {
  formatAppMessage,
  type AppMessage,
  type AppMessageValues,
} from "../../../i18n/appMessages";
import type { AppTranslate } from "../../../i18n/LocaleProvider";
import { personLabel } from "@utils/person";
import { mapTraceStatus } from "../step-labels";

/**
 * Per-step-type formatters that convert structured detail objects
 * from the backend into human-readable sentences for the execution plan.
 */

type DetailRecord = Record<string, unknown>;
type Formatter = (
  detail: DetailRecord,
  t: AppTranslate,
  status: string | undefined,
) => string;

/**
 * What a step's status says happened to it. A sentence that claims an outcome
 * is chosen by this, never by the step's name alone: a reader without the
 * schema rights gets no detail, and the sentence is all the row says.
 */
type Outcome = "done" | "blocked" | "failed" | "other";

function outcomeOf(status: string | undefined): Outcome {
  if (status === undefined) return "other";
  if (status === "denied") return "blocked";
  const kind = mapTraceStatus(status);
  if (kind === "success") return "done";
  return kind === "error" ? "failed" : "other";
}

/** The step was refused or failed: nothing on its row may say it passed. */
function stopped(status: string | undefined): boolean {
  const outcome = outcomeOf(status);
  return outcome === "blocked" || outcome === "failed";
}

const englishTranslate: AppTranslate = (
  message: AppMessage,
  values?: AppMessageValues,
) => formatAppMessage("en", message, values);

// Human-readable phrasing for raw backend error codes so the UI never shows
// snake_case identifiers like "vkg_translation_error".
const ERROR_CODE_LABELS: Readonly<Record<string, AppMessage>> = {
  vkg_translation_error: "Ontop could not translate the SPARQL to SQL",
  no_tables_retrieved: "no matching tables found",
  query_execution_error: "query execution failed",
  firewall_error: "firewall check failed",
  unsafe_sql: "generated SQL was not a safe SELECT",
  empty_sql: "the model returned no SQL",
  // Backend exception class names that reach the trace verbatim — map to a
  // reader-friendly cause so the demo never shows a raw "FooError".
  UnsafeSQLError: "the generated SQL was not a safe read-only SELECT",
  GraphQueryError: "the graph store did not respond in time",
  TimeoutError: "the request timed out",
  RetrieveError: "the search backend was unavailable",
  // Native SPARQL strategy decline reasons (t2.sparql.* steps).
  sparql_strategy_misconfigured:
    "no imported ontology links a class to this namespace's graph source",
  sparql_strategy_no_data_endpoint:
    "no verified graph source could be resolved for the matched classes",
  sparql_client_build_failed: "the graph source's engine is not supported",
  sparql_strategy_exec_failed: "the graph endpoint returned an error",
  sparql_firewall_rejected: "the generated SPARQL was rejected as unsafe",
};

/** Plain-language reason for a SPARQL firewall rule (backend FirewallRule values). */
const SPARQL_FIREWALL_RULES: Readonly<Record<string, AppMessage>> = {
  F1_read_only: "only read-only queries are allowed",
  F2_graph_scope: "the query reached outside the source's graph",
  F3_result_bound: "the result could not be bounded",
  F4_fail_closed: "the query could not be checked safely",
};

function humanizeError(value: unknown, t: AppTranslate): string {
  const raw = String(value ?? "").trim();
  const knownLabel = ERROR_CODE_LABELS[raw];
  if (knownLabel) return t(knownLabel);
  // Some backend errors arrive as "<code>: <detail>" (e.g.
  // "retrieve_failed: Vector search proxy returned an error"). Humanize the
  // leading code and keep a short, readable tail rather than leaking the raw
  // internal message.
  const prefixed = raw.match(/^([a-z][a-z0-9_]+):\s*(.+)$/);
  if (prefixed) {
    const code = prefixed[1];
    if (code === "retrieve_failed")
      return t("the search backend was unavailable");
    const label = ERROR_CODE_LABELS[code];
    return label ? t(label) : code.replace(/_/g, " ");
  }
  // Generic snake_case → sentence case for unknown codes.
  if (/^[a-z][a-z0-9_]+$/.test(raw)) return raw.replace(/_/g, " ");
  return raw;
}

// A bare exception class name (e.g. "VKGTranslationError") carries no useful
// info for end users — used to decide whether to append an error detail.
function isRawExceptionName(value: unknown): boolean {
  const raw = String(value ?? "").trim();
  return /^[A-Z][A-Za-z0-9]*(Error|Exception)$/.test(raw);
}

// Cap a list for inline display; full list stays in the raw detail/trace.
function summarizeList(items: unknown, t: AppTranslate, max = 5): string {
  if (!Array.isArray(items) || items.length === 0) return "";
  const shown = items.slice(0, max).join(", ");
  const extra = items.length - max;
  return extra > 0
    ? t("{items}, +{count} more", { items: shown, count: extra })
    : shown;
}

const _authorizeFormatter: Formatter = (d, t, status) => {
  const principal = personLabel(String(d.principal ?? "unknown"));
  if (d.decision === "allow" && !stopped(status))
    return t(
      "Access authorized for {principal} (no row/column restrictions).",
      { principal },
    );
  if (d.decision === "deny")
    return t("Access denied for principal {principal}.", { principal });
  return "";
};

const _firewallFormatter: Formatter = (d, t, status) => {
  // Backend emits {denied: false} on the pass path (t2.vkg.firewall) and
  // {decision: "authorized"} elsewhere.
  if ((d.denied === false || d.decision === "authorized") && !stopped(status))
    return t("SQL firewall passed — query is a safe read-only SELECT.");
  // The firewall rejected the generated SQL; a non-fatal fallthrough to Tier 3.
  if (d.error)
    return t("SQL firewall blocked the query — {reason}.", {
      reason: humanizeError(d.error, t),
    });
  if (d.denied === true) return t("SQL firewall blocked the query.");
  if (d.reason) return String(d.reason);
  return "";
};

const _executeFormatter: Formatter = (d, t) => {
  if (d.error !== undefined && d.rowCount === undefined && d.rows === undefined) {
    // The engine refused the statement: it returned nothing because it never
    // ran, which is not an empty result. The detail is the exception's type
    // name; a name this page has no words for is not shown.
    return isRawExceptionName(d.error) && !ERROR_CODE_LABELS[String(d.error)]
      ? t("The statement could not be run by the engine.")
      : t("The statement could not be run: {reason}.", {
          reason: humanizeError(d.error, t),
        });
  }
  const rows = d.rowCount ?? d.rows ?? 0;
  const tables = Array.isArray(d.tables)
    ? summarizeList(d.tables, t)
    : d.table
      ? String(d.table)
      : "";
  let msg = tables
    ? t("{rows} row(s) returned from {tables}.", {
        rows: String(rows),
        tables,
      })
    : t("{rows} row(s) returned.", { rows: String(rows) });
  if (d.truncated) msg += t(" (truncated)");
  return msg;
};

const stepFormatters: Record<string, Formatter> = {
  "t1.metric_match": (d, t) => {
    // Tier-1 matched a metric but the question carried a qualifier the metric's
    // fixed SQL cannot express (a filter, grouping, or time window), so it
    // declined rather than return the unfiltered aggregate. Checked before the
    // metricName branch — a bypass is not a resolution and carries no confidence.
    if (d.unhandledQualifier) {
      return t(
        'Matched {metric} but "{qualifier}" can\'t be applied to it; routing to structured query.',
        {
          metric: String(d.metricName ?? t("a metric")),
          qualifier: String(d.unhandledQualifier),
        },
      );
    }
    if (d.metricName) {
      const matchSource = String(d.matchSource ?? "exact");
      return t("Resolved to {metric} ({source}, confidence {confidence}).", {
        metric: String(d.metricName),
        source: matchSource === "exact" ? t("exact") : matchSource,
        confidence: String(d.confidence ?? 1.0),
      });
    }
    // No metric matched — don't echo the query (it's already on screen above);
    // state what happens next instead. The backend miss detail is
    // {query_length: N} (no metricName), so treat any non-match detail as a miss.
    if (
      d.query !== undefined ||
      d.matchCount !== undefined ||
      d.query_length !== undefined
    ) {
      return t("No matching metric; routing to structured query.");
    }
    return "";
  },

  // A follow-up: how many earlier turns went along with the question (a count
  // only: their text is in their own records) …
  "session.context": (d, t) => {
    if (typeof d.turns !== "number" || d.turns < 1) return "";
    return t(
      d.turns === 1
        ? "{count} earlier turn of this conversation was read."
        : "{count} earlier turns of this conversation were read.",
      { count: d.turns },
    );
  },

  // … and the follow-up restated as a question that stands on its own.
  "query.rewrite": (d, t) => {
    if (d.rewritten === true && typeof d.question === "string" && d.question) {
      return t("Restated as: {question}", { question: d.question });
    }
    if (d.rewritten === false) {
      return t("Not restated; the question was answered as asked.");
    }
    return "";
  },

  "query.embed": (d, t) => {
    if (d.dimensions)
      return t("Embedded query ({count} dimensions).", {
        count: String(d.dimensions),
      });
    if (d.error)
      return t("Embedding failed: {error}", {
        error: String(d.message || d.error),
      });
    return "";
  },

  "t2.vkg.context": (d, t) => {
    const classes = d.classCount ?? d.classes ?? 0;
    const props = d.propertyCount ?? d.properties ?? 0;
    return t(
      "{classes} classes, {properties} properties pulled from the published ontology.",
      { classes: String(classes), properties: String(props) },
    );
  },

  "t2.vkg.translate": (d, t) => {
    if (d.confidence)
      return t("NL → SPARQL with confidence {confidence}.", {
        confidence: String(d.confidence),
      });
    const parts: string[] = [];
    if (d.dialect)
      parts.push(t("Dialect={dialect}", { dialect: String(d.dialect) }));
    if (d.tables) {
      const tables = Array.isArray(d.tables)
        ? d.tables.join(", ")
        : String(d.tables);
      parts.push(t("Tables: {tables}", { tables }));
    }
    return parts.length > 0 ? `${parts.join(". ")}.` : "";
  },

  "t2.vkg.validate": (d, t) => {
    if (d.valid === true || d.status === "clean") return t("Parsed clean.");
    if (d.error)
      return t("Validation error: {error}", { error: String(d.error) });
    return "";
  },

  "t2.vkg.retry": (d, t) => {
    if (d.reason) {
      // Strip the "retry also failed: <code>" wrapper and humanize the code.
      const reason = String(d.reason).replace(/^retry also failed:\s*/i, "");
      return t("Retry failed — {reason}.", {
        reason: humanizeError(reason, t),
      });
    }
    if (d.error)
      return t("Retry failed — {reason}.", {
        reason: humanizeError(d.error, t),
      });
    return "";
  },

  "t2.vkg.compile": (d, t) => {
    // Ontop SPARQL→SQL translation. On failure this is what triggers the retry.
    // Suppress a bare exception class name (no user value); the base message
    // already explains the failure.
    if (d.error) {
      return isRawExceptionName(d.error)
        ? t("Ontop could not translate SPARQL to SQL.")
        : t("Ontop could not translate SPARQL to SQL: {reason}.", {
            reason: humanizeError(d.error, t),
          });
    }
    const parts: string[] = [];
    if (d.dialect)
      parts.push(t("dialect {dialect}", { dialect: String(d.dialect) }));
    const tables = summarizeList(d.tables, t);
    if (tables) parts.push(t("tables: {tables}", { tables }));
    return parts.length > 0
      ? t("Translated to SQL ({details}).", { details: parts.join(", ") })
      : t("Translated SPARQL to SQL.");
  },

  "t2.sql.generate": (d, t) => {
    // Error path: the NL→SQL strategy couldn't produce SQL (e.g. its schema
    // retrieval was unavailable). This is a non-fatal fallthrough — the VKG
    // (Ontop) strategy runs next — so phrase it as "skipped", not a hard error.
    if (d.error) {
      return t("NL→SQL skipped ({reason}); falling back to VKG.", {
        reason: humanizeError(d.error, t),
      });
    }
    const conf = d.confidence;
    const tables = summarizeList(d.tables, t);
    const parts: string[] = [];
    if (conf !== undefined)
      parts.push(t("confidence {confidence}", { confidence: String(conf) }));
    if (tables) parts.push(t("tables: {tables}", { tables }));
    return parts.length > 0
      ? t("SQL generated ({details}).", { details: parts.join(", ") })
      : t("SQL generated.");
  },

  "t1.authorize": _authorizeFormatter,
  "t2.sql.authorize": _authorizeFormatter,
  "t2.vkg.authorize": _authorizeFormatter,

  "t1.firewall": _firewallFormatter,
  "t2.sql.firewall": _firewallFormatter,
  "t2.vkg.firewall": _firewallFormatter,

  "t1.execute": _executeFormatter,
  "t2.sql.execute": _executeFormatter,

  "t2.sql.vote": (d, t) => {
    if (d.skippedReason === "deadline")
      return t("Vote skipped: not enough time left before the deadline.");
    if (typeof d.votes === "number" && typeof d.k === "number")
      return t("{votes} of {k} SQL candidates agreed on the result.", {
        votes: d.votes,
        k: d.k,
      });
    return t("SQL candidates compared.");
  },
  "t2.vkg.execute": _executeFormatter,

  "t3.vector_search": (d, t) => {
    if (d.chunks !== undefined)
      return t("{count} chunks retrieved.", { count: String(d.chunks) });
    if (d.itemCount !== undefined)
      return t("{count} items retrieved.", { count: String(d.itemCount) });
    return "";
  },

  "t3.graph_traverse": (d, t) => {
    if (d.entities !== undefined)
      return t("{count} entities found.", { count: String(d.entities) });
    if (d.itemCount !== undefined)
      return t("{count} items.", { count: String(d.itemCount) });
    return "";
  },

  "t3.synthesize": (d, t) => {
    if (d.outputTokens)
      return t("{input} → {output} tokens.", {
        input: String(d.inputTokens ?? "?"),
        output: String(d.outputTokens),
      });
    if (d.tokenCount)
      return t("Generated {count} tokens.", {
        count: String(d.tokenCount),
      });
    return "";
  },

  "t3.retrieve": (d, t) => {
    const count = Array.isArray(d.sources) ? d.sources.length : 0;
    return count
      ? t("{count} sources in parallel.", { count })
      : t("Parallel retrieval.");
  },

  // graphrag-toolkit lexical retriever (TIER3_STRATEGY=lexical-baseline).
  // Backend sends a STRING detail ("strategy=chunk_based_semantic; 5 nodes
  // retrieved"), which formatStepDetail passes through directly — this handler
  // only fires if the detail is ever upgraded to a structured object.
  lexical_baseline_retrieve: (d, t) => {
    const nodes = d.nodes ?? d.itemCount ?? d.count;
    if (nodes !== undefined)
      return d.strategy
        ? t("Retrieved {count} document chunk(s) via {strategy}.", {
            count: String(nodes),
            strategy: String(d.strategy),
          })
        : t("Retrieved {count} document chunk(s).", {
            count: String(nodes),
          });
    if (d.error)
      return t("Lexical retrieval failed: {reason}.", {
        reason: humanizeError(d.error, t),
      });
    return "";
  },

  "t2.sql.failed": (d, t) => strategyFailedDetail(d, t),
  "t2.vkg.failed": (d, t) => strategyFailedDetail(d, t),
  "t2.sparql.failed": (d, t) => strategyFailedDetail(d, t),

  "t2.sparql.firewall": (d, t, status) => {
    if (d.rule) {
      const rule = SPARQL_FIREWALL_RULES[String(d.rule)];
      const why = rule ? t(rule) : humanizeError(d.rule, t);
      return t("Blocked — {reason}", { reason: why });
    }
    if (stopped(status)) return t("SPARQL firewall blocked the query.");
    return d.limit
      ? t("Passed; capped at {limit} rows.", { limit: String(d.limit) })
      : t("Passed.");
  },

  "t2.sparql.execute": (d, t) => {
    if (d.reason || d.error) {
      return t("Graph query failed — {reason}", {
        reason: humanizeError(d.message ?? d.error ?? d.reason, t),
      });
    }
    if (typeof d.rowCount !== "number") return t("Graph query executed.");
    const rows = String(d.rowCount);
    return d.dataSourceId
      ? t("Returned {rows} row(s) from source {source}.", {
          rows,
          source: String(d.dataSourceId),
        })
      : t("Returned {rows} row(s).", { rows });
  },

  "t2.strategy_selected": (d, t) => {
    const friendly = STRATEGY_DISPLAY_NAMES[String(d.strategy)] ?? d.strategy;
    return friendly
      ? t("Chose {strategy}.", { strategy: String(friendly) })
      : t("Strategy selected.");
  },
};

/** Human-friendly names for the Tier-2 strategy identifiers. */
const STRATEGY_DISPLAY_NAMES: Record<string, string> = {
  nl_to_sql: "NL→SQL",
  ontop: "VKG (Ontop)",
  nl_to_sparql: "NL→SPARQL (graph)",
};

/** Detail for an abandoned-strategy step: explain why it was skipped. */
function strategyFailedDetail(d: DetailRecord, t: AppTranslate): string {
  if (typeof d.reason === "string" && d.reason.startsWith("sparql_")) {
    return t(`Abandoned — {reason}.`, {
      reason: humanizeError(d.reason, t),
    });
  }
  if (d.reason === "empty_low_confidence") {
    const conf =
      typeof d.confidence === "number"
        ? t(" (confidence {confidence})", {
            confidence: String(d.confidence),
          })
        : "";
    return t(
      "Returned no rows with low confidence{confidence} — trying another approach.",
      { confidence: conf },
    );
  }
  if (d.message)
    return t("Abandoned — {reason}.", {
      reason: humanizeError(d.message, t),
    });
  if (d.error)
    return t("Abandoned — {reason}.", {
      reason: humanizeError(d.error, t),
    });
  return t("Strategy abandoned; trying another approach.");
}

const NOISE_VALUES = new Set(["ok", "empty", "null", "{}", "[]", "none"]);

/**
 * What a step's row says when the services sent no detail for it, by what the
 * step's status says happened. `done` is said of a step that did what it is
 * for and of no other: a refused step reads `blocked`, a failed one `failed`
 * (`blocked` where the row has no words of its own for a failure, as on a
 * firewall, which stops a statement either way). `other` is for a step that
 * was skipped, retried or cut short, and is left out where no one sentence is
 * true of all of those: the status beside the row says which it was.
 */
interface OutcomeSentences {
  done: AppMessage;
  blocked?: AppMessage;
  failed?: AppMessage;
  other?: AppMessage;
}

/** A sentence that is true of the step whatever its status. */
interface StatusFreeSentence {
  always: AppMessage;
}

const FIREWALL_FALLBACK: OutcomeSentences = {
  done: "SQL firewall passed.",
  blocked: "SQL firewall blocked the query.",
};
const AUTHORIZE_FALLBACK: OutcomeSentences = {
  done: "Authorized.",
  blocked: "Access denied.",
  failed: "The access check failed.",
};
const EXECUTE_FALLBACK: OutcomeSentences = {
  done: "Query executed.",
  failed: "Query execution failed.",
};

const STEP_FALLBACKS: Readonly<
  Record<string, OutcomeSentences | StatusFreeSentence>
> = {
  "t1.metric_match": {
    done: "Checked metric catalog.",
    failed: "Metric catalog check failed.",
    // A miss or a bypass: the catalog was checked and Tier 1 declined.
    other: "Checked metric catalog.",
  },
  "query.embed": { done: "Query embedded.", failed: "Query embedding failed." },
  "t2.vkg.context": {
    done: "Ontology context loaded.",
    failed: "Ontology context could not be loaded.",
  },
  "t2.vkg.translate": {
    done: "SPARQL generated.",
    failed: "SPARQL generation failed.",
  },
  "t2.vkg.validate": { done: "Passed.", failed: "Validation failed." },
  "t2.vkg.compile": {
    done: "Translated SPARQL to SQL.",
    failed: "Ontop could not translate SPARQL to SQL.",
  },
  "t2.sql.generate": {
    done: "SQL generated.",
    failed: "SQL generation failed.",
  },
  "t1.authorize": AUTHORIZE_FALLBACK,
  "t2.sql.authorize": AUTHORIZE_FALLBACK,
  "t2.vkg.authorize": AUTHORIZE_FALLBACK,
  "t1.firewall": FIREWALL_FALLBACK,
  "t2.sql.firewall": FIREWALL_FALLBACK,
  "t2.vkg.firewall": FIREWALL_FALLBACK,
  "t1.execute": EXECUTE_FALLBACK,
  "t2.sql.execute": EXECUTE_FALLBACK,
  "t2.sql.vote": {
    done: "SQL candidates compared.",
    failed: "SQL candidates could not be compared.",
  },
  "t2.vkg.execute": EXECUTE_FALLBACK,
  "t3.vector_search": {
    done: "Knowledge base searched.",
    failed: "Knowledge base search failed.",
  },
  "t3.graph_traverse": {
    done: "Graph traversed.",
    failed: "Graph traversal failed.",
  },
  "t3.synthesize": {
    done: "Response synthesized.",
    failed: "Response synthesis failed.",
  },
  "t3.retrieve": {
    done: "Parallel retrieval complete.",
    failed: "Parallel retrieval failed.",
  },
  lexical_baseline_retrieve: {
    done: "Document chunks retrieved.",
    failed: "No documents retrieved.",
  },
  "t3.catalog_context": {
    done: "Catalog context loaded.",
    failed: "Catalog context could not be loaded.",
  },
  "t2.vkg.retry": {
    done: "Retry attempted.",
    failed: "Retry failed.",
    other: "Retry attempted.",
  },
  "t2.sql.failed": { always: "NL→SQL strategy abandoned." },
  "t2.vkg.failed": { always: "VKG strategy abandoned." },
  "t2.sparql.context": {
    done: "Graph ontology context loaded.",
    failed: "Graph ontology context could not be loaded.",
  },
  "t2.sparql.translate": {
    done: "SPARQL generated.",
    failed: "SPARQL generation failed.",
  },
  "t2.sparql.validate": { done: "Passed.", failed: "Validation failed." },
  "t2.sparql.firewall": {
    done: "SPARQL firewall passed.",
    blocked: "SPARQL firewall blocked the query.",
  },
  "t2.sparql.execute": {
    done: "Graph query executed.",
    failed: "Graph query failed.",
  },
  "t2.sparql.failed": { always: "NL→SPARQL strategy abandoned." },
  "t2.strategy_selected": {
    done: "Strategy selected.",
    failed: "No strategy selected.",
  },
  "routing.select": {
    done: "Intent routed.",
    failed: "Intent routing failed.",
  },
};

/** The steps that have a sentence of their own when no detail was sent. */
export const STEPS_WITH_FALLBACK: ReadonlyArray<string> =
  Object.keys(STEP_FALLBACKS);

function fallbackMessage(
  stepName: string,
  status: string | undefined,
): AppMessage | undefined {
  const row = Object.prototype.hasOwnProperty.call(STEP_FALLBACKS, stepName)
    ? STEP_FALLBACKS[stepName]
    : undefined;
  if (!row) return undefined;
  if ("always" in row) return row.always;
  switch (outcomeOf(status)) {
    case "done":
      return row.done;
    case "blocked":
      return row.blocked ?? row.failed;
    case "failed":
      return row.failed ?? row.blocked;
    default:
      return row.other;
  }
}

/**
 * Format a trace step's detail for display in the execution plan, using
 * fallback descriptions when the backend sends no structured detail.
 *
 * `status` is the step's own status. Without a detail it decides the sentence;
 * a caller that does not pass it gets no sentence that claims an outcome.
 */
export function formatStepDetail(
  stepName: string,
  detail: string | Record<string, unknown> | undefined | null,
  translate: AppTranslate = englishTranslate,
  status?: string,
): string {
  const fallback = fallbackMessage(stepName, status);
  if (!detail) return fallback ? translate(fallback) : "";

  if (typeof detail === "object") {
    // An object without a field says as little as no detail.
    if (Object.keys(detail).length === 0)
      return fallback ? translate(fallback) : "";
    const formatter = stepFormatters[stepName];
    if (formatter) {
      const result = formatter(detail, translate, status);
      if (result) return result;
    }
    if (detail.message && typeof detail.message === "string") {
      return String(detail.message);
    }
    if (detail.error && typeof detail.error === "string") {
      return String(detail.error);
    }
    if (detail.reason && typeof detail.reason === "string") {
      return String(detail.reason);
    }
    return fallback ? translate(fallback) : "";
  }

  const trimmed = detail.trim();
  if (NOISE_VALUES.has(trimmed.toLowerCase())) {
    return fallback ? translate(fallback) : "";
  }

  // Some backend steps send terse string details; turn them into sentences.
  if (stepName === "t2.vkg.context") {
    const m = trimmed.match(/(\d+)\s+classes?,\s*(\d+)\s+properties?/i);
    if (m)
      return translate(
        "{classes} classes, {properties} properties pulled from the published ontology.",
        { classes: m[1], properties: m[2] },
      );
  }
  if (stepName === "t2.vkg.translate") {
    const m = trimmed.match(/confidence=([\d.]+)/i);
    if (m)
      return translate("NL → SPARQL with confidence {confidence}.", {
        confidence: m[1],
      });
  }
  // Tier 1 declines when more than one metric matches. The backend sends a bare
  // "<n> metrics" string; pluralize the count.
  if (stepName === "t1.metric_match") {
    const m = trimmed.match(/^(\d+)\s+metrics?$/i);
    if (m) {
      const n = Number(m[1]);
      return translate(
        n === 1
          ? "Question matched {count} metric, so it is ambiguous for the single-metric path; routing to structured query."
          : "Question matched {count} metrics, so it is ambiguous for the single-metric path; routing to structured query.",
        { count: n },
      );
    }
  }
  // The NL→SQL generate step sends its failure detail as a bare string.
  if (stepName === "t2.sql.generate") {
    return translate("NL→SQL skipped ({reason}); falling back to VKG.", {
      reason: humanizeError(trimmed, translate),
    });
  }

  // Lexical retriever sends "strategy=<name>; <N nodes retrieved |
  // TimeoutError after Xs | GraphQueryError>". On error it returns no chunks.
  if (stepName === "lexical_baseline_retrieve") {
    const outcome = trimmed.replace(/^strategy=[^;]*;\s*/i, "");
    const nodeMatch = outcome.match(/^(\d+)\s+nodes?\s+retrieved/i);
    if (nodeMatch)
      return translate("Retrieved {count} document chunk(s).", {
        count: nodeMatch[1],
      });
    if (/timeouterror/i.test(outcome))
      return translate("No documents retrieved — the graph store timed out.");
    if (/^[A-Za-z]+Error/.test(outcome))
      return translate("No documents retrieved — {reason}.", {
        reason: humanizeError(outcome.match(/^[A-Za-z]+Error/)?.[0], translate),
      });
    return outcome || (fallback ? translate(fallback) : "");
  }

  // Python-style dicts or JSON — try to extract message
  if (trimmed.startsWith("{") || trimmed.startsWith("[")) {
    try {
      const jsonStr = trimmed.includes("'")
        ? trimmed.replace(/'/g, '"')
        : trimmed;
      const parsed = JSON.parse(jsonStr);
      if (typeof parsed === "object" && parsed !== null) {
        const msg =
          parsed.error || parsed.message || parsed.detail || parsed.reason;
        if (typeof msg === "string") return msg;
      }
      return fallback ? translate(fallback) : "";
    } catch {
      return fallback ? translate(fallback) : "";
    }
  }

  if (/^[a-z][a-z0-9_]+$/.test(trimmed)) {
    return trimmed.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
  }

  return trimmed;
}
