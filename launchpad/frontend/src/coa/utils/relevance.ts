// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Whether the relevance scores of a set of cited sources were measured.
 *
 * Serve sends a `relevanceScore` with every source. When the retrieval it used
 * has no ranked score to give (the toolkit's score preservation is not
 * installed, or its results carry none), every one of them is `0`: a
 * placeholder, not a judgment. Shown as `0.00` beside each source it reads as
 * "irrelevant", for sources the answer was written from. A set in which no
 * source scores above zero is therefore shown without scores.
 */
export function relevanceScoresMeasured(
  items: readonly { relevanceScore?: number | null }[] | undefined,
): boolean {
  return (items ?? []).some(
    (item) =>
      typeof item.relevanceScore === "number" && item.relevanceScore > 0,
  );
}
