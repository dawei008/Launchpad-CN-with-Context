/**
 * The inference / loop knobs of an agent's form: their bounds, the parser of a free-text
 * number input and the rows of a refused request. Pure helpers — nothing here reaches
 * the network.
 */

/** mirrors the backend `MAX_TOKENS_CEILING` (the server stays authoritative) */
export const MAX_TOKENS_CEILING = 131072;
/** `AgentSpec` loop default for an ordinary agent when the wizard creates one */
export const DEFAULT_MAX_ITERATIONS = 100;

/** The knobs as the form holds them — strings, because the inputs are free text. */
export interface KnobForm {
  /** empty string ⇒ no per-call ceiling */
  max_tokens: string;
  max_iterations: string;
  timeout_seconds: string;
}

/** `null` for an empty input, `NaN` for a non-integer, the integer otherwise. */
export function intOrNull(raw: string): number | null {
  const trimmed = raw.trim();
  if (trimmed === "") return null;
  return /^\d+$/.test(trimmed) ? Number(trimmed) : Number.NaN;
}

export type Translate = (key: string, opts?: Record<string, unknown>) => string;

/**
 * Client-side bounds for the inference / loop knobs (the server's are the same and
 * stay authoritative), so an invalid knob never leaves the browser.
 */
export function knobProblems(form: KnobForm, t: Translate): string[] {
  const problems: string[] = [];
  const tokens = intOrNull(form.max_tokens);
  if (Number.isNaN(tokens) || (tokens !== null && (tokens < 1 || tokens > MAX_TOKENS_CEILING))) {
    problems.push(t("create.knobs.errors.maxTokens", { max: MAX_TOKENS_CEILING }));
  }
  const iterations = intOrNull(form.max_iterations);
  if (iterations === null || Number.isNaN(iterations) || iterations < 1 || iterations > 100) {
    problems.push(t("create.knobs.errors.maxIterations"));
  }
  const timeout = intOrNull(form.timeout_seconds);
  if (timeout === null || Number.isNaN(timeout) || timeout < 10 || timeout > 3600) {
    problems.push(t("create.knobs.errors.timeout"));
  }
  return problems;
}

/** Human rows out of a 422 envelope (`detail.errors[]` or a bare list). */
export function apiErrorRows(detail: unknown): string[] {
  const rows = Array.isArray(detail)
    ? detail
    : Array.isArray((detail as { errors?: unknown[] } | null)?.errors)
      ? (detail as { errors: unknown[] }).errors
      : [];
  return rows
    .map((row) => {
      const r = row as { msg?: string; loc?: unknown[] };
      const loc = Array.isArray(r.loc) ? r.loc.filter((p) => p !== "body").join(".") : "";
      return [loc, r.msg].filter(Boolean).join(": ");
    })
    .filter(Boolean);
}
