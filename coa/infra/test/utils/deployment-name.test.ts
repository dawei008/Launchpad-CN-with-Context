// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The app has no default deployment (lib/utils/deployment-name.ts).
 *
 * The deployments of one account are told apart by the resource prefix and the
 * environment name. With a default for either, a `cdk synth`, `cdk deploy` or
 * `cdk destroy` typed without context would act on whichever deployment the
 * default names. These tests pin the three rules: both
 * names must be given; with an account in reach a frozen live environment is
 * refused; and the list of those is the one the deploy scripts read.
 */

import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import * as cdk from "aws-cdk-lib";
import {
  FROZEN_ENVIRONMENTS_FILE,
  frozenPrefixes,
  isFrozen,
  requireDeploymentName,
} from "../../lib/utils/deployment-name";
import { CHINA_REGION, synthAppWithManifest } from "./synth-app";

const INFRA_DIR = path.resolve(__dirname, "..", "..");

function nodeWith(context: Record<string, unknown>) {
  return new cdk.App({ context }).node;
}

function listFile(content: string): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "coa-frozen-"));
  const file = path.join(dir, "frozen-environments.json");
  fs.writeFileSync(file, content);
  return file;
}

describe("the deployment must be named", () => {
  it("returns the two names when both are in the context", () => {
    expect(
      requireDeploymentName(nodeWith({ resource_prefix: "coa3", env: "v3" }), {
        accountBound: false,
      }),
    ).toEqual({ prefix: "coa3", envName: "v3" });
  });

  it.each([
    [{}, "resource_prefix, env"],
    [{ env: "v3" }, "resource_prefix"],
    [{ resource_prefix: "coa3" }, "env"],
    [{ resource_prefix: "", env: "v3" }, "resource_prefix"],
    [{ resource_prefix: "coa3", env: "" }, "env"],
    // Not a name at all: cdk.json can hold any JSON value.
    [{ resource_prefix: "coa3", env: true }, "env"],
    [{ resource_prefix: 7, env: "v3" }, "resource_prefix"],
  ])("refuses %j (missing: %s)", (context, missing) => {
    expect(() =>
      requireDeploymentName(nodeWith(context), { accountBound: false }),
    ).toThrow(`No deployment was named (missing context: ${missing})`);
  });

  it("says how to name it and that there is no default", () => {
    expect(() =>
      requireDeploymentName(nodeWith({}), { accountBound: false }),
    ).toThrow(
      /--context resource_prefix=<prefix> --context env=<env>.*no default prefix or environment/,
    );
  });

  // One shape in every tool: a lower-case letter, then lower-case letters and
  // digits. Checked with and without an account in reach.
  it.each([
    [{ resource_prefix: "--all", env: "v3" }, "resource_prefix='--all'"],
    [{ resource_prefix: " coa3", env: "v3" }, "resource_prefix=' coa3'"],
    [{ resource_prefix: "a/b", env: "v3" }, "resource_prefix='a/b'"],
    [{ resource_prefix: "Coa3", env: "v3" }, "resource_prefix='Coa3'"],
    [{ resource_prefix: "my-env", env: "v3" }, "resource_prefix='my-env'"],
    [{ resource_prefix: "my_env", env: "v3" }, "resource_prefix='my_env'"],
    [{ resource_prefix: "2coa", env: "v3" }, "resource_prefix='2coa'"],
    [{ resource_prefix: "c", env: "v3" }, "resource_prefix='c'"],
    [{ resource_prefix: "a".repeat(17), env: "v3" }, "resource_prefix='aaaa"],
    [{ resource_prefix: "coa3\n", env: "v3" }, "resource_prefix='coa3\n'"],
    [{ resource_prefix: "coa3", env: "v 2" }, "env='v 2'"],
    [{ resource_prefix: "coa3", env: "v-2" }, "env='v-2'"],
    [{ resource_prefix: "coa3", env: "V3" }, "env='V3'"],
    [{ resource_prefix: "coa3", env: "2v" }, "env='2v'"],
    [{ resource_prefix: "coa3", env: "v3\n" }, "env='v3\n'"],
  ])("refuses %j: not a deployable name", (context, named) => {
    for (const accountBound of [false, true]) {
      expect(() =>
        requireDeploymentName(nodeWith(context), { accountBound }),
      ).toThrow(`${named}`);
      expect(() =>
        requireDeploymentName(nodeWith(context), { accountBound }),
      ).toThrow(/is not a valid (resource prefix|environment name)/);
    }
  });

  it("cdk.json gives the app neither name", () => {
    const { context } = JSON.parse(
      fs.readFileSync(path.join(INFRA_DIR, "cdk.json"), "utf8"),
    ) as { context: Record<string, unknown> };
    expect(Object.keys(context)).not.toContain("env");
    expect(Object.keys(context)).not.toContain("resource_prefix");
  });
});

describe("the frozen live environments", () => {
  it("are the repository's one list, the one the deploy scripts read", () => {
    expect(FROZEN_ENVIRONMENTS_FILE).toBe(
      path.resolve(
        INFRA_DIR,
        "..",
        "..",
        "platform",
        "guard",
        "frozen-environments.json",
      ),
    );
    expect(frozenPrefixes()).toEqual(["coa"]);
  });

  it.each([
    ["coa", "dev"],
    ["COA", "dev"],
    ["coa", "v3"],
    // The family: the frozen environment's roles hold permissions on coa-*, and
    // the names derived from such a prefix collide with that deployment's.
    ["coa-dev", "eni"],
    ["coa-v3", "x"],
    ["coa_dev", "x"],
    ["coa-", "x"],
    ["Coa_x", "x"],
  ])(
    "with an account in reach, %s + %s is refused as frozen",
    (prefix, env) => {
      expect(() =>
        requireDeploymentName(nodeWith({ resource_prefix: prefix, env }), {
          accountBound: true,
        }),
      ).toThrow(/belongs to a frozen live environment or to its family/);
    },
  );

  it.each([
    ["coa3", "dev"],
    ["coax", "dev"],
    ["acoa", "v3"],
  ])("%s is not of the family and is not refused", (prefix, env) => {
    expect(
      requireDeploymentName(nodeWith({ resource_prefix: prefix, env }), {
        accountBound: true,
      }),
    ).toEqual({ prefix, envName: env });
  });

  it("without an account nothing can be acted on, and the frozen prefix synthesizes", () => {
    expect(
      requireDeploymentName(nodeWith({ resource_prefix: "coa", env: "dev" }), {
        accountBound: false,
      }),
    ).toEqual({ prefix: "coa", envName: "dev" });
  });

  it("without an account the family is still not a deployable name", () => {
    expect(() =>
      requireDeploymentName(nodeWith({ resource_prefix: "coa-v3", env: "x" }), {
        accountBound: false,
      }),
    ).toThrow("resource_prefix='coa-v3' is not a valid resource prefix");
  });

  it("an account is in reach when CDK_DEFAULT_ACCOUNT is set", () => {
    const saved = process.env.CDK_DEFAULT_ACCOUNT;
    const frozen = nodeWith({ resource_prefix: "coa", env: "dev" });
    try {
      process.env.CDK_DEFAULT_ACCOUNT = "123456789012";
      expect(() => requireDeploymentName(frozen)).toThrow(
        "CDK_DEFAULT_ACCOUNT is set",
      );
      delete process.env.CDK_DEFAULT_ACCOUNT;
      expect(requireDeploymentName(frozen).prefix).toBe("coa");
    } finally {
      if (saved === undefined) delete process.env.CDK_DEFAULT_ACCOUNT;
      else process.env.CDK_DEFAULT_ACCOUNT = saved;
    }
  });

  it("the family rule follows the list, whatever it names", () => {
    const live = frozenPrefixes(
      listFile(JSON.stringify({ coa: { prefixes: ["Live", "old"] } })),
    );
    expect(live).toEqual(["live", "old"]);
    for (const prefix of ["live", "LIVE", "live-x", "live_x", "old-2"]) {
      expect(isFrozen(prefix, live)).toBe(true);
    }
    for (const prefix of ["live2", "alive", "older", "new"]) {
      expect(isFrozen(prefix, live)).toBe(false);
    }
  });

  it.each([
    ["", "cannot be read"],
    ["{ not json", "cannot be read"],
    ["{}", "coa.prefixes is missing or empty"],
    ['{"coa": {"prefixes": []}}', "coa.prefixes is missing or empty"],
    ['{"coa": {"prefixes": [""]}}', "coa.prefixes is missing or empty"],
    ['{"coa": {"prefixes": "coa"}}', "coa.prefixes is missing or empty"],
    ['{"coa": {"prefixes": [7]}}', "coa.prefixes is missing or empty"],
  ])("a list that cannot be trusted (%j) is an error", (content, message) => {
    expect(() => frozenPrefixes(listFile(content))).toThrow(message);
  });

  it.each([["{}"], [""], [undefined]])(
    "with an account in reach, an unreadable list (%j) refuses every name",
    (content) => {
      const frozenList =
        content === undefined
          ? path.join(os.tmpdir(), "no-such-dir", "frozen-environments.json")
          : listFile(content);
      const named = nodeWith({ resource_prefix: "coa3", env: "v3" });
      expect(() =>
        requireDeploymentName(named, { accountBound: true, frozenList }),
      ).toThrow("The list of frozen environments cannot be read");
      // Without an account the list is not consulted.
      expect(
        requireDeploymentName(named, { accountBound: false, frozenList }),
      ).toEqual({ prefix: "coa3", envName: "v3" });
    },
  );
});

/**
 * The app itself, as `cdk synth` runs it (`tsx bin/app.ts` in a child process,
 * see synth-app.ts). Each of these stops in the first lines of the app, before
 * anything is synthesized.
 */
describe("bin/app.ts", () => {
  const failure = (
    context: Record<string, string>,
    extraEnv: Record<string, string> = {},
  ): string => {
    try {
      synthAppWithManifest(CHINA_REGION, context, extraEnv);
    } catch (error) {
      return String((error as { stderr?: Buffer }).stderr ?? error);
    }
    throw new Error("the app synthesized");
  };

  it.each([
    [{ resource_prefix: "", env: "" }, "resource_prefix, env"],
    [{ resource_prefix: "", env: "v3" }, "resource_prefix"],
    [{ resource_prefix: "coa3", env: "" }, "env"],
  ])("does not synthesize without both names (%j)", (context, missing) => {
    expect(failure(context)).toContain(
      `No deployment was named (missing context: ${missing})`,
    );
  });

  it("does not synthesize a frozen live environment with an account in reach", () => {
    expect(
      failure(
        { resource_prefix: "coa", env: "dev" },
        { CDK_DEFAULT_ACCOUNT: "123456789012" },
      ),
    ).toContain(
      "resource_prefix='coa' belongs to a frozen live environment or to its family",
    );
  });
});
