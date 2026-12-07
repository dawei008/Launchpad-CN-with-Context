// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import * as fs from "fs";
import * as cdk from "aws-cdk-lib";
import * as ssm from "aws-cdk-lib/aws-ssm";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as s3deploy from "aws-cdk-lib/aws-s3-deployment";
import { entryRuntimeConfig } from "../../constructs/cn/entry";
import { Construct } from "constructs";
import { RuntimeConfig } from "@coa/shared";
import { SCLStack } from "../../constructs/scl-stack";
import { resolveContext } from "../../context";
import { fromRoot } from "../../paths";
import { graphSourcesEnabled } from "../../utils/graph-sources";

/**
 * Read the version from the repository's VERSION file, one level above this
 * product (the single source both products share; `tools/release/version.py`
 * there keeps the manifests equal to it).
 * Written to runtime-config.json so a reader of the deployment's description
 * sees the deployed version. Returns undefined if the file is missing so a
 * deploy is never blocked on it.
 */
export function readRepoVersion(
  versionFile: string = fromRoot("..", "VERSION"),
): string | undefined {
  try {
    return fs.readFileSync(versionFile, "utf-8").trim() || undefined;
  } catch {
    return undefined;
  }
}

/**
 * Assemble the {@link RuntimeConfig} written to `runtime-config.json`. Optional
 * fields are omitted (not emitted as `undefined`) so a missing apiEndpoint,
 * serveRuntimeArn, or version leaves no key behind — a reader treats an
 * absent key and an absent value identically. Pure and exported so the
 * include/omit behavior is unit-testable without a synth.
 */
export function buildRuntimeConfig(args: {
  region: string;
  stage: string;
  authority: string;
  clientId: string;
  apiEndpoint?: string;
  serveRuntimeArn?: string;
  mcpRuntimeArn?: string;
  version?: string;
  graphSourcesEnabled?: boolean;
  queryTraceHistoryEnabled?: boolean;
}): RuntimeConfig {
  const {
    region,
    stage,
    authority,
    clientId,
    apiEndpoint,
    serveRuntimeArn,
    mcpRuntimeArn,
    version,
    graphSourcesEnabled,
    queryTraceHistoryEnabled,
  } = args;
  return {
    region,
    stage,
    authority,
    clientId,
    ...(apiEndpoint && { apiEndpoint }),
    ...(serveRuntimeArn && { serveRuntimeArn }),
    ...(mcpRuntimeArn && { mcpRuntimeArn }),
    ...(version && { version }),
    // Written only when on, so an off deployment's runtime-config is unchanged.
    ...(graphSourcesEnabled === true && { graphSourcesEnabled }),
    // The "Query history" page (query_trace_history): written only when on.
    ...(queryTraceHistoryEnabled === true && { queryTraceHistoryEnabled }),
  };
}

/**
 * Key prefix of the site bucket that the deployment never writes or prunes:
 * the optional sample questions of a namespace, which an operator puts there
 * (`questions/<namespaceId>.json`; the entry serves them at `/questions/`).
 */
export const OPERATOR_FILES_PATTERN = "questions/*";

export interface EntryFilesStackProps extends cdk.StackProps {
  /** Backend API endpoint URL. */
  readonly apiEndpoint?: string;
  /**
   * Directory of files to publish as they are, laid out as the bucket is:
   * the MCP proxy's source bundle under `downloads/` (`Paths.mcpProxyBundle`,
   * written by the `coa-mcp-proxy` build). Absent in a synth from an unbuilt
   * checkout.
   */
  readonly publicFilesPath?: string;
  /** AgentCore Runtime ARN for SSE streaming queries. */
  readonly serveRuntimeArn?: string;
  /**
   * Site bucket of the unified entry. The stack deploys the public files and
   * `runtime-config.json` into it, and the entry serves them from there.
   */
  readonly entrySiteBucket: s3.IBucket;
}

/**
 * The public files of the unified entry.
 *
 * The entry has no web application: the product's pages are part of the
 * Launchpad console. What this stack puts into the entry's site bucket is
 * what the entry offers without a sign-in:
 *
 * - `runtime-config.json`: the deployment's description (region, environment,
 *   issuer, the API and runtime endpoints as paths of the entry, the two
 *   runtime ARNs, the version), written at deploy time. Tools read it to
 *   learn which deployment an address is (the acceptance runner refuses to
 *   act on an address that does not say it is the deployment it was given).
 * - `downloads/`: the MCP proxy's source bundle and its checksum, linked from
 *   the console's MCP page.
 *
 * The stack creates no bucket and no distribution of its own. Its name ends
 * in `-web` although it publishes no web application: a stack cannot be
 * renamed, so another name would delete a deployed environment's stack and
 * create another.
 */
export class EntryFilesStack extends SCLStack {
  constructor(scope: Construct, id: string, props: EntryFilesStackProps) {
    super(scope, id, props);

    const { ssmPrefix } = resolveContext(this.node);

    // IdP issuer/client ID via SSM (avoids a cross-stack export on the auth
    // stack — see idp-authentication-stack.ts for the writer).
    const authority = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/issuer`,
    );
    const clientId = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/userpool-client-id`,
    );

    // MCP Server AgentCore Runtime ARN, published by the MCP stack
    // (mcp-stack.ts's McpRuntimeArnParam). Read via SSM to avoid a cross-stack
    // export/import cycle — the web stack is constructed before the MCP stack
    // in bin/app.ts, but an explicit addDependency(mcp) there orders the
    // deploy so this parameter exists when runtime-config.json is written.
    const mcpRuntimeArn = ssm.StringParameter.valueForStringParameter(
      this,
      `${ssmPrefix}/mcp/runtime-arn`,
    );

    const runtimeConfig = buildRuntimeConfig({
      region: this.region,
      stage: this.envName,
      authority,
      clientId,
      apiEndpoint: props.apiEndpoint,
      serveRuntimeArn: props.serveRuntimeArn,
      mcpRuntimeArn,
      version: readRepoVersion(),
      graphSourcesEnabled: graphSourcesEnabled(this.node),
      queryTraceHistoryEnabled: this.switches.queryTraceHistory,
    });

    // Served by the entry, on the entry's own origin: the API and the two
    // runtimes are paths of that origin (docs/cn/interfaces/entry.md §9).
    new s3deploy.BucketDeployment(this, "EntrySiteDeployment", {
      destinationBucket: props.entrySiteBucket,
      // The bucket holds what this deployment publishes and nothing else of
      // its own: any other object in it is removed. Without the public files
      // only the runtime config is deployed (a synth from an unbuilt
      // checkout): do not then delete the downloads that are in the bucket.
      prune: props.publicFilesPath !== undefined,
      // Never uploaded, and so never pruned either: an operator's files.
      exclude: [OPERATOR_FILES_PATTERN],
      sources: [
        ...(props.publicFilesPath
          ? [s3deploy.Source.asset(props.publicFilesPath)]
          : []),
        s3deploy.Source.jsonData("runtime-config.json", {
          ...runtimeConfig,
          ...entryRuntimeConfig(),
        }),
      ],
    });
  }
}
