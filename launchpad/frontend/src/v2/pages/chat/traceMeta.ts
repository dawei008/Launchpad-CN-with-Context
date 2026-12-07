/** Category colours of the Chat trace rail (shared with the vitest): the series colours in
 *  the assignment the Observability waterfall uses (observability.css); the agent's own span
 *  and anything unnamed stay neutral. */
export const SPAN_COLOR: Record<string, string> = {
  model: "var(--v2-series-1)",
  tool: "var(--v2-series-2)",
  memory: "var(--v2-series-4)",
  policy: "var(--v2-series-3)",
  runtime: "var(--v2-ink-3)",
  other: "var(--v2-ink-4)",
};

/** How many spans the rail draws; the Observability session detail has the rest. */
export const TRACE_ROWS = 12;
