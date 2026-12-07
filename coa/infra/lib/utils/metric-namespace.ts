// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * CloudWatch namespaces of the metrics the platform publishes itself.
 *
 * A namespace is account- and region-wide, so a fixed one (`COA` plus the
 * component) is shared by every deployment in the account: an alarm on a metric without a
 * deployment dimension then counts the events of all of them. Each deployment
 * therefore publishes under its own namespace, `<prefix>-<env>/<Component>`,
 * for example `coa3-v3/Ontology`.
 *
 * The template side (alarms, dashboards, metric filters, the
 * `cloudwatch:namespace` IAM condition) calls {@link metricNamespace}. The
 * run-time side composes the same string from the
 * {@link METRIC_NAMESPACE_PREFIX_ENV} environment variable and the component
 * name; {@link MetricNamespaceEnvAspect} gives that variable to every Lambda
 * function and ECS container, and the AgentCore runtimes that publish take it
 * from {@link metricNamespaceEnv}. The two sides must agree exactly: a
 * `PutMetricData` to another namespace is denied, and an embedded-metric-format
 * record lands where no alarm or dashboard looks.
 */

import { IAspect } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { IConstruct, Node } from "constructs";

import { resolveContext } from "../context";

/**
 * The components that publish custom metrics; the part after the slash. The
 * run-time code names the same ones (`metric_namespace("<Component>")` in
 * `coa_common.metrics`, and the VKG reload Lambda);
 * test/utils/metric-namespace.test.ts compares the two lists. `Embeddings` and
 * `Authorization` are published only (embedded metric format): no template
 * reads them yet.
 */
export const METRIC_COMPONENTS = [
  "Ontology",
  "Sources",
  "VKG",
  "Embeddings",
  "Authorization",
] as const;
export type MetricComponent = (typeof METRIC_COMPONENTS)[number];

/** Environment variable that carries {@link metricNamespacePrefix} to the run time. */
export const METRIC_NAMESPACE_PREFIX_ENV = "COA_METRIC_NAMESPACE_PREFIX";

/** `<prefix>-<env>`: the part of every namespace before the slash. */
export function metricNamespacePrefix(node: Node): string {
  const { prefix, envName } = resolveContext(node);
  return `${prefix}-${envName}`;
}

/** `<prefix>-<env>/<component>`, e.g. `coa3-v3/Ontology`. */
export function metricNamespace(
  node: Node,
  component: MetricComponent,
): string {
  return `${metricNamespacePrefix(node)}/${component}`;
}

/**
 * The metric schema of a CloudWatch `SEARCH()` expression:
 * `{"<namespace>",<dimension>,...}`. The namespace is quoted because it has a
 * hyphen: a name with a non-alphanumeric character must be in double quotes
 * inside the schema, or the search matches nothing.
 */
export function metricSearchSchema(
  namespace: string,
  ...dimensions: string[]
): string {
  return `{${[`"${namespace}"`, ...dimensions].join(",")}}`;
}

/** `{ COA_METRIC_NAMESPACE_PREFIX: "<prefix>-<env>" }`, to spread into an environment block. */
export function metricNamespaceEnv(node: Node): Record<string, string> {
  return { [METRIC_NAMESPACE_PREFIX_ENV]: metricNamespacePrefix(node) };
}

/**
 * Gives {@link METRIC_NAMESPACE_PREFIX_ENV} to every Lambda function and ECS
 * container, so a function added later cannot publish into another
 * deployment's namespace for want of the variable. It changes resource
 * properties only, never a construct path.
 */
export class MetricNamespaceEnvAspect implements IAspect {
  public visit(construct: IConstruct): void {
    const target =
      construct instanceof lambda.Function ||
      construct instanceof ecs.ContainerDefinition
        ? construct
        : undefined;
    if (!target) return;
    for (const [k, v] of Object.entries(metricNamespaceEnv(target.node))) {
      target.addEnvironment(k, v);
    }
  }
}
