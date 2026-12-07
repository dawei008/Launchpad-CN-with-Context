// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Each container image has in its build context only what its own build
 * reads, so a change renames (and rebuilds) only the images that read the
 * changed file.
 *
 * Three parts:
 *
 *  1. What is declared (lib/utils/image-build-contexts.ts) against what the
 *     Dockerfiles copy and what the root `.dockerignore` admits. No synthesis.
 *  2. One change at a time, and which image assets get another hash. The
 *     assets are created here exactly as the stacks create them
 *     (`imageAssetSource()` spread into a `DockerImageAsset`), on a private
 *     copy of the tree: a change to a file an image reads would otherwise
 *     reach every other test that synthesizes the app while this one runs.
 *  3. The whole app, synthesized once: every stack's image asset has the
 *     context declared for it, and each staged context holds every path its
 *     Dockerfile copies.
 */

import { execFileSync } from "child_process";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";
import * as cdk from "aws-cdk-lib";
import { DockerImageAsset } from "aws-cdk-lib/aws-ecr-assets";
import {
  IMAGE_BUILD_CONTEXTS,
  IMAGE_CONTEXT_LEFTOVERS,
  RootContextImage,
  imageContextExclude,
  isRootContextImage,
} from "../lib/utils/image-build-contexts";
import { ImageName, imageAssetSource } from "../lib/utils/image-build-sources";
import {
  CHINA_REGION,
  synthAppDockerImages,
  type DockerImageAssetInfo,
} from "./utils/synth-app";

const ROOT = path.resolve(__dirname, "..", "..");

/** The Dockerfile each stack builds its image from when no mirror is set. */
const STOCK_DOCKERFILES: Record<RootContextImage, string> = {
  "context-manager": "packages/context-manager/Dockerfile",
  "ontology-engine": "packages/ontology-engine/Dockerfile",
  enrichment: "packages/sources/database/enrichment/Dockerfile",
  "kg-build": "packages/sources/documents/kg-build/Dockerfile",
  preprocessing: "packages/sources/documents/preprocessing/Dockerfile",
};
const IMAGES = Object.keys(STOCK_DOCKERFILES) as RootContextImage[];
const SOURCES_IMAGES: RootContextImage[] = [
  "enrichment",
  "kg-build",
  "preprocessing",
];

const LEFTOVER =
  /(^|\/)(__pycache__|\.pytest_cache|\.coverage(\.[^/]*)?|htmlcov|coverage\.xml|junit\.xml|\.venv|\.ruff_cache|\.mypy_cache|[^/]*\.egg-info)(\/|$)|\.pyc$/;

/** Non-blank, non-comment lines of an ignore file, in file order. */
function ignoreLines(file: string): string[] {
  return fs
    .readFileSync(file, "utf8")
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line !== "" && !line.startsWith("#"));
}

/** The paths a Dockerfile copies from its build context (not from a build stage). */
function copySources(dockerfile: string): string[] {
  const text = fs.readFileSync(dockerfile, "utf8").replace(/\\\n/g, " ");
  const sources: string[] = [];
  for (const line of text.split("\n")) {
    const match = /^\s*(?:COPY|ADD)\s+(.*)$/i.exec(line);
    if (!match) continue;
    const tokens = match[1].trim().split(/\s+/);
    if (tokens.some((token) => token.startsWith("--from="))) continue;
    const paths = tokens.filter((token) => !token.startsWith("--"));
    sources.push(...paths.slice(0, -1));
  }
  return sources;
}

/** Whether `file` is `entry` itself or, for a directory entry, below it. */
function under(file: string, entry: string): boolean {
  return entry.endsWith("/") ? file.startsWith(entry) : file === entry;
}

/** A path of the tree as a directory prefix or a file, as the tree has it. */
function asEntry(relative: string): string {
  const bare = relative.replace(/\/$/, "");
  return fs.statSync(path.join(ROOT, bare)).isDirectory() ? `${bare}/` : bare;
}

// ── 1. what is declared ────────────────────────────────────────────────────

describe("image build contexts — what each image declares", () => {
  it("covers the five images built from the repository root, and only those", () => {
    expect(Object.keys(IMAGE_BUILD_CONTEXTS).sort()).toEqual(
      [...IMAGES].sort(),
    );
    for (const image of [
      "vkg",
      "entry",
      "keycloak",
      "jwks-proxy",
    ] as ImageName[]) {
      expect(isRootContextImage(image)).toBe(false);
    }
  });

  it.each(IMAGES)(
    "%s: every declared path exists, as a file or as a directory with a trailing slash",
    (image) => {
      for (const entry of IMAGE_BUILD_CONTEXTS[image]) {
        expect({ entry, asInTree: asEntry(entry) }).toEqual({
          entry,
          asInTree: entry,
        });
      }
      expect(new Set(IMAGE_BUILD_CONTEXTS[image]).size).toBe(
        IMAGE_BUILD_CONTEXTS[image].length,
      );
    },
  );

  const DOCKERFILES = IMAGES.map(
    (image) => [image, STOCK_DOCKERFILES[image]] as const,
  );

  it.each(DOCKERFILES)(
    "%s: the context holds every path %s copies, and no path it does not copy",
    (image, dockerfile) => {
      const declared = IMAGE_BUILD_CONTEXTS[image];
      const copied = copySources(path.join(ROOT, dockerfile)).map(asEntry);
      expect(copied.length).toBeGreaterThan(0);
      // A copied path is declared itself, lies in a declared directory, or -
      // a directory copied only to be pip-installed - is declared in parts.
      const notInContext = copied.filter(
        (source) =>
          !declared.some(
            (entry) => under(source, entry) || under(entry, source),
          ),
      );
      expect({ dockerfile, notInContext }).toEqual({
        dockerfile,
        notInContext: [],
      });
      const neverCopied = declared.filter(
        (entry) =>
          !copied.some((source) => under(entry, source) || entry === source),
      );
      expect({ dockerfile, neverCopied }).toEqual({
        dockerfile,
        neverCopied: [],
      });
    },
  );

  it("no context takes a tests directory, but for the sample data the ontology engine image carries", () => {
    const tests = IMAGES.flatMap((image) =>
      IMAGE_BUILD_CONTEXTS[image]
        .filter((entry) => /(^|\/)tests?\//.test(entry))
        .map((entry) => `${image}: ${entry}`),
    );
    expect(tests).toEqual([
      "ontology-engine: packages/ontology-engine/tests/fixtures/data-catalog/sample_data/",
    ]);
  });

  it("a package copied whole to be pip-installed builds its wheel from pyproject.toml and src/ alone", () => {
    // The Dockerfiles copy libs/common/ and packages/sources/ whole and run
    // `pip install <directory>`; the contexts hold only pyproject.toml and
    // src/ of each. That is the same wheel as long as the wheel is built from
    // src/ and the project metadata names no other file.
    const projects = ["libs/common", "packages/sources"];
    const read = JSON.parse(
      execFileSync(
        "python3",
        [
          "-c",
          "import json, sys, tomllib\n" +
            "print(json.dumps({p: tomllib.load(open(p + '/pyproject.toml', 'rb')) for p in sys.argv[1:]}))",
          ...projects,
        ],
        { encoding: "utf8", cwd: ROOT },
      ),
    ) as Record<string, Record<string, any>>;
    for (const project of projects) {
      const pyproject = read[project];
      expect(pyproject["build-system"]["build-backend"]).toBe(
        "hatchling.build",
      );
      const wheel = pyproject.tool.hatch.build.targets.wheel;
      expect(Object.keys(wheel)).toEqual(["packages"]);
      for (const pkg of wheel.packages as string[]) {
        expect(pkg.startsWith("src/")).toBe(true);
      }
      expect(Object.keys(pyproject.tool.hatch.build)).toEqual(["targets"]);
      expect(Object.keys(pyproject.tool.hatch.build.targets)).toEqual([
        "wheel",
      ]);
      // Metadata that would read a file outside pyproject.toml and src/.
      for (const key of ["readme", "license", "license-files", "dynamic"]) {
        expect({ project, key, value: pyproject.project[key] }).toEqual({
          project,
          key,
          value: undefined,
        });
      }
      for (const image of IMAGES) {
        const entries = IMAGE_BUILD_CONTEXTS[image].filter((entry) =>
          entry.startsWith(`${project}/`),
        );
        if (entries.length === 0) continue;
        expect(entries).toEqual(
          expect.arrayContaining([
            `${project}/pyproject.toml`,
            `${project}/src/`,
          ]),
        );
      }
    }
  });
});

describe("image build contexts — the asset's exclude", () => {
  it.each(IMAGES)(
    "%s: everything out, its own paths and its Dockerfile back in, the leftovers last",
    (image) => {
      const dockerfile = STOCK_DOCKERFILES[image];
      const exclude = imageContextExclude(image, dockerfile);
      expect(exclude).toEqual([
        "*",
        ...IMAGE_BUILD_CONTEXTS[image].map((entry) => `!${entry}`),
        `!${dockerfile}`,
        ...IMAGE_CONTEXT_LEFTOVERS,
      ]);
      // The last matching pattern decides: a leftover pattern above a
      // re-included directory would be taken back with the directory.
      const lastReinclude = exclude.reduce(
        (last, pattern, index) => (pattern.startsWith("!") ? index : last),
        -1,
      );
      for (const pattern of IMAGE_CONTEXT_LEFTOVERS) {
        expect(exclude.indexOf(pattern)).toBeGreaterThan(lastReinclude);
      }
      // What the stacks spread into the asset.
      expect(imageAssetSource(new cdk.App(), image, dockerfile)).toEqual({
        file: dockerfile,
        exclude,
      });
    },
  );

  it("an image built from the repository root needs its Dockerfile's path", () => {
    expect(() => imageAssetSource(new cdk.App(), "enrichment")).toThrow(
      /enrichment .* needs the path of its Dockerfile/,
    );
  });

  it("the leftovers cover what test, lint and local build runs write", () => {
    for (const leftover of [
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
    ]) {
      expect(IMAGE_CONTEXT_LEFTOVERS).toContain(leftover);
    }
  });
});

describe("image build contexts — the root .dockerignore", () => {
  const lines = ignoreLines(path.join(ROOT, ".dockerignore"));
  const lastReinclude = lines.reduce(
    (last, line, index) => (line.startsWith("!") ? index : last),
    -1,
  );

  it("ignores everything first", () => {
    expect(lines[0]).toBe("*");
  });

  it("admits exactly what the five contexts declare, their Dockerfiles, and the image built by hand", () => {
    // docker applies the file again in the staged context, so a declared path
    // it does not admit would be missing from the build; a path it admits that
    // no build reads is stale.
    const admitted = lines
      .filter((line) => line.startsWith("!"))
      .map((line) => line.slice(1))
      .sort();
    const expected = [
      ...new Set([
        ...IMAGES.flatMap((image) => IMAGE_BUILD_CONTEXTS[image]),
        ...Object.values(STOCK_DOCKERFILES),
      ]),
    ].sort();
    expect(admitted).toEqual(expected);
  });

  it("ends with the leftovers, below every re-include", () => {
    expect(lines.slice(lastReinclude + 1)).toEqual([
      ...IMAGE_CONTEXT_LEFTOVERS,
    ]);
    expect(
      lines.slice(1, lastReinclude + 1).every((l) => l.startsWith("!")),
    ).toBe(true);
  });
});

// ── 2. one change, and which images get another hash ───────────────────────

/** Directory and file names that are never copied into the private tree. */
const NOT_COPIED = new Set([
  "node_modules",
  "cdk.out",
  ".git",
  "dist",
  "build",
]);

/**
 * Copy `relative` (a file or a directory) of the repository into `target`,
 * thinned out: every directory is kept, with its first two files by name and
 * every file in `keep`. Which paths an image's context takes does not depend
 * on how many files a directory holds, and each case below stages the five
 * contexts again.
 */
function copyIntoTree(
  relative: string,
  target: string,
  keep: Set<string>,
): void {
  const source = path.join(ROOT, relative);
  let entries: fs.Dirent[] | undefined;
  try {
    if (fs.statSync(source).isDirectory()) {
      entries = fs.readdirSync(source, { withFileTypes: true });
    }
  } catch {
    // Removed while this ran (the Python projects' own test runs write and
    // delete files in the tree next to this one).
    return;
  }
  if (entries === undefined) {
    const destination = path.join(target, relative);
    fs.mkdirSync(path.dirname(destination), { recursive: true });
    try {
      fs.copyFileSync(source, destination);
    } catch {
      // As above.
    }
    return;
  }
  let files = 0;
  for (const entry of entries.sort((a, b) => (a.name < b.name ? -1 : 1))) {
    if (NOT_COPIED.has(entry.name) || LEFTOVER.test(entry.name)) continue;
    const child = path.join(relative, entry.name);
    if (entry.isDirectory()) {
      copyIntoTree(child, target, keep);
    } else if (keep.has(child) || files < 2) {
      files += keep.has(child) ? 0 : 1;
      copyIntoTree(child, target, keep);
    }
  }
}

interface Built {
  readonly hash: string;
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

/**
 * The five image assets over `root`, created as the stacks create them, with
 * `context` as the CDK context: each one's asset hash and staged files.
 */
function buildAssets(
  root: string,
  context: Record<string, string> = {},
): Record<RootContextImage, Built> {
  const outdir = fs.mkdtempSync(path.join(os.tmpdir(), "coa-contexts-out-"));
  try {
    const app = new cdk.App({ outdir, context });
    const stack = new cdk.Stack(app, "Images");
    const built = {} as Record<RootContextImage, Built>;
    for (const image of IMAGES) {
      const asset = new DockerImageAsset(stack, `Image-${image}`, {
        directory: root,
        ...imageAssetSource(stack, image, STOCK_DOCKERFILES[image]),
      });
      built[image] = {
        hash: asset.assetHash,
        files: listFiles(path.join(outdir, `asset.${asset.assetHash}`)).sort(),
      };
    }
    return built;
  } finally {
    fs.rmSync(outdir, { recursive: true, force: true });
  }
}

describe("image build contexts — the images with a directory of their own", () => {
  // No synthesis: the patterns themselves, as docker and CDK read them.
  const OWN = ["packages/vkg", "entry", "idp/keycloak", "idp/jwks-proxy"];
  /** What a person or a tool may put next to a Dockerfile without meaning to change the image. */
  const STRAY = [
    "README.md",
    "notes.txt",
    "import-steps.md",
    ".coverage",
    "tests/test_image.py",
    "realm-export.json",
    "Dockerfile.bak",
    "entrypoint.sh.orig",
    "default.conf.template~",
  ];

  it.each(OWN)("%s has a .dockerignore that admits by name", (directory) => {
    const lines = ignoreLines(path.join(ROOT, directory, ".dockerignore"));
    expect(lines[0]).toBe("*");
    expect(lines.filter((line) => line.startsWith("!")).length).toBeGreaterThan(
      0,
    );
  });

  it.each(OWN)(
    "%s: every path its Dockerfile copies is admitted, and a file put beside them is not",
    (directory) => {
      const context = path.join(ROOT, directory);
      const strategy = cdk.IgnoreStrategy.docker(
        context,
        ignoreLines(path.join(context, ".dockerignore")),
      );
      const copied = copySources(path.join(context, "Dockerfile")).map(
        (source) => source.replace(/\/$/, ""),
      );
      expect(copied.length).toBeGreaterThan(0);
      for (const source of copied) {
        expect({
          source,
          ignored: strategy.ignores(path.join(context, source)),
        }).toEqual({ source, ignored: false });
      }
      for (const stray of STRAY) {
        expect({
          stray,
          ignored: strategy.ignores(path.join(context, stray)),
        }).toEqual({ stray, ignored: true });
      }
    },
  );

  it.each(["idp/keycloak", "idp/jwks-proxy"])(
    "%s admits exactly what its Dockerfile copies",
    (directory) => {
      const admitted = ignoreLines(path.join(ROOT, directory, ".dockerignore"))
        .filter((line) => line.startsWith("!"))
        .map((line) => line.slice(1));
      expect(admitted.sort()).toEqual(
        copySources(path.join(ROOT, directory, "Dockerfile")).sort(),
      );
    },
  );
});

describe("image build contexts — one change, and which images it renames", () => {
  let tree: string;
  let before: Record<RootContextImage, Built>;

  beforeAll(() => {
    tree = fs.mkdtempSync(path.join(os.tmpdir(), "coa-contexts-tree-"));
    // Every file a case below changes, every declared file and every Dockerfile.
    const keep = new Set([
      ...EDITS.map(([file]) => file),
      ...IMAGES.flatMap((image) => [
        ...IMAGE_BUILD_CONTEXTS[image],
        STOCK_DOCKERFILES[image],
      ]),
    ]);
    for (const relative of [
      ".dockerignore",
      ".mise.toml",
      "uv.lock",
      "scripts/uv_lock_constraints.py",
      "scripts/image_import_check.py",
      "scripts/pip_sbom_check.py",
      "libs/common",
      "packages/context-manager",
      "packages/mcp-server",
      "packages/ontology-engine",
      "packages/sources",
      "smithy-generated/control-plane-python-server",
    ]) {
      copyIntoTree(relative, tree, keep);
    }
    before = buildAssets(tree);
  }, 300_000);

  afterAll(() => {
    fs.rmSync(tree, { recursive: true, force: true });
  });

  /** Images whose hash after `change` differs from before it; the change is undone. */
  function renamedBy(
    change: { edit?: string; add?: string },
    context: Record<string, string> = {},
    baseline: Record<RootContextImage, Built> = before,
  ): RootContextImage[] {
    const relative = (change.edit ?? change.add) as string;
    const file = path.join(tree, relative);
    const original = change.edit ? fs.readFileSync(file) : undefined;
    // For a new file: the topmost path that is not there yet, removed again.
    let created = file;
    if (change.add) {
      expect(fs.existsSync(file)).toBe(false);
      while (!fs.existsSync(path.dirname(created))) {
        created = path.dirname(created);
      }
    }
    try {
      fs.mkdirSync(path.dirname(file), { recursive: true });
      fs.appendFileSync(file, "\n# one changed line\n");
      const after = buildAssets(tree, context);
      return IMAGES.filter(
        (image) => after[image].hash !== baseline[image].hash,
      );
    } finally {
      if (original) fs.writeFileSync(file, original);
      else fs.rmSync(created, { recursive: true, force: true });
    }
  }

  it("the five contexts differ, and none holds a file only another image reads", () => {
    expect(new Set(IMAGES.map((image) => before[image].hash)).size).toBe(5);
    for (const image of IMAGES) {
      const allowed = [
        ...IMAGE_BUILD_CONTEXTS[image],
        STOCK_DOCKERFILES[image],
        ".dockerignore", // CDK stages it whatever is excluded
      ];
      const foreign = before[image].files.filter(
        (file) => !allowed.some((entry) => under(file, entry)),
      );
      expect({ image, foreign }).toEqual({ image, foreign: [] });
      for (const entry of allowed) {
        expect({
          image,
          entry,
          staged: before[image].files.some((file) => under(file, entry)),
        }).toEqual({ image, entry, staged: true });
      }
    }
  });

  it("two builds of an unchanged tree agree", () => {
    const again = buildAssets(tree);
    for (const image of IMAGES) {
      expect(again[image]).toEqual(before[image]);
    }
  });

  const ALL = IMAGES;
  const NONE: RootContextImage[] = [];
  // [what changes, the images that must get another hash]
  const EDITS: [string, RootContextImage[]][] = [
    // Read by every image.
    ["libs/common/src/coa_common/__init__.py", ALL],
    ["libs/common/pyproject.toml", ALL],
    ["scripts/image_import_check.py", ALL],
    ["scripts/pip_sbom_check.py", ALL],
    // The shared library's tests and project file: read by no image.
    ["libs/common/tests/__init__.py", NONE],
    ["libs/common/project.json", NONE],
    // The query service and the MCP server.
    ["uv.lock", ["context-manager"]],
    ["scripts/uv_lock_constraints.py", ["context-manager"]],
    ["packages/context-manager/Dockerfile", ["context-manager"]],
    ["packages/context-manager/pyproject.toml", ["context-manager"]],
    ["packages/context-manager/src/coa_serve/main.py", ["context-manager"]],
    ["packages/mcp-server/pyproject.toml", ["context-manager"]],
    ["packages/mcp-server/src/coa_mcp/server.py", ["context-manager"]],
    ["packages/context-manager/tests/conftest.py", NONE],
    ["packages/context-manager/README.md", NONE],
    ["packages/mcp-server/README.md", NONE],
    // The ontology engine.
    ["packages/ontology-engine/Dockerfile", ["ontology-engine"]],
    ["packages/ontology-engine/requirements.txt", ["ontology-engine"]],
    [
      "packages/ontology-engine/src/coa_ontology/__init__.py",
      ["ontology-engine"],
    ],
    [
      "packages/ontology-engine/tests/fixtures/data-catalog/sample_data/catalog1.json",
      ["ontology-engine"],
    ],
    ["packages/ontology-engine/tests/fixtures/data-catalog/README.md", NONE],
    ["packages/ontology-engine/pyproject.toml", NONE],
    // The sources package: its three images, and each one's own files.
    ["packages/sources/src/coa_sources/__init__.py", SOURCES_IMAGES],
    ["packages/sources/pyproject.toml", SOURCES_IMAGES],
    ["packages/sources/database/enrichment/Dockerfile", ["enrichment"]],
    ["packages/sources/documents/kg-build/Dockerfile", ["kg-build"]],
    ["packages/sources/documents/kg-build/requirements.txt", ["kg-build"]],
    ["packages/sources/documents/preprocessing/Dockerfile", ["preprocessing"]],
    [
      "packages/sources/documents/preprocessing/constraints.txt",
      ["preprocessing"],
    ],
    [
      "packages/sources/documents/preprocessing/requirements.txt",
      ["preprocessing"],
    ],
    ["packages/sources/tests/__init__.py", NONE],
    ["packages/sources/README.md", NONE],
    ["packages/sources/requirements.txt", NONE],
    // Lambda code under the sources package: no image reads it.
    ["packages/sources/database/trigger/index.py", NONE],
    // The generated control-plane models: every image but the query service's.
    [
      "smithy-generated/control-plane-python-server/pyproject.toml",
      ["ontology-engine", ...SOURCES_IMAGES],
    ],
    [".mise.toml", NONE],
  ];

  it.each(EDITS)(
    "a changed %s renames %j and nothing else",
    (file, expected) => {
      expect(renamedBy({ edit: file })).toEqual(
        IMAGES.filter((image) => expected.includes(image)),
      );
    },
    120_000,
  );

  it("covers every declared path with a change", () => {
    const edited = EDITS.map(([file]) => file);
    for (const image of IMAGES) {
      for (const entry of [
        ...IMAGE_BUILD_CONTEXTS[image],
        STOCK_DOCKERFILES[image],
      ]) {
        expect({
          entry,
          edited: edited.some((file) => under(file, entry)),
        }).toEqual({ entry, edited: true });
      }
    }
  });

  it.each([
    "libs/common/.coverage",
    "libs/common/.coverage.host.1234",
    "libs/common/coverage.xml",
    "libs/common/src/coa_common/__pycache__/settings.cpython-312.pyc",
    "libs/common/src/coa_common.egg-info/PKG-INFO",
    "libs/common/src/.mypy_cache/3.12/cache.json",
    "packages/sources/.coverage",
    "packages/sources/junit.xml",
    "packages/sources/src/coa_sources/__pycache__/x.cpython-312.pyc",
    "packages/sources/src/.ruff_cache/0.15.14/content",
    "packages/sources/src/coa_sources/.pytest_cache/v/cache/lastfailed",
    "packages/context-manager/src/coa_serve.egg-info/SOURCES.txt",
    "packages/context-manager/src/htmlcov/index.html",
    "packages/mcp-server/src/coa_mcp/__pycache__/server.cpython-312.pyc",
    "packages/ontology-engine/src/.venv/pyvenv.cfg",
    "packages/ontology-engine/tests/fixtures/data-catalog/sample_data/__pycache__/x.pyc",
    "smithy-generated/control-plane-python-server/coa_control_plane_server/__pycache__/m.cpython-312.pyc",
    // A new file where no image reads.
    "libs/common/tests/unit/test_new.py",
    "packages/sources/tests/unit/test_new.py",
    "packages/sources/documents/kg-build/notes.txt",
    "docs/new.md",
  ])(
    "a new %s renames no image",
    (file) => {
      expect(renamedBy({ add: file })).toEqual([]);
    },
    120_000,
  );

  it.each([
    ["libs/common/src/coa_common/new_module.py", ALL],
    ["packages/sources/src/coa_sources/new_module.py", SOURCES_IMAGES],
    [
      "packages/ontology-engine/src/coa_ontology/new_module.py",
      ["ontology-engine"] as RootContextImage[],
    ],
  ])(
    "a new %s renames %j and nothing else",
    (file, expected) => {
      expect(renamedBy({ add: file })).toEqual(
        IMAGES.filter((image) => expected.includes(image)),
      );
    },
    120_000,
  );

  it("the root .dockerignore is staged with every context: a change to it renames all five", () => {
    // CDK copies the file into each staged context whatever is excluded.
    expect(renamedBy({ edit: ".dockerignore" })).toEqual(ALL);
  }, 120_000);

  describe("with a package mirror set: the same context, the mirror as build arguments", () => {
    const MIRROR = { image_pip_index_url: "https://pypi.cn.example/simple" };
    let mirrored: Record<RootContextImage, Built>;

    beforeAll(() => {
      mirrored = buildAssets(tree, MIRROR);
    }, 300_000);

    it("the context holds the same paths, and the image has another hash", () => {
      for (const image of IMAGES) {
        expect(mirrored[image].hash).not.toBe(before[image].hash);
        expect(mirrored[image].files).toEqual(before[image].files);
      }
    });

    it.each([
      ["packages/sources/documents/kg-build/Dockerfile", ["kg-build"]],
      ["packages/context-manager/Dockerfile", ["context-manager"]],
      ["packages/sources/src/coa_sources/__init__.py", SOURCES_IMAGES],
    ] as [string, RootContextImage[]][])(
      "a changed %s renames %j and nothing else",
      (file, expected) => {
        expect(renamedBy({ edit: file }, MIRROR, mirrored)).toEqual(
          IMAGES.filter((image) => expected.includes(image)),
        );
      },
      120_000,
    );
  });
});

// ── 3. the whole app ───────────────────────────────────────────────────────

describe("image build contexts — the synthesized app", () => {
  let images: DockerImageAssetInfo[];
  const of = (dockerfile: string) =>
    images.filter((image) => image.dockerFile === dockerfile);
  const ownDirectory = (stack: string, marker: string) =>
    images.filter(
      (image) =>
        image.stack === stack &&
        image.dockerFile === undefined &&
        image.files.includes(marker),
    );

  beforeAll(() => {
    images = synthAppDockerImages(CHINA_REGION);
  }, 600_000);

  it("has the ten image assets this is about", () => {
    expect(
      images
        .map((image) => `${image.stack}:${image.dockerFile ?? "Dockerfile"}`)
        .sort(),
    ).toEqual([
      "coa-dev-identity:Dockerfile",
      "coa-dev-identity:Dockerfile",
      "coa-dev-identity:Dockerfile",
      "coa-dev-mcp:packages/context-manager/Dockerfile",
      "coa-dev-ontology:packages/ontology-engine/Dockerfile",
      "coa-dev-serve:packages/context-manager/Dockerfile",
      "coa-dev-sources:packages/sources/database/enrichment/Dockerfile",
      "coa-dev-sources:packages/sources/documents/kg-build/Dockerfile",
      "coa-dev-sources:packages/sources/documents/preprocessing/Dockerfile",
      "coa-dev-vkg:Dockerfile",
    ]);
  });

  it.each(IMAGES)(
    "%s: the stack's asset holds its declared context and nothing else",
    (image) => {
      const dockerfile = STOCK_DOCKERFILES[image];
      const assets = of(dockerfile);
      // The serve and MCP stacks build the one context-manager image.
      expect(assets).toHaveLength(image === "context-manager" ? 2 : 1);
      expect(new Set(assets.map((asset) => asset.hash)).size).toBe(1);
      const allowed = [
        ...IMAGE_BUILD_CONTEXTS[image],
        dockerfile,
        ".dockerignore",
      ];
      for (const asset of assets) {
        const foreign = asset.files.filter(
          (file) => !allowed.some((entry) => under(file, entry)),
        );
        expect({ image, foreign }).toEqual({ image, foreign: [] });
        for (const entry of allowed) {
          expect({
            image,
            entry,
            staged: asset.files.some((file) => under(file, entry)),
          }).toEqual({ image, entry, staged: true });
        }
        expect(asset.files.filter((file) => LEFTOVER.test(file))).toEqual([]);
      }
    },
  );

  it("the five images have five different contexts", () => {
    const hashes = IMAGES.map((image) => of(STOCK_DOCKERFILES[image])[0].hash);
    expect(new Set(hashes).size).toBe(5);
  });

  it("the root .dockerignore, applied again by docker in the staged context, drops nothing", () => {
    const strategy = cdk.IgnoreStrategy.docker(
      ROOT,
      ignoreLines(path.join(ROOT, ".dockerignore")),
    );
    for (const image of IMAGES) {
      const [asset] = of(STOCK_DOCKERFILES[image]);
      const dropped = asset.files.filter(
        (file) =>
          file !== ".dockerignore" && strategy.ignores(path.join(ROOT, file)),
      );
      expect({ image, dropped }).toEqual({ image, dropped: [] });
    }
  });

  it("the VKG image's context is what its Dockerfile copies: no test, no README", () => {
    const [vkg] = images.filter((image) => image.stack === "coa-dev-vkg");
    expect(vkg.files).toEqual(
      [
        ".dockerignore",
        "Dockerfile",
        ...copySources(path.join(ROOT, "packages/vkg/Dockerfile")),
      ].sort(),
    );
  });

  it.each([
    ["the identity provider's", "idp/keycloak", "entrypoint.sh"],
    ["the JWKS listener's", "idp/jwks-proxy", "default.conf.template"],
  ])(
    "%s image's context is what its Dockerfile copies",
    (_what, directory, marker) => {
      const [image] = ownDirectory("coa-dev-identity", marker);
      // A copied directory (the identity provider's login theme) is its files.
      const copied = copySources(
        path.join(ROOT, directory, "Dockerfile"),
      ).flatMap((source) => {
        const absolute = path.join(ROOT, directory, source);
        if (!fs.statSync(absolute).isDirectory()) return [source];
        const below = fs.readdirSync(absolute, {
          recursive: true,
          withFileTypes: true,
        });
        return below
          .filter((entry) => entry.isFile())
          .map((entry) =>
            path.relative(
              path.join(ROOT, directory),
              path.join(entry.parentPath, entry.name),
            ),
          );
      });
      expect(copied.length).toBeGreaterThan(0);
      expect(image.files).toEqual(
        [".dockerignore", "Dockerfile", ...copied].sort(),
      );
    },
  );

  it("the entry image's context is its requirements and its package", () => {
    const [entry] = ownDirectory("coa-dev-identity", "requirements.txt");
    const other = entry.files.filter(
      (file) =>
        ![".dockerignore", "Dockerfile", "requirements.txt"].includes(file) &&
        !file.startsWith("src/coa_entry/"),
    );
    expect(other).toEqual([]);
    expect(entry.files.some((file) => file.startsWith("src/coa_entry/"))).toBe(
      true,
    );
    expect(entry.files.filter((file) => LEFTOVER.test(file))).toEqual([]);
  });

  it("every staged context holds every path its Dockerfile copies", () => {
    const directories: Record<string, string> = {
      "coa-dev-vkg": "packages/vkg",
    };
    for (const image of images) {
      const directory =
        image.dockerFile !== undefined
          ? ""
          : (directories[image.stack] ??
            (image.files.includes("requirements.txt")
              ? "entry"
              : image.files.includes("default.conf.template")
                ? "idp/jwks-proxy"
                : "idp/keycloak"));
      const dockerfile = path.join(
        ROOT,
        directory,
        image.dockerFile ?? "Dockerfile",
      );
      const missing = copySources(dockerfile).filter((source) => {
        const bare = source.replace(/\/$/, "");
        return !image.files.some(
          (file) => file === bare || file.startsWith(`${bare}/`),
        );
      });
      expect({ dockerfile, missing }).toEqual({ dockerfile, missing: [] });
    }
  });
});
