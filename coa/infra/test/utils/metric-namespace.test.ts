// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import * as fs from "fs";
import * as path from "path";

import * as cdk from "aws-cdk-lib";
import { Template } from "aws-cdk-lib/assertions";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as lambda from "aws-cdk-lib/aws-lambda";

import {
  METRIC_COMPONENTS,
  METRIC_NAMESPACE_PREFIX_ENV,
  metricNamespace,
  MetricNamespaceEnvAspect,
  metricNamespaceEnv,
  metricNamespacePrefix,
} from "../../lib/utils/metric-namespace";

const INFRA_DIR = path.resolve(__dirname, "..", "..");

const nodeWith = (context: Record<string, unknown> = {}) =>
  new cdk.App({ context }).node;

describe("metric namespaces", () => {
  it("carry the prefix and the environment", () => {
    const node = nodeWith({ resource_prefix: "coa3", env: "v3" });
    expect(metricNamespacePrefix(node)).toBe("coa3-v3");
    expect(metricNamespace(node, "Ontology")).toBe("coa3-v3/Ontology");
    expect(metricNamespace(node, "Sources")).toBe("coa3-v3/Sources");
    expect(metricNamespace(node, "VKG")).toBe("coa3-v3/VKG");
  });

  it("differ between two deployments in one account", () => {
    const a = metricNamespace(
      nodeWith({ resource_prefix: "coa", env: "dev" }),
      "Ontology",
    );
    const b = metricNamespace(
      nodeWith({ resource_prefix: "coa3", env: "v3" }),
      "Ontology",
    );
    expect(a).not.toBe(b);
    // Neither is a fixed namespace, which every deployment would share.
    expect([a, b]).not.toContain("COA/Ontology");
  });

  it("hand the run time the same prefix", () => {
    expect(
      metricNamespaceEnv(nodeWith({ resource_prefix: "coa3", env: "v3" })),
    ).toEqual({ COA_METRIC_NAMESPACE_PREFIX: "coa3-v3" });
    expect(METRIC_NAMESPACE_PREFIX_ENV).toBe("COA_METRIC_NAMESPACE_PREFIX");
  });
});

describe("MetricNamespaceEnvAspect", () => {
  const synth = () => {
    const app = new cdk.App({
      context: { resource_prefix: "coa3", env: "v3" },
    });
    const stack = new cdk.Stack(app, "AspectTest");
    new lambda.Function(stack, "Fn", {
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromInline("def handler(e, c): pass"),
      environment: { EXISTING: "kept" },
    });
    const taskDef = new ecs.FargateTaskDefinition(stack, "TaskDef");
    taskDef.addContainer("App", {
      image: ecs.ContainerImage.fromRegistry("example/image"),
    });
    cdk.Aspects.of(app).add(new MetricNamespaceEnvAspect());
    return Template.fromStack(stack);
  };

  it("gives the prefix to every Lambda function, next to what it already has", () => {
    synth().hasResourceProperties("AWS::Lambda::Function", {
      Environment: {
        Variables: {
          EXISTING: "kept",
          COA_METRIC_NAMESPACE_PREFIX: "coa3-v3",
        },
      },
    });
  });

  it("gives the prefix to every ECS container", () => {
    synth().hasResourceProperties("AWS::ECS::TaskDefinition", {
      ContainerDefinitions: [
        {
          Environment: [
            { Name: "COA_METRIC_NAMESPACE_PREFIX", Value: "coa3-v3" },
          ],
        },
      ],
    });
  });
});

// ── no fixed namespace in the CDK app or its Lambdas ───────────────────────

/** Source files of the app and of the Lambdas it ships. */
function sourceFiles(dir: string, extensions: string[]): string[] {
  if (!fs.existsSync(dir)) return [];
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      return entry.name === "node_modules" || entry.name === "__pycache__"
        ? []
        : sourceFiles(full, extensions);
    }
    return extensions.some((ext) => entry.name.endsWith(ext)) ? [full] : [];
  });
}

describe("fixed metric namespaces", () => {
  // Four namespaces as string constants, which every deployment would share.
  const FIXED = /["'`{]COA\/(Ontology|Sources|Guardrails|VKG)\b/;

  it("none is written out in the app or in the Lambdas it ships", () => {
    const offenders: string[] = [];
    for (const file of [
      ...sourceFiles(path.join(INFRA_DIR, "lib"), [".ts", ".py"]),
      ...sourceFiles(path.join(INFRA_DIR, "bin"), [".ts"]),
      ...sourceFiles(path.join(INFRA_DIR, "lambda"), [".ts", ".py"]),
    ]) {
      fs.readFileSync(file, "utf8")
        .split("\n")
        .forEach((line, index) => {
          if (FIXED.test(line)) {
            offenders.push(
              `${path.relative(INFRA_DIR, file)}:${index + 1}: ${line.trim()}`,
            );
          }
        });
    }
    expect(offenders).toEqual([]);
  });
});

// ── the run-time side publishes to the same namespaces ─────────────────────

describe("the Python emitters", () => {
  const REPO_ROOT = path.resolve(INFRA_DIR, "..");
  const sources = [
    ...sourceFiles(path.join(REPO_ROOT, "libs"), [".py"]),
    ...sourceFiles(path.join(REPO_ROOT, "packages"), [".py"]),
    ...sourceFiles(path.join(REPO_ROOT, "entry"), [".py"]),
    ...sourceFiles(path.join(REPO_ROOT, "idp"), [".py"]),
  ].filter(
    (file) =>
      !/[\\/](tests?|\.venv|site-packages)[\\/]/.test(file) &&
      !file.includes("smithy-generated"),
  );
  const read = (file: string) => fs.readFileSync(file, "utf8");

  it("are found", () => {
    expect(sources.length).toBeGreaterThan(100);
  });

  it("read the prefix from the variable the app sets", () => {
    const common = read(
      path.join(REPO_ROOT, "libs/common/src/coa_common/metrics.py"),
    );
    expect(common).toContain(
      `METRIC_NAMESPACE_PREFIX_ENV = "${METRIC_NAMESPACE_PREFIX_ENV}"`,
    );
    expect(common).toContain('return f"{prefix}/{component}"');
  });

  // `metric_namespace(X)` with X a string or a module constant set to one.
  it("name only components this module knows, and every one but the reload Lambda's", () => {
    const named = new Set<string>();
    for (const file of sources) {
      const text = read(file);
      for (const match of text.matchAll(
        /metric_namespace\(\s*([^)\s]+)\s*\)/g,
      )) {
        const argument = match[1];
        if (argument === "component:" || argument === "component") continue; // the definition itself
        const literal = /^["'](\w+)["']$/.exec(argument);
        if (literal) {
          named.add(literal[1]);
          continue;
        }
        // A constant defined in this file.
        const definition = new RegExp(`^${argument} = "(\\w+)"`, "m").exec(
          text,
        );
        expect({
          file: path.relative(REPO_ROOT, file),
          argument,
          definition: definition?.[1],
        }).toEqual({
          file: path.relative(REPO_ROOT, file),
          argument,
          definition: expect.any(String),
        });
        named.add(definition![1]);
      }
    }
    expect([...named].sort()).toEqual(
      METRIC_COMPONENTS.filter((c) => c !== "VKG").sort(),
    );
  });

  it("write out no namespace of their own", () => {
    // A namespace literal is `<Word>/<Word>` handed to an emitter; a fixed one,
    // which every deployment would share, starts with COA/ or SemanticContext/.
    const FIXED = /["'`](COA|SemanticContext)\/[A-Z]\w+["'`]/;
    const offenders: string[] = [];
    for (const file of sources) {
      read(file)
        .split("\n")
        .forEach((line, index) => {
          if (FIXED.test(line)) {
            offenders.push(
              `${path.relative(REPO_ROOT, file)}:${index + 1}: ${line.trim()}`,
            );
          }
        });
    }
    expect(offenders).toEqual([]);
  });
});
