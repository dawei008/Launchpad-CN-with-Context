// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * What serve read a follow-up as: the question restated so that it stands on
 * its own ("and last month?" → "What were the sales of the East region last
 * month?"). Serve sends it as `result.metadata.interpretedQuery` only when it
 * restated the question and the caller may read it, so everything here is
 * optional.
 *
 * Returns the text to show next to the answer, or `undefined` when there is
 * nothing to say: no value, not a string, or the same as what the person
 * asked (compared without regard to surrounding or repeated white space).
 */
export function interpretedQueryOf(
  metadata: { interpretedQuery?: unknown } | undefined,
  question: string | undefined,
): string | undefined {
  const value = metadata?.interpretedQuery;
  if (typeof value !== "string") return undefined;
  const read = value.trim();
  if (!read) return undefined;
  const squash = (text: string) => text.trim().replace(/\s+/g, " ");
  if (question !== undefined && squash(read) === squash(question)) {
    return undefined;
  }
  return read;
}
