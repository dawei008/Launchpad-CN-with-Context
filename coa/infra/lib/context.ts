// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { createHash } from "node:crypto";

import * as cdk from "aws-cdk-lib";
import { Construct, Node } from "constructs";
import {
  CTX_RESOURCE_PREFIX,
  CTX_ENV,
  CTX_PROJECT_TAG,
  CTX_GRAPH_BASE_URI,
  CTX_EVENT_SOURCE_PREFIX,
  CTX_LAMBDA_RESERVED_CONCURRENCY,
  CTX_PREFER_IPV4,
  DEFAULT_RESOURCE_PREFIX,
  DEFAULT_ENV,
  DEFAULT_PROJECT_TAG,
  DEFAULT_GRAPH_BASE_URI,
  DEFAULT_URN_PREFIX,
  DEFAULT_VOCAB_PREFIX,
  DEFAULT_DZ_TYPE_PREFIX,
  DEFAULT_LAMBDA_RESERVED_CONCURRENCY,
} from "./constants";
import { partitionOf } from "./utils/partition";

/** Resolved context values available to any stack or construct. */
export interface ResolvedContext {
  readonly prefix: string;
  readonly envName: string;
  readonly projectTag: string;
  readonly ssmPrefix: string;
  /** Base authority for knowledge-graph IRIs (e.g. "http://coa.amazon.com"). */
  readonly graphBaseUri: string;
  /** URN scheme prefix (e.g. "coa" → urn:coa:...). */
  readonly urnPrefix: string;
  /** RDF vocab short prefix (e.g. "coa" → coa:isMapped). */
  readonly vocabPrefix: string;
  /**
   * EventBridge source prefix. Tracks `resource_prefix` so co-located
   * deployments don't cross-trigger on the shared account-global bus
   * (e.g. "scl" → scl.ontology). Override with `event_source_prefix`.
   */
  readonly eventSourcePrefix: string;
  /** DataZone type name prefix in PascalCase (e.g. "Coa" → CoaTableMetadata). */
  readonly dzTypePrefix: string;
}

/**
 * Read resource_prefix and env from CDK context. In the app both are always
 * there: `bin/app.ts` refuses to synthesize without them
 * (`utils/deployment-name.ts`). The fallbacks are for a construct synthesized
 * on its own, as the unit tests of single stacks do.
 */
export function resolveContext(node: Node): ResolvedContext {
  const prefix =
    (node.tryGetContext(CTX_RESOURCE_PREFIX) as string) ??
    DEFAULT_RESOURCE_PREFIX;
  const envName = (node.tryGetContext(CTX_ENV) as string) ?? DEFAULT_ENV;
  const projectTag =
    (node.tryGetContext(CTX_PROJECT_TAG) as string) ?? DEFAULT_PROJECT_TAG;
  const graphBaseUri =
    (node.tryGetContext(CTX_GRAPH_BASE_URI) as string) ??
    DEFAULT_GRAPH_BASE_URI;
  // The default bus is account-global, so the event source tracks `prefix`
  // to keep two deployments' rules from matching each other's events. Override
  // with `event_source_prefix` for deliberate cross-deployment interop.
  const eventSourcePrefix =
    (node.tryGetContext(CTX_EVENT_SOURCE_PREFIX) as string) ?? prefix;
  // Written into Neptune RDF and DataZone metadata, so these must not change
  // with `prefix`; see BRAND in libs/ts-shared/src/constants.ts.
  const urnPrefix = DEFAULT_URN_PREFIX;
  const vocabPrefix = DEFAULT_VOCAB_PREFIX;
  const dzTypePrefix = DEFAULT_DZ_TYPE_PREFIX;
  return {
    prefix,
    envName,
    projectTag,
    ssmPrefix: `/${prefix}`,
    graphBaseUri,
    urnPrefix,
    vocabPrefix,
    eventSourcePrefix,
    dzTypePrefix,
  };
}

/** Return `{prefix}-{env}-{name}`. */
export function prefixed(node: Node, name: string): string {
  const { prefix, envName } = resolveContext(node);
  return `${prefix}-${envName}-${name}`;
}

/**
 * ARN of the platform Lambda named `prefixed(name)` in the caller's account and
 * region. Lets a stack address another stack's function by its fixed name,
 * without the cross-stack reference (and dependency) that `functionArn` brings.
 */
export function prefixedLambdaArn(scope: Construct, name: string): string {
  return cdk.Stack.of(scope).formatArn({
    service: "lambda",
    resource: "function",
    resourceName: prefixed(scope.node, name),
    arnFormat: cdk.ArnFormat.COLON_RESOURCE_NAME,
  });
}

/**
 * Resource-tag key that binds a resource the platform reads, but does not own,
 * to the namespaces entitled to it — today a JDBC source's credential secret,
 * tagged `{prefix}:namespace = "<namespaceId> [<namespaceId> ...]"`.
 *
 * Carries `prefix` (not the static brand) for the same reason `eventSourcePrefix`
 * does: the resource being tagged is account-global and therefore shared, so two
 * deployments co-located in one account must bind independently. A secret
 * onboarded to `scl` is not readable by a `coa` deployment, whose IAM conditions
 * name their own key.
 *
 * Single source of truth for the synth side. The runtime derives the same key
 * from `RESOURCE_TAG_PREFIX` (see `namespace_tag_key()` in
 * libs/common/src/coa_common/constants.py) — the two must agree exactly or registration writes
 * a tag the IAM conditions cannot match.
 */
export function namespaceTagKey(node: Node): string {
  return `${resolveContext(node).prefix}:namespace`;
}

/**
 * Resolve the `lambda_reserved_concurrency` context value shared by the VKG
 * reload and doc-preprocessing Lambdas.
 *
 * Returns the reserved-concurrency count to apply, or `undefined` meaning "do
 * not reserve" (pass straight to `reservedConcurrentExecutions` — CDK omits the
 * property when it is `undefined`). A value of `0` maps to `undefined` so that
 * on reduced-quota accounts the reservation can be disabled without CDK
 * rejecting a literal `0` reservation.
 *
 * Throws at synth unless the value is a non-negative integer.
 */
export function resolveLambdaReservedConcurrency(
  node: Node,
): number | undefined {
  const raw: unknown = node.tryGetContext(CTX_LAMBDA_RESERVED_CONCURRENCY);
  const value = Number(raw ?? DEFAULT_LAMBDA_RESERVED_CONCURRENCY);
  if (!Number.isInteger(value) || value < 0) {
    throw new Error(
      `${CTX_LAMBDA_RESERVED_CONCURRENCY} must be a non-negative integer, got: ${String(raw)}`,
    );
  }
  return value === 0 ? undefined : value;
}

/**
 * Resolve the `prefer_ipv4` context value into the Docker build args for the
 * Python images that run in the VPC subnets (`PREFER_IPV4` in each Dockerfile).
 *
 * On by default: harmless where IPv4 works, and in a dual-stack subnet without
 * IPv6 egress to AWS it stops IPv6-first connects from stalling long enough to
 * expire a request's SigV4 signature. Accepts a boolean (cdk.json) or the
 * string "true"/"false" (the CLI `--context` bridge) and throws at synth time
 * on anything else.
 *
 * Call it on every path, so an invalid value fails synth even when the stack
 * uses a pre-built image. Pass `prebuiltImageContextKey` (the `*_image_uri`
 * key) when it does: that image was built without these args and keeps the
 * Dockerfile default, so `prefer_ipv4=false` cannot reach it, and synth warns
 * instead of ignoring the value silently.
 */
export function resolvePreferIpv4BuildArgs(
  scope: Construct,
  prebuiltImageContextKey?: string,
): Record<string, string> {
  const raw: unknown = scope.node.tryGetContext(CTX_PREFER_IPV4);
  const value = String(raw ?? true);
  if (value !== "true" && value !== "false") {
    throw new Error(
      `${CTX_PREFER_IPV4} must be true or false, got: ${String(raw)}`,
    );
  }
  if (prebuiltImageContextKey && value === "false") {
    cdk.Annotations.of(scope).addWarningV2(
      `coa:preferIpv4Ignored.${prebuiltImageContextKey}`,
      `${CTX_PREFER_IPV4}=false has no effect on the pre-built image from ` +
        `${prebuiltImageContextKey}: it keeps the Dockerfile default and ` +
        "prefers IPv4. Build that image with --build-arg PREFER_IPV4=false " +
        "to keep the IPv6-first order.",
    );
  }
  return { PREFER_IPV4: value };
}
