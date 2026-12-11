// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Who invokes the serve runtime (the Context Manager).
 *
 * Inbound to that runtime is IAM, so an identity policy with
 * `bedrock-agentcore:InvokeAgentRuntime` on it - or on every runtime of the
 * account - is all a role needs to reach it. Its resource policy closes that:
 * it admits the roles recorded here and denies everybody else
 * (`scripts/cn_serve_runtime_policy.py`; an operator's script, because the
 * CloudFormation type for a runtime's resource policy is not registered in
 * `aws-cn`).
 *
 * The roles are recorded by the stack that grants them the invocation, one
 * parameter per stack ("group"), under the environment's own name:
 *
 *     /<prefix>/<env>/serve/callers/entry        the entry's task role
 *     /<prefix>/<env>/serve/callers/data-layer   the data-layer API function's role
 *     /<prefix>/<env>/serve/callers/mcp          the MCP runtime's role
 *     /<prefix>/<env>/serve/callers/mcp-service  the role of every service runtime;
 *                                                only where a service identity is
 *                                                configured
 *
 * The value is the role ARNs, comma-separated. The script requires the first
 * three and refuses to write a policy when one is missing: a policy that
 * leaves a caller out makes that caller's every data query fail. The fourth is
 * written by the same stack as the third, so where the third is there and the
 * fourth is not, no service runtime exists. (It is a parameter of its own so
 * that configuring a service identity adds resources to the MCP stack and
 * changes none.)
 *
 * A stack that gives another role the invocation of the serve runtime must
 * record it here (a new group, or one more ARN in its group);
 * `test/serve-callers.test.ts` fails on a grant whose role is in no group.
 */

import * as cdk from "aws-cdk-lib";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { Construct } from "constructs";
import { resolveContext } from "../context";

export const SERVE_CALLER_GROUPS = [
  "entry",
  "data-layer",
  "mcp",
  "mcp-service",
] as const;
export type ServeCallerGroup = (typeof SERVE_CALLER_GROUPS)[number];

/** `/<prefix>/<env>/serve/callers/<group>`. */
export function serveCallersParameterName(
  scope: Construct,
  group: ServeCallerGroup,
): string {
  const { ssmPrefix, envName } = resolveContext(scope.node);
  return `${ssmPrefix}/${envName}/serve/callers/${group}`;
}

/**
 * Record `roleArns` as the callers of the serve runtime in `group`. Called
 * once per group, by the stack that grants those roles the invocation.
 */
export function registerServeCallers(
  scope: Construct,
  id: string,
  group: ServeCallerGroup,
  roleArns: string[],
): ssm.StringParameter {
  if (roleArns.length === 0) {
    throw new Error(`registerServeCallers(${group}): no role given`);
  }
  return new ssm.StringParameter(scope, id, {
    parameterName: serveCallersParameterName(scope, group),
    stringValue:
      roleArns.length === 1 ? roleArns[0] : cdk.Fn.join(",", roleArns),
    description:
      "Roles that invoke the serve runtime (read by cn_serve_runtime_policy.py)",
  });
}
