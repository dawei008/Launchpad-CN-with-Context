// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * What each container image built from the repository root has in its build
 * context: the paths its build reads, and nothing else.
 *
 * CDK names an image asset by a hash of its whole staged build context (plus
 * the Dockerfile path, the build arguments and the platform), not of what the
 * Dockerfile copies. Five images are built with the repository root as their
 * context. If they all took the one context the root `.dockerignore`
 * admits, a change to any file in it would give all five a new name: the next
 * deploy would build each of them again and update every stack that runs one,
 * although four of them are byte for byte what they were.
 *
 * So each image declares its own context here, and `imageAssetSource()`
 * (image-build-sources.ts) turns it into the asset's `exclude`. A file is in an
 * image's context only if that image's build reads it; a change to it renames
 * the images that read it and no other.
 *
 * A directory a Dockerfile copies only to `pip install` it (`libs/common/`,
 * `packages/sources/`) is narrowed to what the wheel is built from: its
 * `pyproject.toml` and its `src/`. Its tests are no part of any image.
 *
 * What a test, lint or local build run leaves behind inside those paths
 * (`IMAGE_CONTEXT_LEFTOVERS`) is left out of every context.
 *
 * The root `.dockerignore` stays, for two builds that do not go through CDK
 * asset staging: `docker build` in the staged directory itself (CDK copies the
 * file there, so it must admit every path listed here), and a build by hand
 * from the repository root (scripts/deploy-serve.sh). CDK copies it into
 * every one of these contexts
 * whatever is excluded, so a change to it does rename all five images.
 * infra/test/image-build-contexts.test.ts holds the two files together.
 *
 * The images with a directory of their own as context (`packages/vkg`,
 * `entry`, `idp/keycloak`, `idp/jwks-proxy`) are not listed: a `.dockerignore`
 * in that directory says what they take.
 */

import type { ImageName } from "./image-build-sources";

/** The images built with the repository root as their build context. */
export type RootContextImage = Extract<
  ImageName,
  | "context-manager"
  | "ontology-engine"
  | "enrichment"
  | "kg-build"
  | "preprocessing"
>;

/** The shared library, as `pip install` reads it. */
const COMMON = ["libs/common/pyproject.toml", "libs/common/src/"];

/** The control-plane models `make setup` generates (untracked), a package of their own. */
const CONTROL_PLANE_MODELS = ["smithy-generated/control-plane-python-server/"];

/** The sources package, as `pip install` reads it. */
const SOURCES = ["packages/sources/pyproject.toml", "packages/sources/src/"];

/** The two checks every one of these images runs as its last build steps. */
const BUILD_CHECKS = [
  "scripts/image_import_check.py",
  "scripts/pip_sbom_check.py",
];

/**
 * Per image: the paths, relative to the repository root, its Dockerfile
 * copies. A directory ends with a slash. The Dockerfile itself is not listed:
 * it is added by `imageContextExclude()`.
 */
export const IMAGE_BUILD_CONTEXTS: Readonly<
  Record<RootContextImage, readonly string[]>
> = {
  // The query service and the MCP server: one image, two entry points.
  "context-manager": [
    "uv.lock",
    "scripts/uv_lock_constraints.py",
    ...COMMON,
    "packages/context-manager/pyproject.toml",
    "packages/context-manager/src/",
    "packages/mcp-server/pyproject.toml",
    "packages/mcp-server/src/",
    ...BUILD_CHECKS,
  ],
  "ontology-engine": [
    ...COMMON,
    ...CONTROL_PLANE_MODELS,
    "packages/ontology-engine/requirements.txt",
    "packages/ontology-engine/src/",
    // Sample data the image carries as /app/fixtures/sample_data.
    "packages/ontology-engine/tests/fixtures/data-catalog/sample_data/",
    ...BUILD_CHECKS,
  ],
  enrichment: [...COMMON, ...CONTROL_PLANE_MODELS, ...SOURCES, ...BUILD_CHECKS],
  "kg-build": [
    ...COMMON,
    ...CONTROL_PLANE_MODELS,
    "packages/sources/documents/kg-build/requirements.txt",
    ...SOURCES,
    ...BUILD_CHECKS,
  ],
  preprocessing: [
    ...COMMON,
    ...CONTROL_PLANE_MODELS,
    "packages/sources/documents/preprocessing/constraints.txt",
    "packages/sources/documents/preprocessing/requirements.txt",
    ...SOURCES,
    ...BUILD_CHECKS,
  ],
};

/**
 * What a test, lint or local build run leaves in the tree, as ignore patterns.
 * No build reads any of it. pytest-cov deletes `.coverage` at the start of a
 * run and writes it at the end, so with it in a context two syntheses of one
 * commit disagree; `*.egg-info` lands under a `src/` a context takes whole.
 *
 * The root `.dockerignore` ends with the same patterns.
 */
export const IMAGE_CONTEXT_LEFTOVERS: readonly string[] = [
  "**/__pycache__",
  "**/*.pyc",
  "**/*.egg-info",
  "**/.pytest_cache",
  "**/.coverage",
  "**/.coverage.*",
  "**/htmlcov",
  "**/coverage.xml",
  "**/junit.xml",
  "**/.venv",
  "**/.ruff_cache",
  "**/.mypy_cache",
];

/** Whether `image` is built with the repository root as its context. */
export function isRootContextImage(
  image: ImageName,
): image is RootContextImage {
  return Object.prototype.hasOwnProperty.call(IMAGE_BUILD_CONTEXTS, image);
}

/**
 * The `exclude` of the image asset of `image`, built from `dockerfile`
 * (relative to the repository root): nothing
 * but the image's own paths and that one Dockerfile, less the leftovers.
 *
 * CDK reads the patterns after the lines of the root `.dockerignore`, and the
 * last pattern that matches a path decides. `*` therefore drops whatever that
 * file admitted, each `!path` takes one of the image's own paths back, and the
 * leftovers come last because a `!directory/` would otherwise take them back
 * with the directory.
 */
export function imageContextExclude(
  image: RootContextImage,
  dockerfile: string,
): string[] {
  return [
    "*",
    ...IMAGE_BUILD_CONTEXTS[image].map((entry) => `!${entry}`),
    `!${dockerfile}`,
    ...IMAGE_CONTEXT_LEFTOVERS,
  ];
}
