// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Why the data service did not create a namespace, in the reader's language.
 *
 * Two layers refuse a creation. The authorizer refuses somebody who holds
 * neither the Namespace Creator role nor the platform administrator's, with
 * the gateway's one sentence for every refusal. The create handler refuses a
 * creator for a reason of its own and names it by `code`
 * (`coa/packages/control-plane/.../namespace/creation.py`), with the numbers
 * the sentence needs. Either way the page says what happened and what to do,
 * instead of showing the service's English.
 */
import type { AppMessage, AppMessageValues } from "../i18n/appMessages";
import { denialReason } from "./data-permissions";
import { isForbiddenError, isRefusalBoilerplate } from "./errors";

type Translate = (message: AppMessage, values?: AppMessageValues) => string;

export const LIMIT_REACHED = "namespace.creation_limit_reached";
export const OWNER_NOT_CREATOR = "namespace.owner_must_be_creator";
export const CREATION_IN_PROGRESS = "namespace.creation_in_progress";
export const ROLE_MISSING = "namespace.creator_role_missing";

export interface CreationRefusal {
  code: string;
  limit?: number;
  created?: number;
}

function wholeNumber(value: unknown): number | undefined {
  return typeof value === "number" && Number.isInteger(value) ? value : undefined;
}

function fromRecord(record: Record<string, unknown>): CreationRefusal | null {
  return typeof record.code === "string" && record.code.startsWith("namespace.")
    ? {
        code: record.code,
        limit: wholeNumber(record.limit),
        created: wholeNumber(record.created),
      }
    : null;
}

// The handler's own sentence, for a client that kept the message and nothing else.
const LIMIT_SENTENCE =
  /^You have created (\d+) namespaces and your role allows (\d+) at a time\./;

/** The handler's refusal a thrown error carries, or null when it is not one. */
export function creationRefusal(err: unknown): CreationRefusal | null {
  if (!isForbiddenError(err)) return null;
  const record = err as Record<string, unknown>;
  const direct = fromRecord(record);
  if (direct) return direct;
  const body = (record.$response as { body?: unknown } | undefined)?.body;
  if (typeof body === "string") {
    try {
      const parsed: unknown = JSON.parse(body);
      if (parsed && typeof parsed === "object") {
        const fromBody = fromRecord(parsed as Record<string, unknown>);
        if (fromBody) return fromBody;
      }
    } catch {
      // not JSON: fall through to the sentence
    }
  }
  const message = typeof record.message === "string" ? record.message : "";
  const counted = LIMIT_SENTENCE.exec(message);
  if (counted)
    return {
      code: LIMIT_REACHED,
      created: Number(counted[1]),
      limit: Number(counted[2]),
    };
  if (message.startsWith("You can create a namespace only for yourself"))
    return { code: OWNER_NOT_CREATOR };
  if (message.startsWith("Another namespace of yours is being created"))
    return { code: CREATION_IN_PROGRESS };
  if (message.startsWith("No grant of the Namespace Creator role was found"))
    return { code: ROLE_MISSING };
  return null;
}

/**
 * The heading and sentence to show for a creation the service refused; null
 * for an error that is not a refusal this page has words for.
 */
export function creationRefusalText(
  err: unknown,
  t: Translate,
): { header: string; text: string } | null {
  if (!isForbiddenError(err)) return null;
  const refusal = creationRefusal(err);
  if (refusal?.code === LIMIT_REACHED)
    return {
      header: t("You have reached your limit"),
      text:
        refusal.limit !== undefined && refusal.created !== undefined
          ? t(
              "You have created {created} namespaces, and your role allows {limit} at a time. Delete one you no longer need, or ask a platform administrator to raise your limit.",
              { created: refusal.created, limit: refusal.limit },
            )
          : t(
              "You have created as many namespaces as your role allows at a time. Delete one you no longer need, or ask a platform administrator to raise your limit.",
            ),
    };
  if (refusal?.code === CREATION_IN_PROGRESS)
    return {
      header: t("You cannot create a namespace"),
      text: t(
        "Another namespace of yours is being created right now and took the last one your role allows. Try again in a moment.",
      ),
    };
  if (refusal?.code === OWNER_NOT_CREATOR)
    return {
      header: t("You cannot create a namespace"),
      text: t(
        "You can create a namespace only for yourself: its owner is your own account. A platform administrator can create one for somebody else.",
      ),
    };
  if (refusal?.code === ROLE_MISSING)
    return {
      header: t("You cannot create a namespace"),
      text: t(
        "The data service found no grant of the Namespace Creator role for you, so nothing was created. If it was just granted or changed, try again in a minute; otherwise ask a platform administrator.",
      ),
    };
  if (refusal) return null;
  // The authorizer's refusal: no role that creates.
  const message = (err as { message?: unknown }).message;
  return isRefusalBoilerplate(typeof message === "string" ? message : undefined)
    ? {
        header: t("You cannot create a namespace"),
        text: t(denialReason("createNamespace")),
      }
    : null;
}
