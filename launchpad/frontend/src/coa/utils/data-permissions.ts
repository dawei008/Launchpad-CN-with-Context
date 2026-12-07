// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * What the signed-in person may do on the data pages, read off their own grants.
 *
 * The data service decides every request (Cedar, on the roles a person and
 * their groups were granted): this file allows nothing. It answers one question
 * for the pages, before a request is made: is this action one the person's
 * roles include? A control for an action they do not include is not shown:
 * somebody who only reads a namespace sees its pages without the buttons that
 * would be refused. Two controls are shown disabled with the reason instead,
 * because the page cannot leave them out, and a form opened by its address
 * says the reason in place of the form (`DENIAL_REASONS`).
 *
 * The answer comes from two things the service itself gives:
 * - the person's own grants (`GET /principals/me/grants`: theirs and their
 *   groups'), and
 * - what each built-in role permits, which is the service's seed policy
 *   (`coa/libs/common/src/coa_authorization/seed/*.cedar`). The table below is
 *   those policies' action lists; `data-permissions.test.ts` reads the seed
 *   files and fails when the two differ.
 *
 * A role this table does not know (a custom role, or one newer than this
 * console) is not guessed at: the answer is then `unknown`, the button stays
 * enabled and the service decides, as it always does.
 */
import type { GrantSummary } from "@coa/control-plane-client";
import type { AppMessage } from "../i18n/appMessages";

/** Every action: the seed policies of these roles permit `action` unqualified. */
const ANY = "*" as const;

const READS = [
  "list",
  "query",
  "readMetric",
  "searchDocuments",
  "translateQuery",
  "traverseGraph",
  "viewNamespace",
] as const;

export const BUILT_IN_ROLE_ACTIONS: Readonly<
  Record<string, readonly string[] | typeof ANY>
> = {
  "platform-admin": ANY,
  "platform-viewer": [...READS, "viewOntology", "viewSource"],
  "namespace-creator": ["createNamespace"],
  "namespace-owner": ANY,
  "namespace-maintainer": ANY,
  "data-steward": [
    ...READS,
    "manageMetric",
    "manageOntology",
    "manageSource",
    "viewOntology",
    "viewSource",
  ],
  "data-analyst": [...READS],
  "ontology-analyst": [...READS, "viewOntology"],
  "mcp-service-reader": [
    "query",
    "searchDocuments",
    "traverseGraph",
    "viewNamespace",
    "viewOntology",
  ],
};

/** The platform roles: their grants name no namespace. */
const PLATFORM_ROLES = new Set([
  "platform-admin",
  "platform-viewer",
  "namespace-creator",
]);

/**
 * The actions a page asks about, by the service's own action names. Creating a
 * namespace is asked on no namespace in particular, so only a platform grant
 * answers it: a platform administrator's any-action policy, or the
 * namespace-creator role, which permits that one action. A namespace owner's
 * policy is about their own namespace.
 */
export type DataAction =
  | "createNamespace"
  | "manageNamespace"
  | "grantPermissions"
  | "manageSource"
  | "manageMetric"
  | "manageOntology"
  // Read by the roles that see source tables: exporting every metric with its
  // SQL is asked under it (`/export-osi`).
  | "viewSource";

export type DataPermission = "allowed" | "denied" | "unknown";

function isPlatformGrant(grant: GrantSummary): boolean {
  return !grant.namespaceId || grant.namespaceId === "GLOBAL";
}

function permits(role: string, action: string): boolean | undefined {
  if (!Object.prototype.hasOwnProperty.call(BUILT_IN_ROLE_ACTIONS, role))
    return undefined;
  const actions = BUILT_IN_ROLE_ACTIONS[role];
  return actions === ANY || actions.includes(action);
}

/**
 * Whether `grants` (the person's own, as the service listed them) include
 * `action`, on `namespaceId` for an action on a namespace.
 *
 * `unknown` while the grants are not known (`undefined`: still loading, or the
 * request failed) and whenever a role that could apply is not a built-in one.
 */
export function dataPermission(
  action: DataAction,
  grants: readonly GrantSummary[] | undefined,
  namespaceId?: string,
): DataPermission {
  if (!grants) return "unknown";
  const onPlatform = action === "createNamespace";
  let unknownRole = false;
  for (const grant of grants) {
    const role = grant.role ?? "";
    const platform = isPlatformGrant(grant);
    if (!platform && (onPlatform || grant.namespaceId !== namespaceId)) continue;
    if (platform && !PLATFORM_ROLES.has(role)) {
      // A platform grant of a role this console does not know.
      unknownRole = true;
      continue;
    }
    const verdict = permits(role, action);
    if (verdict === undefined) unknownRole = true;
    else if (verdict) return "allowed";
  }
  return unknownRole ? "unknown" : "denied";
}

/**
 * Where a reader is told why, instead of the control being left out.
 *
 * Two controls stay on the page, disabled, for somebody whose roles do not
 * include them:
 * - creating a namespace, on the list of namespaces: the button is how a
 *   newcomer learns that there is a role for it and whom to ask;
 * - changing a namespace's status, in the same list: it acts on the selected
 *   row, and the person may manage one namespace of the list and not another.
 *
 * And a form opened by its address (creating a namespace, connecting a source,
 * creating or changing a metric) is replaced by the sentence and a way back
 * (`components/ActionNotInRole`): nothing on the pages leads such a reader
 * there, and a form would be refused only when it is submitted.
 */
type Explained =
  | "createNamespace"
  | "manageNamespace"
  | "manageSource"
  | "manageMetric";

const DENIAL_REASONS: Readonly<Record<Explained, AppMessage>> = {
  createNamespace:
    "Creating a namespace takes the Namespace Creator role, which a platform administrator grants. If you need one, ask a platform administrator.",
  manageNamespace:
    "Your role in this namespace does not include changing its settings. If you need to, ask the namespace's owner.",
  manageSource:
    "Your role in this namespace does not include managing its data sources. If you need to, ask the namespace's owner.",
  manageMetric:
    "Your role in this namespace does not include creating or changing metrics. If you need to, ask the namespace's owner.",
};

/**
 * Why `action` is not the reader's: what is missing, and whom to ask.
 * Undefined for an action whose controls are only ever left out.
 */
export function denialReason(action: Explained): AppMessage;
export function denialReason(action: DataAction): AppMessage | undefined;
export function denialReason(action: DataAction): AppMessage | undefined {
  return (DENIAL_REASONS as Partial<Record<DataAction, AppMessage>>)[action];
}
