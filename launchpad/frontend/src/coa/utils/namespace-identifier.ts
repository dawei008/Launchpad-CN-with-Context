// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * A namespace's identifier: the `name` the control plane keeps unique and
 * accepts wherever a namespace is named instead of its id. It cannot be
 * changed once the namespace exists. The name people read is the display
 * name, which is free text.
 *
 * The rule is the control plane's (`NamespaceName` in
 * `coa/models/src/main/smithy/namespace.smithy`), written down here a second
 * time so the form can say it before anything is sent; a test compares the two.
 */
export const NAMESPACE_IDENTIFIER_RE = /^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$/;

const MAX_LENGTH = 64;

/**
 * The identifier a display name gives, or "" when it gives none the service
 * would take: a name with no Latin letters or digits (one written in Chinese),
 * or with too few of them.
 */
export function identifierFromName(displayName: string): string {
  const candidate = displayName
    .trim()
    .toLowerCase()
    .replace(/\s+/g, "-")
    .replace(/[^a-z0-9-]/g, "")
    .replace(/-+/g, "-")
    .slice(0, MAX_LENGTH)
    .replace(/^-|-$/g, "");
  return NAMESPACE_IDENTIFIER_RE.test(candidate) ? candidate : "";
}

const SUFFIX_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789";
const SUFFIX_LENGTH = 6;

/**
 * An identifier for a namespace whose name gives none. Random, because the
 * service keeps identifiers unique and nothing in such a name can be carried
 * over; the form shows it and the person may replace it.
 */
export function generatedIdentifier(): string {
  const picks = crypto.getRandomValues(new Uint8Array(SUFFIX_LENGTH));
  const suffix = Array.from(
    picks,
    (pick) => SUFFIX_ALPHABET[pick % SUFFIX_ALPHABET.length],
  ).join("");
  return `domain-${suffix}`;
}
