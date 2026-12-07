// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import type { AppMessage } from "../i18n/appMessages";

type Translate = (message: AppMessage) => string;

/**
 * The built-in roles, by the role id the API returns. The API also returns a
 * name and a description, but only in English (they are stored with the role);
 * for these ids the console says them in its own language. The English text
 * here is what the deployment seeds, so the English console reads what the API
 * returns. `allows` is the console's own sentence for somebody who meets the role
 * for the first time: what its holder can do and what stays withheld, read off
 * the role's seed policy (the action lists in `data-permissions.ts`). A role that is not listed (a custom one, or one newer than this
 * console) is shown as the API gave it, and so is every role in English: where
 * the catalogue has no other wording than the key, the API's own text wins.
 */
const BUILT_IN_ROLES: Readonly<
  Record<
    string,
    { name: AppMessage; description: AppMessage; allows: AppMessage }
  >
> = {
  "platform-admin": {
    name: "Platform Admin",
    description: "Full access to all resources across all namespaces",
    allows:
      "Everything in the data service: reads and changes every namespace, creates and deletes namespaces, and grants or revokes every role, platform roles included.",
  },
  "platform-viewer": {
    name: "Platform Viewer",
    description: "Read-only access across all namespaces",
    allows:
      "Reads every namespace: its sources, ontology, metrics and who holds which role, and asks questions in any of them. Changes nothing and grants no role.",
  },
  "namespace-creator": {
    name: "Namespace Creator",
    description:
      "Create namespaces and own the ones created, up to the limit the grant states. No access to namespaces owned by others, and no platform administration",
    allows:
      "Creates namespaces, up to the number the grant states, and is the owner of each one created. Reaches no namespace that belongs to somebody else.",
  },
  "namespace-owner": {
    name: "Namespace Owner",
    description: "Full control within a namespace",
    allows:
      "Everything inside this namespace: connects and reviews sources, builds the ontology, defines metrics, asks questions, opens it to Agents, deletes it, and decides who holds a role here.",
  },
  "namespace-maintainer": {
    name: "Namespace Maintainer",
    description: "Full control within a namespace",
    allows:
      "Everything inside this namespace, the same as its owner: sources, ontology, metrics, questions, opening it to Agents, and who holds a role here.",
  },
  "data-steward": {
    name: "Data Steward",
    description:
      "Manage data sources, ontologies, metrics, and documents within a namespace",
    allows:
      "Manages this namespace's sources, ontology and metrics, and asks questions here. Grants no role and does not change the namespace's own settings.",
  },
  "data-analyst": {
    name: "Data Analyst",
    description: "Query and read access within a namespace",
    allows:
      "Asks questions in this namespace (in the Playground, or through an Agent) and reads the answers, the metrics and their own query history. Source tables, columns, the ontology and the generated SQL are withheld.",
  },
  "ontology-analyst": {
    name: "Ontology Analyst",
    description:
      "Query and read access within a namespace, with the ontology in view: classes and properties, generated SPARQL, graph entities and relationships. Read-only; source tables and generated SQL stay withheld",
    allows:
      "Asks questions in this namespace like a data analyst, and also sees how the data is modelled: the ontology's classes and properties, the generated SPARQL, the graph's entities. Source tables and the generated SQL are withheld.",
  },
  "mcp-service-reader": {
    name: "MCP Service Reader",
    description:
      "Read-only use of the six MCP tools by a service identity. Granting it shares the namespace with everyone who can use the gateway that calls the service runtime, outside per-user restrictions",
    allows:
      "For a service identity, not for a person: an Agent's service uses this namespace's tools, read-only.",
  },
};

/** The catalogue's wording, unless it is the English key itself and the API said something. */
function translated(
  message: AppMessage,
  fromApi: string | undefined,
  t: Translate,
): string {
  const text = t(message);
  return text === message && fromApi ? fromApi : text;
}

/** The name to show for a role: the console's own for a built-in role, else the API's, else the id. */
export function localizeRoleName(
  roleId: string | undefined,
  name: string | undefined,
  t: Translate,
): string {
  const builtIn = roleId ? BUILT_IN_ROLES[roleId] : undefined;
  if (builtIn) return translated(builtIn.name, name, t);
  return name || roleId || "—";
}

/**
 * The name to show for the role a grant names, on a page that also lists the
 * roles: the list's name once the list has answered, and before that (or for a
 * role the list does not carry) the console's own name for a built-in role.
 * The grants arrive before the roles do, and a row that has only the list to
 * go by shows the role's id until then.
 */
export function grantRoleName(
  roleId: string | undefined,
  listed: ReadonlyMap<string, string>,
  t: Translate,
): string {
  if (!roleId) return "—";
  return listed.get(roleId) ?? localizeRoleName(roleId, undefined, t);
}

/** The description to show for a role, by the same rule; undefined when there is none. */
export function localizeRoleDescription(
  roleId: string | undefined,
  description: string | undefined,
  t: Translate,
): string | undefined {
  const builtIn = roleId ? BUILT_IN_ROLES[roleId] : undefined;
  if (builtIn) return translated(builtIn.description, description, t);
  return description || undefined;
}

/**
 * What a built-in role lets its holder do, in one sentence; undefined for a
 * role the console has no sentence for (a custom one, or one newer than this
 * console), which is then shown by its name alone.
 */
export function localizeRoleAllows(
  roleId: string | undefined,
  t: Translate,
): string | undefined {
  const builtIn = roleId ? BUILT_IN_ROLES[roleId] : undefined;
  return builtIn ? t(builtIn.allows) : undefined;
}

/** The ids of the roles the console has its own wording for. */
export const BUILT_IN_ROLE_IDS: readonly string[] = Object.keys(BUILT_IN_ROLES);
