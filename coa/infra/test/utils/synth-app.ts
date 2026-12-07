// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Whole-app synthesis for tests, exactly as `cdk synth` runs it
 * (`tsx bin/app.ts`) but in a child process with NO AWS credentials and no
 * instance-metadata access: `bin/app.ts` reads SSM at module scope, so it
 * cannot be imported, and the child takes the app's credentialless path.
 */

import { execFileSync, spawn } from "child_process";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";

const INFRA_DIR = path.resolve(__dirname, "..", "..");
export const CHINA_REGION = "cn-northwest-1";
export const COMMERCIAL_REGION = "us-east-1";

export type Json = Record<string, any>;

/**
 * The addresses a deployment with the self-hosted identity provider is handed
 * by the addresses stack (`platform/addresses`): the entry's Elastic IP and the
 * Launchpad console's origin. The identity stack allocates no address and
 * refuses to synthesize without them, so every synthesis here is given these
 * documentation addresses unless its own context names others; a test of their
 * absence passes the key as an empty string. Stacks without the identity
 * provider read none of the three.
 */
export const ADDRESS_CONTEXT = {
  entry_eip_allocation_id: "eipalloc-0123456789abcdef0",
  entry_ip_address: "203.0.113.10",
  launchpad_origin: "https://203.0.113.20:8443",
} as const;

/** Render a CloudFormation value to text: Refs become `${Name}`, joins are joined. */
export function flat(value: unknown): string {
  if (typeof value === "string") return value;
  const v = value as Json;
  if (v && v["Fn::Join"]) {
    const [separator, parts] = v["Fn::Join"] as [string, unknown[]];
    return parts.map(flat).join(separator);
  }
  if (v && typeof v.Ref === "string") return `\${${v.Ref}}`;
  return JSON.stringify(value);
}

export function resourcesOfType(template: Json, type: string): Json[] {
  return Object.values<Json>(template.Resources ?? {}).filter(
    (r) => r.Type === type,
  );
}

/**
 * The deployment every synthesis here is named, unless its own context names
 * another: the app has no default prefix or environment
 * (lib/utils/deployment-name.ts). These are the names the tests' expectations
 * are written against (`coa-dev-serve`). They are a frozen live environment's,
 * which the app synthesizes only because no account is in reach here; a test
 * of a missing name passes the key as an empty string.
 */
/**
 * What EC2 takes as the description of a security group, and of a rule that
 * names an address range or a prefix list: up to 255 of these characters
 * (AWS::EC2::SecurityGroup, GroupDescription; EC2 API, IpRange). A rule that
 * names another security group may not hold an ampersand (UserIdGroupPair).
 * CloudFormation accepts any text; EC2 refuses the stack's resource at
 * creation, and the stack rolls back there.
 */
const SG_DESCRIPTION = /^[a-zA-Z0-9 ._\-:/()#,@[\]+=&;{}!$*]{0,255}$/;
const SG_PAIR_DESCRIPTION = /^[a-zA-Z0-9 ._\-:/()#,@[\]+=;{}!$*]{0,255}$/;
const SG_REFERENCES = [
  "SourceSecurityGroupId",
  "SourceSecurityGroupName",
  "DestinationSecurityGroupId",
];

/**
 * `<stack>/<logical id> <property>: <text>` for every security group
 * description and rule description EC2 would refuse. A description that is
 * not a literal string (a token the stack computes) is not judged.
 */
export function refusedSecurityGroupDescriptions(
  templates: Record<string, Json>,
): string[] {
  const refused: string[] = [];
  const judge = (
    where: string,
    text: unknown,
    rule: Json | undefined,
  ): void => {
    if (typeof text !== "string") return;
    const pair = rule !== undefined && SG_REFERENCES.some((key) => key in rule);
    if (!(pair ? SG_PAIR_DESCRIPTION : SG_DESCRIPTION).test(text)) {
      refused.push(`${where}: ${text}`);
    }
  };
  for (const [stack, template] of Object.entries(templates)) {
    for (const [id, resource] of Object.entries<Json>(
      template.Resources ?? {},
    )) {
      const properties: Json = resource.Properties ?? {};
      if (resource.Type === "AWS::EC2::SecurityGroup") {
        judge(
          `${stack}/${id} GroupDescription`,
          properties.GroupDescription,
          undefined,
        );
        for (const direction of [
          "SecurityGroupIngress",
          "SecurityGroupEgress",
        ]) {
          const rules: Json[] = Array.isArray(properties[direction])
            ? properties[direction]
            : [];
          rules.forEach((rule, i) =>
            judge(
              `${stack}/${id} ${direction}[${i}].Description`,
              rule.Description,
              rule,
            ),
          );
        }
      } else if (
        resource.Type === "AWS::EC2::SecurityGroupIngress" ||
        resource.Type === "AWS::EC2::SecurityGroupEgress"
      ) {
        judge(`${stack}/${id} Description`, properties.Description, properties);
      }
    }
  }
  return refused;
}

export const DEPLOYMENT_NAME_CONTEXT = {
  resource_prefix: "coa",
  env: "dev",
} as const;

/** The synthesized app: every stack's template, and which stacks each stack depends on. */
export interface SynthesizedApp {
  readonly templates: Record<string, Json>;
  /** Stack name → names of the stacks it depends on (assets left out). */
  readonly dependencies: Record<string, string[]>;
  /**
   * Stack name → container image asset tag → what the image is built from
   * (see {@link templatesByImageBuild}).
   */
  readonly imageBuilds: Record<string, Record<string, string>>;
  /**
   * Stack name → the termination protection its definition states. It is in
   * the cloud assembly manifest, not in the template: the CDK CLI sets the
   * deployed stack to this value on every deploy (`false` when unstated).
   */
  readonly terminationProtection: Record<string, boolean>;
}

/**
 * Synthesize the whole app in a child process for `region`, without AWS
 * credentials, and return every stack template by stack name plus the stack
 * dependency graph from the cloud assembly manifest. `extraEnv` is added to
 * the child's environment (for example `CDK_DEFAULT_ACCOUNT`, to take the
 * account-bound path without any credential).
 */
export function synthAppWithManifest(
  region: string,
  context: Record<string, string> = {},
  extraEnv: Record<string, string> = {},
): SynthesizedApp {
  context = { ...DEPLOYMENT_NAME_CONTEXT, ...context };
  const outdir = fs.mkdtempSync(path.join(os.tmpdir(), "coa-partition-"));
  // Start from the parent environment minus anything that could supply AWS
  // credentials, a region, or CDK settings.
  const env: Record<string, string> = {};
  for (const [key, value] of Object.entries(process.env)) {
    if (value === undefined) continue;
    if (/^(AWS_|CDK_|SCL_)/.test(key)) continue;
    env[key] = value;
  }
  Object.assign(env, {
    AWS_EC2_METADATA_DISABLED: "true",
    AWS_CONFIG_FILE: "/dev/null",
    AWS_SHARED_CREDENTIALS_FILE: "/dev/null",
    AWS_REGION: region,
    AWS_DEFAULT_REGION: region,
    CDK_DEFAULT_REGION: region,
    CDK_OUTDIR: outdir,
    CDK_CONTEXT_JSON: JSON.stringify({ ...ADDRESS_CONTEXT, ...context }),
    ...extraEnv,
  });
  try {
    execFileSync(process.execPath, [require.resolve("tsx/cli"), "bin/app.ts"], {
      cwd: INFRA_DIR,
      env,
      stdio: ["ignore", "ignore", "pipe"],
      maxBuffer: 64 * 1024 * 1024,
    });
    const templates: Record<string, Json> = {};
    for (const file of fs.readdirSync(outdir)) {
      const match = /^(.*)\.template\.json$/.exec(file);
      if (match) {
        templates[match[1]] = JSON.parse(
          fs.readFileSync(path.join(outdir, file), "utf8"),
        );
      }
    }
    const manifest = JSON.parse(
      fs.readFileSync(path.join(outdir, "manifest.json"), "utf8"),
    ) as {
      artifacts: Record<
        string,
        {
          type: string;
          dependencies?: string[];
          properties?: { terminationProtection?: boolean };
        }
      >;
    };
    const dependencies: Record<string, string[]> = {};
    const terminationProtection: Record<string, boolean> = {};
    for (const [name, artifact] of Object.entries(manifest.artifacts)) {
      if (artifact.type !== "aws:cloudformation:stack") continue;
      terminationProtection[name] =
        artifact.properties?.terminationProtection ?? false;
      dependencies[name] = (artifact.dependencies ?? [])
        .filter(
          (d) => manifest.artifacts[d]?.type === "aws:cloudformation:stack",
        )
        .sort();
    }
    return {
      templates,
      dependencies,
      imageBuilds: imageBuildsOf(outdir),
      terminationProtection,
    };
  } finally {
    fs.rmSync(outdir, { recursive: true, force: true });
  }
}

/** Stack name → image tag → what the image is built from, leaving its build context's files out. */
function imageBuildsOf(outdir: string): Record<string, Record<string, string>> {
  const builds: Record<string, Record<string, string>> = {};
  for (const file of fs.readdirSync(outdir)) {
    const match = /^(.*)\.assets\.json$/.exec(file);
    if (!match) continue;
    const manifest = JSON.parse(
      fs.readFileSync(path.join(outdir, file), "utf8"),
    ) as {
      dockerImages?: Record<string, { displayName?: string; source: Json }>;
    };
    for (const [tag, image] of Object.entries(manifest.dockerImages ?? {})) {
      // `directory` is the staged context, named after the tag.
      const { directory: _staged, ...build } = image.source;
      (builds[match[1]] ??= {})[tag] = JSON.stringify({
        image: image.displayName,
        ...build,
      });
    }
  }
  return builds;
}

/**
 * The templates of a synthesized app with every container image asset's tag
 * replaced by what the image is built from (the asset's name in its stack, the
 * Dockerfile, the build arguments, the platform), for comparing two syntheses.
 *
 * An image's tag is the hash of its build context, and for the six images
 * built from the repository root that context holds whole directories
 * (`libs/common/`, `packages/sources/`): a file a test run leaves or removes
 * there between two syntheses (pytest-cov deletes `.coverage` at its start and
 * writes it at its end) changes all six tags, though the app is the same. With
 * the tags replaced, two syntheses that differ only by such a file compare
 * equal, and one that changes how an image is built still does not.
 */
export function templatesByImageBuild(
  app: Pick<SynthesizedApp, "templates" | "imageBuilds">,
): Record<string, Json> {
  const named: Record<string, Json> = {};
  for (const [stack, template] of Object.entries(app.templates)) {
    const builds = Object.entries(app.imageBuilds[stack] ?? {});
    named[stack] =
      builds.length === 0
        ? template
        : (JSON.parse(JSON.stringify(template), (_key, value) =>
            typeof value === "string"
              ? builds.reduce(
                  (text, [tag, build]) => text.split(tag).join(build),
                  value,
                )
              : value,
          ) as Json);
  }
  return named;
}

/**
 * {@link synthApp} for a comparison with another synthesis: the templates as
 * {@link templatesByImageBuild} gives them.
 */
export function synthAppByImageBuild(
  region: string,
  context: Record<string, string> = {},
): Record<string, Json> {
  return templatesByImageBuild(synthAppWithManifest(region, context));
}

/** One container image asset of a synthesized app. */
export interface DockerImageAssetInfo {
  /** Stack whose asset manifest lists it. */
  readonly stack: string;
  /** The asset hash (the image's tag). */
  readonly hash: string;
  /** Dockerfile relative to the build context; undefined is `Dockerfile`. */
  readonly dockerFile?: string;
  readonly buildArgs: Record<string, string>;
  /** Every file of the staged build context, relative to it. */
  readonly files: string[];
}

function listFiles(dir: string, prefix = ""): string[] {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const relative = prefix ? `${prefix}/${entry.name}` : entry.name;
    return entry.isDirectory()
      ? listFiles(path.join(dir, entry.name), relative)
      : [relative];
  });
}

/** A copy of the repository's `coa/` tree, outside the source directory. */
export interface TreeCopy {
  /** The copy of `coa/`: the app synthesized from here takes this as its root. */
  readonly root: string;
  /** The copy's `infra/` directory, where the app is run. */
  readonly infraDir: string;
  /** Delete the copy. */
  remove(): void;
}

/**
 * Copy the `coa/` tree into a new directory under the system's temporary
 * directory, for a test that has to put files into the tree.
 *
 * The source directories are shared: the other test files of this project
 * synthesize the app from them at the same time, and `nx run-many -t test`
 * runs the Python projects' tests in them. A file or directory a test creates
 * there, however it is named, is listed by a synthesis that walks the tree,
 * and when the test removes it before the walk reaches it that synthesis
 * fails (`ENOENT ... scandir`). So such a test works on a copy.
 *
 * What is copied: every file git knows of (tracked, and untracked unless
 * ignored), so nothing a test run left behind comes along; the generated
 * Smithy output, which is ignored and which the app needs, without the
 * compiled files a run left in it; and the checkout's
 * `VERSION` and list of frozen environments, which the app reads one level
 * above `coa/`. Installed dependencies are not copied: every `node_modules`
 * next to a copied `package.json` is a link to the real one.
 */
export function copyTree(): TreeCopy {
  const source = path.resolve(INFRA_DIR, "..");
  const base = fs.mkdtempSync(path.join(os.tmpdir(), "coa-tree-"));
  const root = path.join(base, path.basename(source));
  const copyFile = (relative: string): void => {
    const from = path.join(source, relative);
    const to = path.join(root, relative);
    fs.mkdirSync(path.dirname(to), { recursive: true });
    try {
      const stat = fs.lstatSync(from);
      if (stat.isSymbolicLink()) fs.symlinkSync(fs.readlinkSync(from), to);
      else if (stat.isFile()) fs.copyFileSync(from, to);
    } catch (error) {
      // Deleted in the working tree and not committed yet: git still lists it.
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
    }
  };
  try {
    const listed = execFileSync(
      "git",
      ["ls-files", "-z", "--cached", "--others", "--exclude-standard"],
      { cwd: source, encoding: "utf8", maxBuffer: 64 * 1024 * 1024 },
    );
    for (const relative of listed.split("\0")) {
      if (relative) copyFile(relative);
    }
    fs.cpSync(
      path.join(source, "smithy-generated"),
      path.join(root, "smithy-generated"),
      {
        recursive: true,
        filter: (from) =>
          !["node_modules", "__pycache__"].includes(path.basename(from)),
      },
    );
    for (const above of [
      "VERSION",
      "platform/guard/frozen-environments.json",
    ]) {
      const from = path.join(source, "..", above);
      if (!fs.existsSync(from)) continue;
      fs.mkdirSync(path.dirname(path.join(base, above)), { recursive: true });
      fs.copyFileSync(from, path.join(base, above));
    }
    linkNodeModules(source, root, "");
  } catch (error) {
    fs.rmSync(base, { recursive: true, force: true });
    throw error;
  }
  return {
    root,
    infraDir: path.join(root, path.basename(INFRA_DIR)),
    remove: () => fs.rmSync(base, { recursive: true, force: true }),
  };
}

/** Link the `node_modules` of every package of `source` into its copy under `root`. */
function linkNodeModules(source: string, root: string, relative: string): void {
  const copied = path.join(root, relative);
  const installed = path.join(source, relative, "node_modules");
  if (
    fs.existsSync(path.join(copied, "package.json")) &&
    fs.existsSync(installed)
  ) {
    fs.symlinkSync(installed, path.join(copied, "node_modules"), "dir");
  }
  for (const entry of fs.readdirSync(copied, { withFileTypes: true })) {
    if (entry.isDirectory()) {
      linkNodeModules(source, root, path.join(relative, entry.name));
    }
  }
}

/**
 * Synthesize the whole app as {@link synthApp} does and return its container
 * image assets: hash, Dockerfile, build arguments and the staged build
 * context's file list. `infraDir` is the `infra/` directory of the tree to
 * synthesize: this checkout's, or a {@link copyTree}'s.
 */
export function synthAppDockerImages(
  region: string,
  context: Record<string, string> = {},
  infraDir: string = INFRA_DIR,
): DockerImageAssetInfo[] {
  context = { ...DEPLOYMENT_NAME_CONTEXT, ...context };
  const outdir = fs.mkdtempSync(path.join(os.tmpdir(), "coa-images-"));
  const env: Record<string, string> = {};
  for (const [key, value] of Object.entries(process.env)) {
    if (value === undefined) continue;
    if (/^(AWS_|CDK_|SCL_)/.test(key)) continue;
    env[key] = value;
  }
  Object.assign(env, {
    AWS_EC2_METADATA_DISABLED: "true",
    AWS_CONFIG_FILE: "/dev/null",
    AWS_SHARED_CREDENTIALS_FILE: "/dev/null",
    AWS_REGION: region,
    AWS_DEFAULT_REGION: region,
    CDK_DEFAULT_REGION: region,
    CDK_OUTDIR: outdir,
    CDK_CONTEXT_JSON: JSON.stringify({ ...ADDRESS_CONTEXT, ...context }),
  });
  try {
    execFileSync(process.execPath, [require.resolve("tsx/cli"), "bin/app.ts"], {
      cwd: infraDir,
      env,
      stdio: ["ignore", "ignore", "pipe"],
      maxBuffer: 64 * 1024 * 1024,
    });
    const images: DockerImageAssetInfo[] = [];
    for (const file of fs.readdirSync(outdir).sort()) {
      const match = /^(.*)\.assets\.json$/.exec(file);
      if (!match) continue;
      const manifest = JSON.parse(
        fs.readFileSync(path.join(outdir, file), "utf8"),
      ) as { dockerImages?: Record<string, { source: Json }> };
      for (const [hash, image] of Object.entries(manifest.dockerImages ?? {})) {
        images.push({
          stack: match[1],
          hash,
          dockerFile: image.source.dockerFile,
          buildArgs: image.source.dockerBuildArgs ?? {},
          files: listFiles(path.join(outdir, image.source.directory)).sort(),
        });
      }
    }
    return images;
  } finally {
    fs.rmSync(outdir, { recursive: true, force: true });
  }
}

/**
 * A stand-in for the SSM endpoint, in a process of its own (the synth child is
 * run synchronously): it answers every GetParameter with `config` as the
 * value of the deployment config, and nothing else. Local only.
 */
const CONFIG_SERVER = `
const http = require("http");
const fs = require("fs");
const [portFile, value] = process.argv.slice(1);
const server = http.createServer((request, response) => {
  request.resume();
  request.on("end", () => {
    const get = String(request.headers["x-amz-target"]).endsWith(".GetParameter");
    response.writeHead(get ? 200 : 400, { "content-type": "application/x-amz-json-1.1" });
    response.end(JSON.stringify(get
      ? { Parameter: { Name: "config", Type: "String", Value: value, Version: 1 } }
      : { __type: "ValidationException", message: "only GetParameter is served" }));
  });
});
server.listen(0, "127.0.0.1", () => fs.writeFileSync(portFile, String(server.address().port)));
`;

/**
 * Synthesize the whole app as {@link synthApp} does, with `config` as the
 * deployment config the app reads from SSM (`/<prefix>/config`). The app's
 * SSM client is pointed at a local stand-in; no AWS endpoint is contacted and
 * the credentials given to the child are made-up words. This is still the
 * credentialless path of the app (`CDK_DEFAULT_ACCOUNT` is not set).
 */
export function synthAppWithConfig(
  region: string,
  context: Record<string, string>,
  config: Json,
): Record<string, Json> {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "coa-config-"));
  const portFile = path.join(dir, "port");
  const server = spawn(
    process.execPath,
    ["-e", CONFIG_SERVER, portFile, JSON.stringify(config)],
    { stdio: "ignore" },
  );
  try {
    const pause = new Int32Array(new SharedArrayBuffer(4));
    for (let i = 0; i < 100 && !fs.existsSync(portFile); i += 1) {
      Atomics.wait(pause, 0, 0, 100);
    }
    const port = fs.readFileSync(portFile, "utf8");
    return synthAppWithManifest(region, context, {
      AWS_ENDPOINT_URL_SSM: `http://127.0.0.1:${port}`,
      AWS_ACCESS_KEY_ID: "not-a-credential",
      AWS_SECRET_ACCESS_KEY: "not-a-credential",
    }).templates;
  } finally {
    server.kill();
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

/**
 * Synthesize the whole app in a child process for `region`, without AWS
 * credentials, and return every stack template by stack name.
 */
export function synthApp(
  region: string,
  context: Record<string, string> = {},
): Record<string, Json> {
  return synthAppWithManifest(region, context).templates;
}

/** Every stack `stack` needs deployed first, directly or through another stack. */
export function transitiveDependencies(
  dependencies: Record<string, string[]>,
  stack: string,
): string[] {
  const seen = new Set<string>();
  const visit = (name: string): void => {
    for (const dependency of dependencies[name] ?? []) {
      if (!seen.has(dependency)) {
        seen.add(dependency);
        visit(dependency);
      }
    }
  };
  visit(stack);
  return [...seen].sort();
}

/** One thing that runs code and has an environment. */
export interface ComputeUnit {
  /** Stack name as synthesized (`coa-dev-serve`). */
  readonly stack: string;
  /** Logical id of the resource (plus the container name for a task). */
  readonly id: string;
  readonly kind: "lambda" | "container" | "runtime";
  /** Variable name → value as it stands in the template (a string or an intrinsic). */
  readonly env: Record<string, unknown>;
  /** Logical id of the execution/task role, when the template names it by Ref or GetAtt. */
  readonly roleId?: string;
}

function roleIdOf(value: unknown): string | undefined {
  const v = value as Json | undefined;
  if (!v) return undefined;
  if (Array.isArray(v["Fn::GetAtt"])) return String(v["Fn::GetAtt"][0]);
  if (typeof v.Ref === "string") return v.Ref;
  return undefined;
}

/**
 * Every Lambda function, ECS container and AgentCore runtime of the given
 * templates with its environment. Found by resource type, never by a list of
 * names, so a new unit is covered the day it is added.
 */
export function computeUnits(templates: Record<string, Json>): ComputeUnit[] {
  const units: ComputeUnit[] = [];
  for (const [stack, template] of Object.entries(templates)) {
    for (const [id, resource] of Object.entries<Json>(
      template.Resources ?? {},
    )) {
      const properties: Json = resource.Properties ?? {};
      if (resource.Type === "AWS::Lambda::Function") {
        units.push({
          stack,
          id,
          kind: "lambda",
          env: properties.Environment?.Variables ?? {},
          roleId: roleIdOf(properties.Role),
        });
      } else if (resource.Type === "AWS::ECS::TaskDefinition") {
        for (const container of properties.ContainerDefinitions ?? []) {
          const env: Record<string, unknown> = {};
          for (const entry of container.Environment ?? []) {
            env[entry.Name] = entry.Value;
          }
          units.push({
            stack,
            id: `${id}/${flat(container.Name)}`,
            kind: "container",
            env,
            roleId: roleIdOf(properties.TaskRoleArn),
          });
        }
      } else if (resource.Type === "AWS::BedrockAgentCore::Runtime") {
        units.push({
          stack,
          id,
          kind: "runtime",
          env: properties.EnvironmentVariables ?? {},
          roleId: roleIdOf(properties.RoleArn),
        });
      }
    }
  }
  return units;
}

/** Every IAM policy statement of the templates, with where it was found. */
export function policyStatements(
  templates: Record<string, Json>,
): { stack: string; id: string; roles: string[]; statement: Json }[] {
  const found: {
    stack: string;
    id: string;
    roles: string[];
    statement: Json;
  }[] = [];
  for (const [stack, template] of Object.entries(templates)) {
    for (const [id, resource] of Object.entries<Json>(
      template.Resources ?? {},
    )) {
      const properties: Json = resource.Properties ?? {};
      const documents: { roles: string[]; document: Json }[] = [];
      if (
        resource.Type === "AWS::IAM::Policy" ||
        resource.Type === "AWS::IAM::ManagedPolicy"
      ) {
        documents.push({
          roles: (properties.Roles ?? []).map((r: Json) => String(r.Ref)),
          document: properties.PolicyDocument ?? {},
        });
      } else if (resource.Type === "AWS::IAM::Role") {
        for (const inline of properties.Policies ?? []) {
          documents.push({
            roles: [id],
            document: inline.PolicyDocument ?? {},
          });
        }
      }
      for (const { roles, document } of documents) {
        for (const statement of document.Statement ?? []) {
          found.push({ stack, id, roles, statement });
        }
      }
    }
  }
  return found;
}

/** The actions of a statement as a list. */
export function actionsOf(statement: Json): string[] {
  const actions = statement.Action ?? [];
  return Array.isArray(actions) ? actions : [actions];
}
