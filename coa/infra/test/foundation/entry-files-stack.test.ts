// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import { Template } from "aws-cdk-lib/assertions";
import { EntryFilesStack } from "../../lib/stacks/foundation";
import {
  readRepoVersion,
  buildRuntimeConfig,
  EntryFilesStackProps,
  OPERATOR_FILES_PATTERN,
} from "../../lib/stacks/foundation/entry-files-stack";
import { DEFAULT_RESOURCE_PREFIX } from "../../lib/constants";
import { Paths } from "../../lib/paths";

/**
 * The stack wired as bin/app.ts wires it: with the site bucket of the
 * entry, which lives in another stack.
 */
function webStack(
  app: cdk.App,
  id: string,
  props: Omit<EntryFilesStackProps, "entrySiteBucket"> = {},
): EntryFilesStack {
  const entry = new cdk.Stack(app, `${id}Entry`);
  return new EntryFilesStack(app, id, {
    ...props,
    entrySiteBucket: new s3.Bucket(entry, "EntrySiteBucket"),
  });
}

/** A directory laid out as the MCP proxy's build leaves `bundle/`. */
function publicFiles(): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "entry-files-"));
  fs.mkdirSync(path.join(dir, "downloads"));
  fs.writeFileSync(
    path.join(dir, "downloads", "coa-mcp-proxy-src.zip"),
    "PK\u0003\u0004",
  );
  fs.writeFileSync(
    path.join(dir, "downloads", "coa-mcp-proxy-src.zip.sha256"),
    `${"ab".repeat(32)}  coa-mcp-proxy-src.zip\n`,
  );
  return dir;
}

/**
 * The files a synthesized app's bucket deployment uploads: every file of its
 * asset directories, by path relative to the asset. The deployment's own
 * handler is an asset too (`index.py` at its root) and is left out.
 */
function publishedFiles(outdir: string): string[] {
  const published: string[] = [];
  const walk = (dir: string, relative: string, into: string[]) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const name = path.posix.join(relative, entry.name);
      if (entry.isDirectory()) walk(path.join(dir, entry.name), name, into);
      else into.push(name);
    }
  };
  for (const entry of fs.readdirSync(outdir, { withFileTypes: true })) {
    if (!entry.isDirectory() || !entry.name.startsWith("asset.")) continue;
    const files: string[] = [];
    walk(path.join(outdir, entry.name), "", files);
    if (!files.includes("index.py")) published.push(...files);
  }
  return published.sort();
}

describe("EntryFilesStack (the entry's public files)", () => {
  const synth = (props: Omit<EntryFilesStackProps, "entrySiteBucket"> = {}) => {
    const app = new cdk.App({
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "dev" },
    });
    return Template.fromStack(webStack(app, "TestWeb", props)).toJSON();
  };
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const deploymentsOf = (template: any): any[] =>
    Object.values(template.Resources).filter(
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      (r: any) => r.Type === "Custom::CDKBucketDeployment",
    );

  test("deploys runtime-config.json into the entry's site bucket and creates nothing else to serve it", () => {
    const template = synth();

    const deployments = deploymentsOf(template);
    expect(deployments).toHaveLength(1);
    expect(
      JSON.stringify(deployments[0].Properties.DestinationBucketName),
    ).toMatch(/TestWebEntry:.*EntrySiteBucket/);

    // No bucket, distribution or WebACL of its own, and no custom resource
    // that calls an AWS API (callback or gateway-response patches).
    const types = new Set(
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      Object.values(template.Resources).map((r: any) => r.Type as string),
    );
    for (const type of types) {
      expect(type).not.toMatch(/^AWS::(S3::Bucket|CloudFront|WAFv2|Route53)/);
    }
    expect(types.has("Custom::AWS")).toBe(false);
  });

  test("reads the issuer, the client id and the MCP runtime ARN from SSM, and no other parameter", () => {
    const template = synth();
    const paths = Object.values(template.Parameters ?? {})
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      .filter((p: any) => String(p.Type).startsWith("AWS::SSM::Parameter"))
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      .map((p: any) => p.Default)
      // The CDK bootstrap version, which every stack's template checks.
      .filter((d) => !String(d).startsWith("/cdk-bootstrap/"))
      .sort();
    expect(paths).toEqual([
      `/${DEFAULT_RESOURCE_PREFIX}/issuer`,
      `/${DEFAULT_RESOURCE_PREFIX}/mcp/runtime-arn`,
      `/${DEFAULT_RESOURCE_PREFIX}/userpool-client-id`,
    ]);
  });

  test("prunes the site bucket only when the public files are deployed with it", () => {
    // Without them only runtime-config.json is deployed (a synth from an
    // unbuilt checkout); pruning would then delete the downloads that are
    // already in the bucket.
    const configOnly = deploymentsOf(synth())[0].Properties;
    expect(configOnly.Prune).toBe(false);
    expect(configOnly.SourceBucketNames).toHaveLength(1);

    // With them the bucket is brought to exactly what is published: anything
    // else in it (a web application, for example) is removed.
    const withFiles = deploymentsOf(
      synth({ publicFilesPath: publicFiles() }),
    )[0].Properties;
    expect(withFiles.Prune).toBe(true);
    expect(withFiles.SourceBucketNames).toHaveLength(2);
  });

  test.each([{}, { publicFilesPath: "files" }])(
    "never uploads or prunes an operator's sample questions (%p)",
    (props) => {
      const given =
        "publicFilesPath" in props ? { publicFilesPath: publicFiles() } : {};
      const deployment = deploymentsOf(synth(given))[0].Properties;
      // `aws s3 sync --exclude` keeps matching objects of the destination
      // out of `--delete` as well.
      expect(OPERATOR_FILES_PATTERN).toBe("questions/*");
      expect(deployment.Exclude).toEqual(["questions/*"]);
      expect(deployment.Include).toBeUndefined();
      // The whole bucket is the destination: no prefix that would leave the
      // rest of it unpruned.
      expect(deployment.DestinationBucketKeyPrefix).toBeUndefined();
    },
  );

  test("publishes the MCP proxy's source bundle under downloads/ and no page of any kind", () => {
    const outdir = fs.mkdtempSync(path.join(os.tmpdir(), "synth-"));
    const app = new cdk.App({
      outdir,
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "dev" },
    });
    webStack(app, "TestEntryFiles", { publicFilesPath: publicFiles() });
    app.synth();

    const published = publishedFiles(outdir);
    expect(published).toEqual([
      "downloads/coa-mcp-proxy-src.zip",
      "downloads/coa-mcp-proxy-src.zip.sha256",
      "runtime-config.json",
    ]);
    expect(
      published.filter((name) => /\.(html?|js|css|svg|map)$/.test(name)),
    ).toEqual([]);
  });

  test("the published directory is the one the MCP proxy's build writes", () => {
    // packages/mcp-proxy/scripts/pack-source.mjs (BUNDLE_ROOT); its own test
    // pins the same directory from the other side.
    expect(path.relative(Paths.root, Paths.mcpProxyBundle)).toBe(
      path.join("packages", "mcp-proxy", "bundle"),
    );
  });
});

describe("readRepoVersion (VERSION → runtime-config)", () => {
  test("returns the trimmed, bare-semver contents of the repository's VERSION file", () => {
    // Independently resolve the monorepo root (dir containing pnpm-workspace.yaml);
    // the VERSION both products share is one level above it. No hardcoded version,
    // so a bump does not break the test.
    let dir = __dirname;
    while (!fs.existsSync(path.join(dir, "pnpm-workspace.yaml"))) {
      const parent = path.dirname(dir);
      if (parent === dir) throw new Error("monorepo root not found");
      dir = parent;
    }
    const expected = fs
      .readFileSync(path.join(dir, "..", "VERSION"), "utf-8")
      .trim();

    const version = readRepoVersion();
    expect(version).toBe(expected);
    // The value is interpolated into the UI badge as `v{version}`, so it must
    // be a bare semver (no leading "v", no stray whitespace).
    expect(version).toMatch(/^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$/);
  });

  test("returns undefined when the VERSION file is missing (deploy is never blocked)", () => {
    const missing = path.join(
      fs.mkdtempSync(path.join(os.tmpdir(), "ver-")),
      "VERSION",
    );
    expect(readRepoVersion(missing)).toBeUndefined();
  });

  test("returns undefined for an empty or whitespace-only VERSION file", () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "ver-"));
    const empty = path.join(dir, "VERSION");
    fs.writeFileSync(empty, "   \n\t ");
    expect(readRepoVersion(empty)).toBeUndefined();
  });
});

describe("buildRuntimeConfig (version include/omit)", () => {
  const base = {
    region: "us-east-1",
    stage: "dev",
    authority: "https://issuer",
    clientId: "abc",
  };

  test("includes version when provided", () => {
    expect(buildRuntimeConfig({ ...base, version: "0.2.3" })).toMatchObject({
      version: "0.2.3",
    });
  });

  test("omits the version key entirely when undefined", () => {
    expect(buildRuntimeConfig(base)).not.toHaveProperty("version");
  });

  test("omits the version key when empty", () => {
    expect(buildRuntimeConfig({ ...base, version: "" })).not.toHaveProperty(
      "version",
    );
  });

  test("omits apiEndpoint and serveRuntimeArn when not provided", () => {
    const cfg = buildRuntimeConfig(base);
    expect(cfg).not.toHaveProperty("apiEndpoint");
    expect(cfg).not.toHaveProperty("serveRuntimeArn");
  });

  test("includes mcpRuntimeArn when provided", () => {
    expect(
      buildRuntimeConfig({ ...base, mcpRuntimeArn: "arn:aws:x:runtime/mcp" }),
    ).toMatchObject({ mcpRuntimeArn: "arn:aws:x:runtime/mcp" });
  });

  test("omits the mcpRuntimeArn key entirely when undefined", () => {
    expect(buildRuntimeConfig(base)).not.toHaveProperty("mcpRuntimeArn");
  });

  test("omits mcpRuntimeArn when empty", () => {
    expect(
      buildRuntimeConfig({ ...base, mcpRuntimeArn: "" }),
    ).not.toHaveProperty("mcpRuntimeArn");
  });

  test("includes graphSourcesEnabled: true when graph sources are on", () => {
    expect(
      buildRuntimeConfig({ ...base, graphSourcesEnabled: true }),
    ).toMatchObject({ graphSourcesEnabled: true });
  });

  test.each([undefined, false])(
    "omits the graphSourcesEnabled key when %p",
    (graphSourcesEnabled) => {
      expect(
        buildRuntimeConfig({ ...base, graphSourcesEnabled }),
      ).not.toHaveProperty("graphSourcesEnabled");
    },
  );
});

describe("EntryFilesStack runtime-config.json artifact (end-to-end)", () => {
  test("ships runtime-config.json carrying the repo VERSION", () => {
    // Resolve the repository's VERSION (one level above the monorepo root)
    // independently (no hardcoded value).
    let dir = __dirname;
    while (!fs.existsSync(path.join(dir, "pnpm-workspace.yaml"))) {
      dir = path.dirname(dir);
    }
    const expected = fs
      .readFileSync(path.join(dir, "..", "VERSION"), "utf-8")
      .trim();

    // Synth to a temp outdir and read the actual deploy artifact the
    // BucketDeployment ships — the version lands in this asset, not the
    // CloudFormation template, so this is the only place to assert the full
    // EntryFilesStack → runtime-config.json path.
    const outdir = fs.mkdtempSync(path.join(os.tmpdir(), "synth-"));
    const app = new cdk.App({
      outdir,
      context: { resource_prefix: DEFAULT_RESOURCE_PREFIX, env: "dev" },
    });
    webStack(app, "TestWebArtifact");
    app.synth();

    const configs: string[] = [];
    const walk = (d: string) => {
      for (const e of fs.readdirSync(d, { withFileTypes: true })) {
        const p = path.join(d, e.name);
        if (e.isDirectory()) walk(p);
        else if (e.name === "runtime-config.json")
          configs.push(fs.readFileSync(p, "utf-8"));
      }
    };
    walk(outdir);

    expect(configs.length).toBeGreaterThan(0);
    expect(configs.some((c) => c.includes(`"version":"${expected}"`))).toBe(
      true,
    );
  });

  test.each([
    [{}, false],
    [{ graph_sources: "on" }, true],
  ])(
    "writes graphSourcesEnabled only when graph sources are on (%p)",
    (extra, on) => {
      const outdir = fs.mkdtempSync(path.join(os.tmpdir(), "synth-"));
      const app = new cdk.App({
        outdir,
        context: {
          resource_prefix: DEFAULT_RESOURCE_PREFIX,
          env: "dev",
          ...extra,
        },
      });
      webStack(app, "TestWebGraphSources");
      app.synth();
      const configs: string[] = [];
      const walk = (d: string) => {
        for (const e of fs.readdirSync(d, { withFileTypes: true })) {
          const p = path.join(d, e.name);
          if (e.isDirectory()) walk(p);
          else if (e.name === "runtime-config.json")
            configs.push(fs.readFileSync(p, "utf-8"));
        }
      };
      walk(outdir);
      expect(configs.length).toBeGreaterThan(0);
      for (const c of configs) {
        if (on) expect(c).toContain(`"graphSourcesEnabled":true`);
        else expect(c).not.toContain("graphSourcesEnabled");
      }
    },
  );
});
