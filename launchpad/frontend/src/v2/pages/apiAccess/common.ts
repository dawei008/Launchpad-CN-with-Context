import type { TFunction } from "i18next";

import { ApiError } from "../../../lib/api";

export const PAGE = "/v2/api-access";

/** The codes the page has copy for (`apiAccess.errors.*`); anything else reads "other". */
const KNOWN_ERRORS = new Set([
  "pairing.not_found",
  "pairing.expired",
  "auth.rate_limited",
  "api_access.session_changed",
  "api_access.reauth_cancelled",
  "api_access.other_account",
  "api_access.password_not_entered",
  "api_access.confirmation_replaced",
  "api_access.too_many",
  "api_access.no_identity",
  "api_access.provider_unavailable",
  "auth.oidc_invalid_token",
  "workspace.not_found",
  "channel.binding_not_found",
  "channel.no_environment_grant",
]);

/** What to say for an error code that came back in the address bar or from the API. The
 *  code itself is only ever shown inside the page's own sentence, never as markup. */
export function errorText(t: TFunction, code: string): string {
  if (KNOWN_ERRORS.has(code)) return t(`apiAccess.errors.${code}`);
  return t("apiAccess.errors.other", { code: code.replace(/[^A-Za-z0-9_.-]/g, "").slice(0, 64) });
}

export function caughtText(t: TFunction, err: unknown): string {
  if (err instanceof ApiError) return errorText(t, err.code);
  return err instanceof Error ? err.message : String(err);
}

/** `bcdf ghjk` → `BCDF-GHJK` while typing; anything that is not a letter is dropped. */
export function tidyCode(value: string): string {
  const letters = value.toUpperCase().replace(/[^A-Z]/g, "").slice(0, 8);
  return letters.length > 4 ? `${letters.slice(0, 4)}-${letters.slice(4)}` : letters;
}

export function isWholeCode(value: string): boolean {
  return /^[A-Z]{4}-[A-Z]{4}$/.test(value);
}

/** A binding code of a chat channel: TEN letters, shown 5-5 (`bcdfg hjklm` → `BCDFG-HJKLM`).
 *  A program's user code has eight: neither is well-formed on the other's page. */
export function tidyBindCode(value: string): string {
  const letters = value.toUpperCase().replace(/[^A-Z]/g, "").slice(0, 10);
  return letters.length > 5 ? `${letters.slice(0, 5)}-${letters.slice(5)}` : letters;
}

export function isWholeBindCode(value: string): boolean {
  return /^[A-Z]{5}-[A-Z]{5}$/.test(value);
}

export const days = (seconds: number) => Math.round(seconds / 86400);
