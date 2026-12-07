// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { Token } from "aws-cdk-lib";
import * as ssm from "aws-cdk-lib/aws-ssm";
import { Construct } from "constructs";
import { entryParameterNames } from "./entry-contract";

/**
 * `https://<api-id>.execute-api.<region>.<DNS suffix>/<stage>`. The VPC-endpoint
 * host form has `.vpce.` after the region and is not accepted.
 */
const EXECUTE_API_HOST_FORM =
  /^https:\/\/[a-z0-9]{6,32}\.execute-api\.[a-z0-9-]+\.(?!vpce\.)[a-z0-9-]+(\.[a-z0-9-]+)+\/[A-Za-z0-9_-]+\/?$/;

/** Addresses of the backends the entry forwards to. */
export interface EntryBackends {
  /**
   * Invoke URL of the private API through the `execute-api` VPC endpoint, stage
   * included, e.g. `https://<api-id>.execute-api.<region>.<suffix>/prod` (endpoint
   * with private DNS) or `https://<api-id>-<vpce-id>.execute-api.<region>.<suffix>/prod`.
   */
  readonly apiInvokeUrl?: string;
  /** ARN of the serve runtime. */
  readonly serveRuntimeArn?: string;
  /** ARN of the MCP runtime. */
  readonly mcpRuntimeArn?: string;
  /**
   * entry-iam mode (docs/cn/interfaces/api-auth.md §7.4): ARN of the API's
   * authorizer function. Without it `/api/` and `/files/` answer 503.
   *
   * Passing it marks this registration as one for entry-iam mode, in which
   * `apiInvokeUrl` MUST be the API's own host name,
   * `https://<api-id>.execute-api.<region>.<suffix>/<stage>` — the entry takes
   * the API id and the stage from it, and the `execute-api` interface endpoint
   * must have private DNS enabled for that name to resolve. A URL known at synth
   * that has another form is refused here.
   */
  readonly authorizerFunctionArn?: string;
  /** Name of the ontology artifacts bucket; without it tickets of store `ontology` answer 503. */
  readonly downloadBucketOntology?: string;
  /** Name of the metric OSI bucket; without it tickets of store `metric` answer 503. */
  readonly downloadBucketMetric?: string;
}

/**
 * Register backends with the entry by writing the SSM parameters it reads at run
 * time (second deployment phase). Each value may be registered from a different
 * stack; the entry picks a new or changed value up within a minute, without a
 * restart. A prefix whose parameter is absent answers 503.
 */
export function registerEntryBackends(
  scope: Construct,
  id: string,
  backends: EntryBackends,
): ssm.StringParameter[] {
  const names = entryParameterNames(scope);
  if (
    backends.authorizerFunctionArn !== undefined &&
    backends.apiInvokeUrl !== undefined &&
    !Token.isUnresolved(backends.apiInvokeUrl) &&
    !EXECUTE_API_HOST_FORM.test(backends.apiInvokeUrl)
  ) {
    throw new Error(
      "registerEntryBackends: in entry-iam mode apiInvokeUrl must be " +
        "https://<api-id>.execute-api.<region>.<suffix>/<stage> (enable private DNS on the execute-api " +
        `interface endpoint); got "${backends.apiInvokeUrl}"`,
    );
  }
  const entries: Array<[string, string, string | undefined, string]> = [
    [
      "ApiInvokeUrl",
      names.apiInvokeUrl,
      backends.apiInvokeUrl,
      "Private API invoke URL the COA entry forwards /api/ to",
    ],
    [
      "ServeRuntimeArn",
      names.serveRuntimeArn,
      backends.serveRuntimeArn,
      "Serve runtime the COA entry invokes for /agentcore/serve/",
    ],
    [
      "McpRuntimeArn",
      names.mcpRuntimeArn,
      backends.mcpRuntimeArn,
      "MCP runtime the COA entry invokes for /agentcore/mcp/",
    ],
    [
      "AuthorizerFunctionArn",
      names.authorizerFunctionArn,
      backends.authorizerFunctionArn,
      "API authorizer function the COA entry invokes for /api/ and /files/",
    ],
    [
      "DownloadBucketOntology",
      names.downloadBucketOntology,
      backends.downloadBucketOntology,
      "Bucket of download tickets of store ontology",
    ],
    [
      "DownloadBucketMetric",
      names.downloadBucketMetric,
      backends.downloadBucketMetric,
      "Bucket of download tickets of store metric",
    ],
  ];
  return entries
    .filter(([, , value]) => value !== undefined)
    .map(
      ([suffix, parameterName, value, description]) =>
        new ssm.StringParameter(scope, `${id}${suffix}`, {
          parameterName,
          stringValue: value as string,
          description,
        }),
    );
}
