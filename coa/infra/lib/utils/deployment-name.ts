// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Which deployment the app synthesizes.
 *
 * The deployments of one account and region are told apart by two names only:
 * the resource prefix and the environment name. The app has no default for
 * either. A synth or deploy that does not name both stops here, instead of
 * producing (or deploying over) the stacks of whichever deployment a default
 * would name.
 *
 * A name has one shape in every tool of the repository (the deploy scripts,
 * the wiring tool): a lower-case letter followed by lower-case letters and
 * digits. With no `-` or `_` in either name, `<prefix>-<env>-<name>` splits
 * one way only.
 *
 * The frozen environments are the repository's one list,
 * `platform/guard/frozen-environments.json` at the top of the checkout, the
 * list the deploy scripts ask (`platform/guard/frozen_guard.py`, whose
 * docstring has the rules). A listed prefix is frozen with its whole family
 * (`coa`, `coa-...`, `coa_...`). With an account in reach
 * (`CDK_DEFAULT_ACCOUNT` set, as in every deploy, diff and destroy) the app
 * refuses to synthesize one of them. Without an account nothing can be acted
 * on, so a credentialless synth of a listed prefix is still possible: the
 * unit tests and template comparisons use it.
 */

import * as fs from "fs";
import * as path from "path";
import { Node } from "constructs";
import { CTX_ENV, CTX_RESOURCE_PREFIX } from "../constants";

/** The two names of a deployment. */
export interface DeploymentName {
  readonly prefix: string;
  readonly envName: string;
}

/** The repository's list of frozen environments (`platform/guard`). */
export const FROZEN_ENVIRONMENTS_FILE = path.resolve(
  __dirname,
  "..",
  "..",
  "..",
  "..",
  "platform",
  "guard",
  "frozen-environments.json",
);

// The shapes of platform/guard/frozen_guard.py (COA_PREFIX, COA_ENV).
const PREFIX = /^[a-z][a-z0-9]{1,15}$/;
const PREFIX_RULE =
  "a lower-case letter, then lower-case letters and digits, 2 to 16 characters";
const ENV = /^[a-z][a-z0-9]{0,15}$/;
const ENV_RULE =
  "a lower-case letter, then lower-case letters and digits, 1 to 16 characters";

/**
 * The COA resource prefixes of the list, lower-cased. Throws on a list
 * that cannot be trusted: unreadable, malformed, or naming nothing.
 */
export function frozenPrefixes(
  file: string = FROZEN_ENVIRONMENTS_FILE,
): string[] {
  const name = path.basename(file);
  let data: unknown;
  try {
    data = JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (error) {
    throw new Error(`${name} cannot be read (${(error as Error).message})`);
  }
  const prefixes = (data as { coa?: { prefixes?: unknown } } | null)?.coa
    ?.prefixes;
  if (
    !Array.isArray(prefixes) ||
    prefixes.length === 0 ||
    !prefixes.every((p) => typeof p === "string" && p !== "" && p === p.trim())
  ) {
    // A truncated list must not read as "nothing is frozen".
    throw new Error(`${name}: coa.prefixes is missing or empty`);
  }
  return (prefixes as string[]).map((p) => p.toLowerCase());
}

/**
 * Whether `prefix` is a listed prefix or of its family: `<listed>`, `<listed>-...`
 * or `<listed>_...`, whatever the case (`coa_prefix_frozen` in frozen_guard.py).
 */
export function isFrozen(prefix: string, livePrefixes: string[]): boolean {
  const text = prefix.toLowerCase();
  return livePrefixes.some(
    (live) =>
      text === live ||
      text.startsWith(`${live}-`) ||
      text.startsWith(`${live}_`),
  );
}

/** Options of {@link requireDeploymentName}; the defaults are what the app uses. */
export interface DeploymentNameOptions {
  /** Whether an AWS account is in reach. Default: `CDK_DEFAULT_ACCOUNT` is set. */
  readonly accountBound?: boolean;
  /** The list of frozen environments. Default: {@link FROZEN_ENVIRONMENTS_FILE}. */
  readonly frozenList?: string;
}

/**
 * The deployment named in the CDK context (`resource_prefix`, `env`).
 *
 * Throws when either name is missing, empty or not a deployable name, and,
 * with an account in reach, when the prefix is a frozen environment's or
 * of its family, or the list of those cannot be read.
 */
export function requireDeploymentName(
  node: Node,
  options: DeploymentNameOptions = {},
): DeploymentName {
  const given = (key: string): string => {
    const value: unknown = node.tryGetContext(key);
    return typeof value === "string" ? value : "";
  };
  const prefix = given(CTX_RESOURCE_PREFIX);
  const envName = given(CTX_ENV);
  const missing = [
    ...(prefix ? [] : [CTX_RESOURCE_PREFIX]),
    ...(envName ? [] : [CTX_ENV]),
  ];
  if (missing.length > 0) {
    throw new Error(
      `No deployment was named (missing context: ${missing.join(", ")}). ` +
        `Pass --context ${CTX_RESOURCE_PREFIX}=<prefix> --context ${CTX_ENV}=<env>: ` +
        "the app has no default prefix or environment, because the deployments " +
        "of an account are told apart by these two names only. " +
        "scripts/deploy.sh passes both (SCL_PREFIX and its first argument).",
    );
  }
  const accountBound =
    options.accountBound ?? !!process.env.CDK_DEFAULT_ACCOUNT;
  if (accountBound) {
    const file = options.frozenList ?? FROZEN_ENVIRONMENTS_FILE;
    let live: string[];
    try {
      live = frozenPrefixes(file);
    } catch (error) {
      throw new Error(
        "The list of frozen environments cannot be read " +
          `(${(error as Error).message}), so no deployment can be told from them.`,
      );
    }
    // The family first: 'coa-x1' is refused for what it is, not for its hyphen.
    if (isFrozen(prefix, live)) {
      throw new Error(
        `${CTX_RESOURCE_PREFIX}='${prefix}' belongs to a frozen live environment or to its family ` +
          `('<prefix>', '<prefix>-...', '<prefix>_...'; ${path.basename(file)}), whatever ${CTX_ENV} is, ` +
          "and an AWS account is in reach (CDK_DEFAULT_ACCOUNT is set). " +
          "This repository does not act on it.",
      );
    }
  }
  if (!PREFIX.test(prefix)) {
    throw new Error(
      `${CTX_RESOURCE_PREFIX}='${prefix}' is not a valid resource prefix (${PREFIX_RULE}).`,
    );
  }
  if (!ENV.test(envName)) {
    throw new Error(
      `${CTX_ENV}='${envName}' is not a valid environment name (${ENV_RULE}).`,
    );
  }
  return { prefix, envName };
}
