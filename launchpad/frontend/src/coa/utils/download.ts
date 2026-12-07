// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/** Download a text file client-side via a Blob object URL. */
export function downloadTextFile(
  filename: string,
  text: string,
  mime = "text/turtle",
): void {
  const blob = new Blob([text], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

const MAX_NAME_LENGTH = 80;

/**
 * A file name made from a title, without its extension.
 *
 * Letters and digits of any script are kept, so a title in Chinese names the
 * file; every other character except `.`, `_` and `-` is written as `_`
 * (spaces, separators, and what a file name cannot hold). Cut at 80
 * characters, never inside one.
 */
export function downloadFileName(
  name: string | undefined,
  fallback: string,
): string {
  const kept = (name ?? "").replace(/[^\p{L}\p{N}\p{M}._-]/gu, "_");
  return Array.from(kept).slice(0, MAX_NAME_LENGTH).join("") || fallback;
}

/**
 * The last part of an IRI, for naming something after it:
 * `…/ontology/induced#` gives `induced`, `urn:ontology:upload-1a2b` gives
 * `upload-1a2b`. Separators at the end are not a part.
 */
export function iriLastSegment(iri: string): string {
  const trimmed = iri.replace(/[/#:]+$/, "");
  const separators = trimmed.includes("/") ? /[/#]/ : /[#:]/;
  return trimmed.split(separators).pop() ?? "";
}
