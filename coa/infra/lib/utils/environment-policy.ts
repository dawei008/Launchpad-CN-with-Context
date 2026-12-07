// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * What a deployment does with its data and its request logs, stated explicitly.
 *
 * The environment name (`env`) is a name and nothing else: it goes into resource
 * names and tags. No file may compare it with a literal to pick a behaviour.
 * Whatever could follow from the environment being called `prod` or
 * `dev` is a context key here, with the safe value as the default
 * (test/utils/environment-policy.test.ts fails on a new comparison):
 *
 *   data_retention   retain (default) | ephemeral     SCL_DATA_RETENTION
 *   api_data_trace   false (default)  | true          SCL_API_DATA_TRACE
 *
 * `retain`: every resource that holds data stays when its stack is deleted or
 * the resource is replaced, and has deletion protection where the service
 * offers it. `ephemeral` is for a probe or trial deployment that is meant to be
 * thrown away: the data goes with the stack. It has to be asked for; a
 * deployment that sets nothing keeps its data.
 *
 * The retain policy is CloudFormation's `RetainExceptOnCreate`: a resource
 * whose own creation is rolled back (a first deployment that fails) is deleted
 * with the rollback, because it is empty and its fixed name would make the
 * retry fail; once created it is kept.
 *
 * Deletion protection is NOT in the template of a deployment that keeps its
 * data. A protected table or database cannot be deleted by anyone, the
 * rollback of a failed first creation included: the stack would stop in
 * ROLLBACK_FAILED with a half-made database behind it. It is turned on, and
 * checked, once the stacks exist: `scripts/cn_data_protection.py --enable`,
 * the step after every deploy. An
 * ephemeral deployment says `false` in the template, so that redeploying a
 * kept deployment as ephemeral turns the protection off again.
 *
 * Termination protection of the stacks that hold a table or a database
 * ({@link DATA_STACKS}) IS stated, in the stack definition: on in a deployment
 * that keeps its data, off in an ephemeral one. It is a property of the stack,
 * not of its template, and the CDK CLI sets it to what the definition says on
 * every deploy: a stack that says nothing is set to off, which would undo the
 * protection an operator turned on by hand.
 *
 * The shell twin is in scripts/lib/cdk-context.sh, which forwards the two
 * `SCL_*` variables. CDK context is not persisted between deploys, so a deploy
 * that leaves the variable out is a `retain` deploy.
 */

import * as cdk from "aws-cdk-lib";
import { IConstruct, Node } from "constructs";

/** CDK context key: `retain` (default) or `ephemeral`. */
export const CTX_DATA_RETENTION = "data_retention";
/** CDK context key: log full request and response bodies of the REST API. Default false. */
export const CTX_API_DATA_TRACE = "api_data_trace";

export type DataRetentionMode = "retain" | "ephemeral";

const DATA_RETENTION_MODES: readonly DataRetentionMode[] = [
  "retain",
  "ephemeral",
];

/** How the deployment's data-bearing resources are created. */
export interface DataRetention {
  readonly mode: DataRetentionMode;
  /** `mode === "retain"`. */
  readonly retain: boolean;
  /** `RETAIN_ON_UPDATE_OR_DELETE`, or `DESTROY` in an ephemeral deployment. */
  readonly removalPolicy: cdk.RemovalPolicy;
  /**
   * What the TEMPLATE says about deletion protection, for resources that have
   * the property (tables, databases): left out (`undefined`) in a deployment
   * that keeps its data, where the step after the deploy turns it on once the
   * stack exists; `false` in an ephemeral one.
   */
  readonly templateDeletionProtection: false | undefined;
  /** Empty a bucket when its stack is deleted. Only in an ephemeral deployment. */
  readonly autoDeleteObjects: boolean;
  /**
   * Termination protection of the stacks that hold a table or a database
   * ({@link DATA_STACKS}): on in a deployment that keeps its data, off in an
   * ephemeral one, which has to be removable as it is.
   */
  readonly stackTerminationProtection: boolean;
}

function contextText(node: Node, key: string): string | undefined {
  const raw: unknown = node.tryGetContext(key);
  if (raw === undefined || raw === null) return undefined;
  const text = String(raw).trim();
  return text === "" ? undefined : text;
}

/**
 * Resolve `data_retention`. Unset means `retain`. Throws at synth on any other
 * value than the two modes, so a misspelt `ephemeral` cannot be read as either.
 */
export function resolveDataRetention(node: Node): DataRetention {
  const text = contextText(node, CTX_DATA_RETENTION);
  const mode = (text ?? "retain").toLowerCase() as DataRetentionMode;
  if (!DATA_RETENTION_MODES.includes(mode)) {
    throw new Error(
      `${CTX_DATA_RETENTION} must be one of ${DATA_RETENTION_MODES.join(", ")}, got "${text}"`,
    );
  }
  const retain = mode === "retain";
  return {
    mode,
    retain,
    removalPolicy: retain
      ? cdk.RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE
      : cdk.RemovalPolicy.DESTROY,
    templateDeletionProtection: retain ? undefined : false,
    autoDeleteObjects: !retain,
    stackTerminationProtection: retain,
  };
}

/**
 * The stacks that hold a table or a database, by the last part of their name
 * (`<prefix>-<env>-<name>`). test/environment-policy-app.test.ts compares the
 * list with the synthesized app; scripts/destroy.sh and the deploy runbook's
 * preflight (integration/deploy) know the same eight.
 */
export const DATA_STACKS = [
  "identity",
  "storage",
  "authnz",
  "namespace",
  "sources",
  "serve",
  "metric-service",
  "ontology",
] as const;

/**
 * State the termination protection of the app's data stacks: on when the
 * deployment keeps its data, off when it is ephemeral. Call it once every
 * stack is constructed. Returns the names of the stacks it set.
 *
 * Stated either way, never left out: the CDK CLI sets a stack's termination
 * protection to the definition's value on every deploy, so redeploying a kept
 * deployment as ephemeral turns it off, and no deploy turns it off by default.
 * It is not in the template: setting it changes no resource.
 *
 * A stack of the list that this app does not create is skipped (the identity
 * stack exists only with the self-hosted identity provider).
 */
export function applyStackTerminationProtection(
  app: IConstruct,
  stackPrefix: string,
): string[] {
  const { stackTerminationProtection } = resolveDataRetention(app.node);
  const set: string[] = [];
  for (const name of DATA_STACKS) {
    const stack = app.node.tryFindChild(`${stackPrefix}-${name}`);
    if (stack instanceof cdk.Stack) {
      stack.terminationProtection = stackTerminationProtection;
      set.push(stack.stackName);
    }
  }
  return set;
}

/**
 * Whether a removal policy keeps the resource itself (a snapshot does not).
 * For a construct that takes a `removalPolicy` override: deletion protection
 * follows the policy in force, not the deployment's default.
 */
export function keepsResource(policy: cdk.RemovalPolicy): boolean {
  return (
    policy === cdk.RemovalPolicy.RETAIN ||
    policy === cdk.RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE
  );
}

/** `removalPolicy` and `autoDeleteObjects` for an `s3.Bucket`, to spread into its props. */
export function bucketRetention(node: Node): {
  removalPolicy: cdk.RemovalPolicy;
  autoDeleteObjects: boolean;
} {
  const { removalPolicy, autoDeleteObjects } = resolveDataRetention(node);
  return { removalPolicy, autoDeleteObjects };
}

function contextBoolean(node: Node, key: string, fallback: boolean): boolean {
  const text = contextText(node, key);
  if (text === undefined) return fallback;
  switch (text.toLowerCase()) {
    case "true":
    case "on":
    case "yes":
    case "1":
      return true;
    case "false":
    case "off":
    case "no":
    case "0":
      return false;
    default:
      throw new Error(`${key} must be true or false, got "${text}"`);
  }
}

/**
 * Resolve `api_data_trace`: whether the REST API's stage logs the full request
 * and response of every call (headers, tokens and payloads included). Off
 * unless asked for, whatever the environment is called.
 */
export function resolveApiDataTrace(node: Node): boolean {
  return contextBoolean(node, CTX_API_DATA_TRACE, false);
}

/**
 * Refuse a lab switch (one that turns a safeguard off) unless the deployment is
 * declared ephemeral. Call it when the switch is turned on.
 *
 * A deployment that keeps its data is one with real users, and the template is
 * the last place such a switch can be stopped by review rather than by an alarm.
 */
export function assertLabSwitchAllowed(node: Node, what: string): void {
  if (resolveDataRetention(node).retain) {
    throw new Error(
      `${what} is a lab switch and is accepted only in a deployment declared ` +
        `ephemeral (${CTX_DATA_RETENTION}=ephemeral); this one keeps its data ` +
        `(${CTX_DATA_RETENTION}=retain, the default).`,
    );
  }
}
