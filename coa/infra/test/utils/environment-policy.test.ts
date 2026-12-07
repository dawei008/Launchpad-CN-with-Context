// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { execFileSync } from "child_process";
import * as fs from "fs";
import * as path from "path";

import * as cdk from "aws-cdk-lib";

import {
  applyStackTerminationProtection,
  assertLabSwitchAllowed,
  bucketRetention,
  DATA_STACKS,
  keepsResource,
  CTX_API_DATA_TRACE,
  CTX_DATA_RETENTION,
  resolveApiDataTrace,
  resolveDataRetention,
} from "../../lib/utils/environment-policy";

const INFRA_DIR = path.resolve(__dirname, "..", "..");
const REPO_ROOT = path.resolve(INFRA_DIR, "..");

const nodeWith = (context: Record<string, unknown> = {}) =>
  new cdk.App({ context }).node;

describe("data_retention", () => {
  it("keeps the data when nothing is set", () => {
    expect(resolveDataRetention(nodeWith())).toEqual({
      mode: "retain",
      retain: true,
      // Kept once created; a creation that rolls back takes it along.
      removalPolicy: cdk.RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
      // Left out of the template; turned on after the stack is created.
      templateDeletionProtection: undefined,
      autoDeleteObjects: false,
      // The stacks that hold a table or a database cannot be deleted.
      stackTerminationProtection: true,
    });
  });

  it("lets the data go with the stack only when ephemeral is asked for", () => {
    expect(
      resolveDataRetention(nodeWith({ [CTX_DATA_RETENTION]: "ephemeral" })),
    ).toEqual({
      mode: "ephemeral",
      retain: false,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      templateDeletionProtection: false,
      autoDeleteObjects: true,
      // Such a deployment has to be removable as it is.
      stackTerminationProtection: false,
    });
  });

  it.each(["retain", "RETAIN", " retain "])("accepts %j as retain", (value) => {
    expect(
      resolveDataRetention(nodeWith({ [CTX_DATA_RETENTION]: value })).mode,
    ).toBe("retain");
  });

  it("treats an empty value as unset", () => {
    expect(
      resolveDataRetention(nodeWith({ [CTX_DATA_RETENTION]: "" })).retain,
    ).toBe(true);
  });

  // A misspelt `ephemeral` must not silently keep or drop anything.
  it.each(["destroy", "ephemral", "false", "prod", "dev"])(
    "refuses %j",
    (value) => {
      expect(() =>
        resolveDataRetention(nodeWith({ [CTX_DATA_RETENTION]: value })),
      ).toThrow(/data_retention must be one of retain, ephemeral/);
    },
  );

  // The name of the environment decides nothing.
  it.each(["prod", "dev", "v3", "staging"])(
    "is the same whatever the environment is called (env=%s)",
    (env) => {
      expect(resolveDataRetention(nodeWith({ env })).mode).toBe("retain");
      expect(
        resolveDataRetention(
          nodeWith({ env, [CTX_DATA_RETENTION]: "ephemeral" }),
        ).mode,
      ).toBe("ephemeral");
    },
  );

  it("gives a bucket its two properties", () => {
    expect(bucketRetention(nodeWith())).toEqual({
      removalPolicy: cdk.RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
      autoDeleteObjects: false,
    });
    expect(
      bucketRetention(nodeWith({ [CTX_DATA_RETENTION]: "ephemeral" })),
    ).toEqual({
      removalPolicy: cdk.RemovalPolicy.DESTROY,
      autoDeleteObjects: true,
    });
  });
});

describe("termination protection of the data stacks", () => {
  /** An app with the eight data stacks and two that hold no table or database. */
  function appWith(context: Record<string, unknown> = {}): cdk.App {
    const app = new cdk.App({ context });
    for (const name of [...DATA_STACKS, "network", "web"]) {
      const stack = new cdk.Stack(app, `coa3-v3-${name}`);
      new cdk.CfnResource(stack, "Thing", { type: "AWS::SNS::Topic" });
    }
    return app;
  }

  /** What the CDK CLI reads: the cloud assembly's value per stack. */
  const stated = (app: cdk.App): Record<string, boolean | undefined> =>
    Object.fromEntries(
      app
        .synth()
        .stacks.map((stack) => [stack.stackName, stack.terminationProtection]),
    );

  it("is on for exactly the eight when the deployment keeps its data", () => {
    const app = appWith();
    const set = applyStackTerminationProtection(app, "coa3-v3");
    expect(set.sort()).toEqual(
      DATA_STACKS.map((name) => `coa3-v3-${name}`).sort(),
    );
    const on = Object.entries(stated(app))
      .filter(([, value]) => value === true)
      .map(([name]) => name);
    expect(on.sort()).toEqual(set.sort());
    expect(on).toHaveLength(8);
  });

  it("is off for every stack of an ephemeral deployment", () => {
    const app = appWith({ [CTX_DATA_RETENTION]: "ephemeral" });
    expect(applyStackTerminationProtection(app, "coa3-v3")).toHaveLength(8);
    expect(
      Object.values(stated(app)).filter((value) => value === true),
    ).toEqual([]);
  });

  // The CLI treats "not stated" as off, so both spell the same; what matters
  // is that a stack protected by an earlier retain deploy is set to off.
  it("turns the protection off when a kept deployment is redeployed as ephemeral", () => {
    const app = appWith({ [CTX_DATA_RETENTION]: "ephemeral" });
    const identity = app.node.findChild("coa3-v3-identity") as cdk.Stack;
    identity.terminationProtection = true; // as the earlier deploy left it
    applyStackTerminationProtection(app, "coa3-v3");
    expect(identity.terminationProtection).toBe(false);
  });

  it("leaves the template as it was: it is a property of the stack", () => {
    const template = (app: cdk.App) =>
      app.synth().getStackByName("coa3-v3-storage").template as unknown;
    const untouched = template(appWith());
    const app = appWith();
    applyStackTerminationProtection(app, "coa3-v3");
    expect(template(app)).toEqual(untouched);
  });

  it("skips a stack the app does not create, and a sibling deployment's", () => {
    const app = new cdk.App();
    new cdk.Stack(app, "coa3-v3-storage");
    const sibling = new cdk.Stack(app, "coa3-v3b-storage");
    expect(applyStackTerminationProtection(app, "coa3-v3")).toEqual([
      "coa3-v3-storage",
    ]);
    expect(sibling.terminationProtection).toBe(false);
  });
});

describe("keepsResource", () => {
  it("is true for the two retain policies and for nothing else", () => {
    expect(keepsResource(cdk.RemovalPolicy.RETAIN)).toBe(true);
    expect(keepsResource(cdk.RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE)).toBe(
      true,
    );
    expect(keepsResource(cdk.RemovalPolicy.DESTROY)).toBe(false);
    // A snapshot keeps a copy, not the resource: deletion protection would
    // make the deletion that takes the snapshot fail.
    expect(keepsResource(cdk.RemovalPolicy.SNAPSHOT)).toBe(false);
  });
});

describe("api_data_trace", () => {
  it("is off when nothing is set, whatever the environment is called", () => {
    expect(resolveApiDataTrace(nodeWith())).toBe(false);
    expect(resolveApiDataTrace(nodeWith({ env: "dev" }))).toBe(false);
  });

  it.each([
    ["true", true],
    ["on", true],
    ["1", true],
    [true, true],
    ["false", false],
    ["off", false],
    ["0", false],
    [false, false],
  ])("reads %j as %s", (value, expected) => {
    expect(resolveApiDataTrace(nodeWith({ [CTX_API_DATA_TRACE]: value }))).toBe(
      expected,
    );
  });

  it("refuses anything else", () => {
    expect(() =>
      resolveApiDataTrace(nodeWith({ [CTX_API_DATA_TRACE]: "dev" })),
    ).toThrow(/api_data_trace must be true or false/);
  });
});

describe("lab switches", () => {
  it("are refused in a deployment that keeps its data", () => {
    expect(() =>
      assertLabSwitchAllowed(nodeWith(), "cedar_fail_open_no_roles=true"),
    ).toThrow(
      /cedar_fail_open_no_roles=true is a lab switch .*data_retention=ephemeral/,
    );
  });

  it("are accepted in an ephemeral one", () => {
    expect(() =>
      assertLabSwitchAllowed(
        nodeWith({ [CTX_DATA_RETENTION]: "ephemeral" }),
        "cedar_fail_open_no_roles=true",
      ),
    ).not.toThrow();
  });
});

// ── the environment name is a name ─────────────────────────────────────────

/** Every TypeScript source of the CDK app. */
function sourceFiles(dir: string): string[] {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) return sourceFiles(full);
    return entry.name.endsWith(".ts") ? [full] : [];
  });
}

describe("the environment name carries no behaviour", () => {
  // `envName === "prod"`, `this.envName !== "dev"`, `env === 'prod'` and the like.
  const COMPARED_WITH_A_LITERAL =
    /\b(?:envName|env|environment)\s*[!=]==?\s*["'`]|["'`]\s*[!=]==?\s*(?:this\.)?(?:envName|env)\b/;

  it("no source file compares it with a literal", () => {
    const offenders: string[] = [];
    for (const file of [
      ...sourceFiles(path.join(INFRA_DIR, "lib")),
      ...sourceFiles(path.join(INFRA_DIR, "bin")),
    ]) {
      fs.readFileSync(file, "utf8")
        .split("\n")
        .forEach((line, index) => {
          if (COMPARED_WITH_A_LITERAL.test(line)) {
            offenders.push(
              `${path.relative(INFRA_DIR, file)}:${index + 1}: ${line.trim()}`,
            );
          }
        });
    }
    expect(offenders).toEqual([]);
  });

  it("the check itself finds the spellings that were in the tree", () => {
    for (const line of [
      'envName === "prod" ? cdk.RemovalPolicy.RETAIN : cdk.RemovalPolicy.DESTROY',
      'deletionProtection: this.envName === "prod",',
      'autoDeleteObjects: this.envName !== "prod",',
      'dataTraceEnabled: this.envName === "dev",',
      "if (env === 'prod') {",
      'if ("prod" === envName) {',
    ]) {
      expect(line).toMatch(COMPARED_WITH_A_LITERAL);
    }
    for (const line of [
      "const { envName } = resolveContext(this.node);",
      "return `${prefix}-${envName}-${name}`;",
      'cdk.Tags.of(this).add("Environment", envName);',
    ]) {
      expect(line).not.toMatch(COMPARED_WITH_A_LITERAL);
    }
  });
});

// ── the deploy scripts forward the two settings ────────────────────────────

describe("scripts/lib/cdk-context.sh", () => {
  /** The `--context` pairs the shell helper produces for the given variables. */
  const contextPairs = (variables: Record<string, string>): string[] => {
    const env: Record<string, string> = {};
    for (const [key, value] of Object.entries(process.env)) {
      if (value === undefined || /^(AWS_|CDK_|SCL_)/.test(key)) continue;
      env[key] = value;
    }
    const out = execFileSync(
      "bash",
      [
        "-c",
        'CONTEXT=(); source "$1"; printf "%s\\n" ${CONTEXT[@]+"${CONTEXT[@]}"}',
        "bash",
        path.join(REPO_ROOT, "scripts", "lib", "cdk-context.sh"),
      ],
      // The helper refuses to run without a prefix (scripts/lib/deploy_target.py).
      {
        env: { ...env, SCL_PREFIX: "coa3", ...variables },
        encoding: "utf8",
      },
    );
    return out.split("\n").filter((line) => line && line !== "--context");
  };

  it("forwards nothing when the variables are unset: the app's defaults apply", () => {
    const pairs = contextPairs({});
    expect(pairs.filter((p) => p.startsWith("data_retention="))).toEqual([]);
    expect(pairs.filter((p) => p.startsWith("api_data_trace="))).toEqual([]);
  });

  it("forwards SCL_DATA_RETENTION and SCL_API_DATA_TRACE", () => {
    const pairs = contextPairs({
      SCL_DATA_RETENTION: "ephemeral",
      SCL_API_DATA_TRACE: "true",
    });
    expect(pairs).toContain("data_retention=ephemeral");
    expect(pairs).toContain("api_data_trace=true");
  });
});
