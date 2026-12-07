// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * What a test or lint run leaves in the tree must not be part of any container
 * image's build context.
 *
 * The images take directories whole (`libs/common/src/`, `packages/sources/src/`,
 * a package's `src/`), and the tests of every project write next to them:
 * pytest-cov's `.coverage`, mypy's and ruff's caches, the coverage and JUnit
 * reports, `__pycache__`. Each such file in a context changes the asset hash
 * of every image that has it: a rebuild on the next deploy for no change, and
 * two syntheses of one commit that disagree.
 *
 * The app is synthesized, such files are created in every project an image is
 * built from, and it is synthesized again: every image must keep its hash and
 * its staged file list.
 *
 * Both syntheses run in a copy of the tree under the system's temporary
 * directory ({@link copyTree}), and the files are created in that copy. The
 * source directories themselves are never written: the other test files of
 * this project synthesize the app from them at the same time, and `nx run-many
 * -t test` runs the Python projects' tests in them. A directory created there
 * and removed again can make a synthesis that is walking the tree fail
 * (`ENOENT ... scandir`), and a project's own pytest-cov run reads a file
 * named `.coverage`. In a copy the files can carry the names a real run gives
 * them.
 */

import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import {
  CHINA_REGION,
  copyTree,
  synthAppDockerImages,
  type DockerImageAssetInfo,
  type TreeCopy,
} from "./utils/synth-app";

const ROOT = path.resolve(__dirname, "..", "..");

/**
 * Files a test, lint or local build run writes. Each is created in the project
 * directory, where a run started there leaves it, and under the project's
 * `src/`, which the images take whole.
 */
const LEFT_BY_A_RUN = [
  ".coverage",
  ".coverage.host.12345.XabcdeX", // pytest-cov's per-process data files
  ".mypy_cache/3.12/module.data.json",
  ".ruff_cache/0.15.14/content",
  ".pytest_cache/v/cache/lastfailed",
  "htmlcov/index.html",
  "coverage.xml",
  "junit.xml",
  "__pycache__/module.cpython-312.pyc",
  "left_by_a_run/__pycache__/module.cpython-312.pyc",
  "left_by_a_run.egg-info/PKG-INFO",
];
const ARTIFACTS = [
  ...LEFT_BY_A_RUN,
  ...LEFT_BY_A_RUN.map((file) => `src/${file}`),
  "tests/coverage.xml",
  "tests/junit.xml",
];

/** The projects an image is built from: their tests write into these directories. */
const PROJECTS = [
  "libs/common",
  "packages/sources",
  "packages/context-manager",
  "packages/mcp-server",
  "packages/ontology-engine",
  "packages/vkg",
  "entry",
];

const IGNORED =
  /(^|\/)(\.coverage(\.[^/]*)?|\.mypy_cache|\.ruff_cache|\.pytest_cache|htmlcov|__pycache__|[^/]*\.egg-info|coverage\.xml|junit\.xml)(\/|$)|\.pyc$/;

/**
 * A name for an image that does not change with its hash: its stack and
 * Dockerfile, and for an image built from a directory of its own (three of
 * them in the identity stack) the first file of its context besides those.
 */
function key(image: DockerImageAssetInfo): string {
  if (image.dockerFile !== undefined) {
    return `${image.stack}:${image.dockerFile}`;
  }
  const first = image.files.find(
    (file) => file !== "Dockerfile" && file !== ".dockerignore",
  );
  return `${image.stack}:Dockerfile${first ? ` (${first})` : ""}`;
}

function byKey(
  images: DockerImageAssetInfo[],
): Record<string, DockerImageAssetInfo> {
  return Object.fromEntries(images.map((image) => [key(image), image]));
}

describe("container image build contexts and test artifacts", () => {
  let tree: TreeCopy;
  let before: Record<string, DockerImageAssetInfo>;
  let after: Record<string, DockerImageAssetInfo>;
  const created: string[] = [];

  beforeAll(() => {
    tree = copyTree();
    before = byKey(synthAppDockerImages(CHINA_REGION, {}, tree.infraDir));
    for (const project of PROJECTS) {
      for (const artifact of ARTIFACTS) {
        const file = path.join(tree.root, project, artifact);
        fs.mkdirSync(path.dirname(file), { recursive: true });
        fs.writeFileSync(file, `left by a test run ${Date.now()}\n`);
        created.push(file);
      }
    }
    after = byKey(synthAppDockerImages(CHINA_REGION, {}, tree.infraDir));
  }, 600_000);

  afterAll(() => {
    tree?.remove();
  });

  it("the app has the ten images this is about, six of them built from the repository root", () => {
    expect(Object.keys(before).sort()).toEqual([
      "coa-dev-identity:Dockerfile (default.conf.template)",
      "coa-dev-identity:Dockerfile (entrypoint.sh)",
      "coa-dev-identity:Dockerfile (requirements.txt)",
      "coa-dev-mcp:packages/context-manager/Dockerfile",
      "coa-dev-ontology:packages/ontology-engine/Dockerfile",
      "coa-dev-serve:packages/context-manager/Dockerfile",
      "coa-dev-sources:packages/sources/database/enrichment/Dockerfile",
      "coa-dev-sources:packages/sources/documents/kg-build/Dockerfile",
      "coa-dev-sources:packages/sources/documents/preprocessing/Dockerfile",
      "coa-dev-vkg:Dockerfile (entrypoint.sh)",
    ]);
    const root = Object.values(before).filter((image) =>
      image.files.some((file) => file.startsWith("libs/common/")),
    );
    expect(root.map(key).sort()).toEqual([
      "coa-dev-mcp:packages/context-manager/Dockerfile",
      "coa-dev-ontology:packages/ontology-engine/Dockerfile",
      "coa-dev-serve:packages/context-manager/Dockerfile",
      "coa-dev-sources:packages/sources/database/enrichment/Dockerfile",
      "coa-dev-sources:packages/sources/documents/kg-build/Dockerfile",
      "coa-dev-sources:packages/sources/documents/preprocessing/Dockerfile",
    ]);
    // Every project above feeds at least one image.
    const staged = Object.values(before).flatMap((image) => image.files);
    for (const prefix of [
      "libs/common/src/",
      "packages/sources/src/",
      "packages/context-manager/src/",
      "packages/mcp-server/src/",
      "packages/ontology-engine/src/",
      "translate-server.py", // packages/vkg
      "src/coa_entry/", // entry
    ]) {
      expect({
        prefix,
        staged: staged.some((file) => file.startsWith(prefix)),
      }).toEqual({ prefix, staged: true });
    }
  });

  it("works on a copy outside the source tree, and the copy is the same tree", () => {
    const outside = (directory: string, of: string): boolean =>
      path.relative(of, directory).startsWith("..");
    expect(outside(tree.root, ROOT)).toBe(true);
    expect(outside(tree.root, path.resolve(ROOT, ".."))).toBe(true);
    expect(outside(tree.root, fs.realpathSync(os.tmpdir()))).toBe(false);
    for (const file of created) {
      expect(outside(file, tree.root)).toBe(false);
    }
    // The copy is what the checkout is: same sources, byte for byte.
    for (const file of [
      "pnpm-workspace.yaml",
      "infra/lib/utils/image-build-contexts.ts",
      "libs/common/pyproject.toml",
      "packages/sources/database/enrichment/Dockerfile",
      "entry/Dockerfile",
    ]) {
      expect({
        file,
        same: fs
          .readFileSync(path.join(tree.root, file))
          .equals(fs.readFileSync(path.join(ROOT, file))),
      }).toEqual({ file, same: true });
    }
  });

  it("the files were really there for the second synthesis", () => {
    expect(created.length).toBe(PROJECTS.length * ARTIFACTS.length);
    for (const file of created) {
      expect({ file, there: fs.existsSync(file) }).toEqual({
        file,
        there: true,
      });
    }
    expect(Object.keys(after).sort()).toEqual(Object.keys(before).sort());
  });

  it("every image keeps its asset hash", () => {
    for (const [name, image] of Object.entries(before)) {
      expect({ name, hash: after[name].hash }).toEqual({
        name,
        hash: image.hash,
      });
    }
  });

  it("every image keeps its staged file list, with no test artifact in it", () => {
    for (const [name, image] of Object.entries(after)) {
      expect({ name, files: image.files }).toEqual({
        name,
        files: before[name].files,
      });
      expect({
        name,
        artifacts: image.files.filter((file) => IGNORED.test(file)),
      }).toEqual({ name, artifacts: [] });
    }
  });

  it("what a build needs is still staged", () => {
    const serve = after["coa-dev-serve:packages/context-manager/Dockerfile"];
    for (const needed of [
      "uv.lock",
      "libs/common/pyproject.toml",
      "packages/context-manager/pyproject.toml",
      "packages/context-manager/src/coa_serve/main.py",
      "packages/mcp-server/src/coa_mcp/server.py",
    ]) {
      expect(serve.files).toContain(needed);
    }
    expect(
      serve.files.some((file) => file.startsWith("libs/common/src/")),
    ).toBe(true);
  });
});
