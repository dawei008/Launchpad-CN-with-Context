// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Image build sources: optional mirrors for a build host that cannot
 * reach the default package sources. Off by default, and then an image asset
 * has its own props only.
 */

import { execFileSync } from "child_process";
import * as fs from "fs";
import * as path from "path";
import * as cdk from "aws-cdk-lib";
import {
  IMAGE_BUILD_SOURCES,
  ImageName,
  anyImageBuildSourceSet,
  imageAssetSource,
  imageBuildSource,
  isPrivateHttpUrl,
} from "../../lib/utils/image-build-sources";
import { imageContextExclude } from "../../lib/utils/image-build-contexts";
import {
  CHINA_REGION,
  DockerImageAssetInfo,
  synthAppDockerImages,
} from "./synth-app";

const REPO_ROOT = path.resolve(__dirname, "../../..");
const MIRROR = "https://pypi.cn.example/simple";
const IMAGE_DIGEST =
  "7377697a821c131a924a7105fafbe7414db4e9fcc77a6f08f776f33f141ec3f8";
const scope = (context: Record<string, unknown> = {}) =>
  new cdk.App({ context });

const ALL_IMAGES: ImageName[] = [
  "context-manager",
  "ontology-engine",
  "enrichment",
  "kg-build",
  "preprocessing",
  "vkg",
  "entry",
  "keycloak",
  "jwks-proxy",
];
const PYTHON_IMAGES: ImageName[] = [
  "context-manager",
  "ontology-engine",
  "enrichment",
  "kg-build",
  "preprocessing",
  "vkg",
];

describe("image build sources — nothing set", () => {
  it.each(ALL_IMAGES)("%s: no extra build argument", (image) => {
    expect(imageBuildSource(scope(), image)).toEqual({ buildArgs: {} });
  });

  it("an asset's props are exactly the image's own file and arguments", () => {
    const own = { PREFER_IPV4: "true" };
    const props = imageAssetSource(
      scope(),
      "enrichment",
      "own/Dockerfile",
      own,
    );
    // An image built from the repository root also gets its own build
    // context (image-build-contexts.test.ts), whatever is set.
    expect(props).toEqual({
      file: "own/Dockerfile",
      buildArgs: own,
      exclude: imageContextExclude("enrichment", "own/Dockerfile"),
    });
    // The very object: nothing was merged into it.
    expect(props.buildArgs).toBe(own);
    // No buildArgs key where the asset has none.
    expect(
      imageAssetSource(scope(), "preprocessing", "own/Dockerfile"),
    ).toEqual({
      file: "own/Dockerfile",
      exclude: imageContextExclude("preprocessing", "own/Dockerfile"),
    });
    // No key at all for an image with a directory of its own as context.
    expect(imageAssetSource(scope(), "vkg")).toEqual({});
    expect(anyImageBuildSourceSet(scope())).toBe(false);
    // A blank value is nothing set.
    expect(
      imageAssetSource(scope({ image_pip_index_url: "  " }), "vkg"),
    ).toEqual({});
  });
});

describe("image build sources — which image takes which source, and how", () => {
  // [context key, value, image, expected build arguments]
  type Case = [string, string, ImageName, Record<string, string>];
  const TORCH = "https://torch.cn.example/whl/cpu";
  const WHEELS = "https://torch.cn.example/wheels/cpu/";
  const SPACY =
    "https://files.cn.example/en_core_web_sm-3.8.0-py3-none-any.whl" +
    "#sha256=1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85";
  const ONTOP = "https://files.cn.example/ontop";
  const MAVEN = "https://maven.cn.example/repository/public";
  const NGINX = `public.ecr.aws/nginx/nginx-unprivileged:1.28-alpine@sha256:${IMAGE_DIGEST}`;
  const KEYCLOAK = `registry.cn.example/keycloak/keycloak:26.8.2@sha256:${IMAGE_DIGEST}`;
  const CASES: Case[] = [
    ...PYTHON_IMAGES.map(
      (image): Case => [
        "image_pip_index_url",
        MIRROR,
        image,
        { PIP_INDEX_URL: MIRROR, UV_DEFAULT_INDEX: MIRROR },
      ],
    ),
    // The entry's Dockerfile declares PIP_INDEX_URL (and has no uv step).
    ["image_pip_index_url", MIRROR, "entry", { PIP_INDEX_URL: MIRROR }],
    ["image_pip_index_url", MIRROR, "keycloak", {}],
    ["image_pip_index_url", MIRROR, "jwks-proxy", {}],
    [
      "image_torch_index_url",
      TORCH,
      "preprocessing",
      { TORCH_INDEX_URL: TORCH },
    ],
    [
      "image_torch_find_links",
      WHEELS,
      "preprocessing",
      { TORCH_FIND_LINKS: WHEELS },
    ],
    [
      "image_spacy_model_url",
      SPACY,
      "preprocessing",
      { SPACY_MODEL_URL: SPACY },
    ],
    ["image_torch_index_url", TORCH, "kg-build", {}],
    ["image_ontop_base", ONTOP, "vkg", { ONTOP_BASE: ONTOP }],
    ["image_maven_base", MAVEN, "vkg", { MAVEN_BASE: MAVEN }],
    ["image_ontop_base", ONTOP, "context-manager", {}],
    ["image_nginx_image", NGINX, "jwks-proxy", { NGINX_IMAGE: NGINX }],
    [
      "image_keycloak_image",
      KEYCLOAK,
      "keycloak",
      { KEYCLOAK_IMAGE: KEYCLOAK },
    ],
    ["image_nginx_image", NGINX, "entry", {}],
  ];

  it.each(CASES)("%s=%s → %s", (key, value, image, buildArgs) => {
    // The build arguments and nothing else: the Dockerfile stays the image's own.
    expect(imageBuildSource(scope({ [key]: value }), image)).toEqual({
      buildArgs,
    });
  });

  it("covers every source key", () => {
    expect(
      Object.values(IMAGE_BUILD_SOURCES)
        .map((s) => s.contextKey)
        .sort(),
    ).toEqual([...new Set(CASES.map(([key]) => key))].sort());
  });

  it("every key has its SCL_IMAGE_ variable, and scripts/lib/cdk-context.sh forwards each", () => {
    const env = Object.fromEntries(
      Object.values(IMAGE_BUILD_SOURCES).map((s, i) => [
        s.envVar,
        s.kind === "url"
          ? `https://m${i}.example.cn/x`
          : `registry.cn.example/img${i}:1@sha256:${IMAGE_DIGEST}`,
      ]),
    );
    const clean: Record<string, string> = {};
    for (const [k, v] of Object.entries(process.env)) {
      if (v !== undefined && !k.startsWith("SCL_")) clean[k] = v;
    }
    const forwarded = execFileSync(
      "bash",
      [
        "-c",
        `set -euo pipefail; CONTEXT=(); source "${REPO_ROOT}/scripts/lib/cdk-context.sh"; printf '%s\\n' "\${CONTEXT[@]}"`,
      ],
      // The script has no default prefix: it stops unless SCL_PREFIX names
      // the deployment, and always forwards it.
      { encoding: "utf8", env: { ...clean, ...env, SCL_PREFIX: "probe" } },
    )
      .trim()
      .split("\n")
      .filter((line) => line !== "--context")
      .sort();
    expect(forwarded).toEqual(
      [
        "resource_prefix=probe",
        ...Object.values(IMAGE_BUILD_SOURCES).map(
          (s) => `${s.contextKey}=${env[s.envVar]}`,
        ),
      ].sort(),
    );
    for (const s of Object.values(IMAGE_BUILD_SOURCES)) {
      expect(s.envVar).toBe(`SCL_${s.contextKey.toUpperCase()}`);
    }
  });

  it("merges into the image's own arguments and keeps the image's own Dockerfile", () => {
    const own = { PREFER_IPV4: "true" };
    const props = imageAssetSource(
      scope({ image_pip_index_url: MIRROR }),
      "enrichment",
      "packages/sources/database/enrichment/Dockerfile",
      own,
    );
    expect(props).toEqual({
      file: "packages/sources/database/enrichment/Dockerfile",
      buildArgs: {
        PREFER_IPV4: "true",
        PIP_INDEX_URL: MIRROR,
        UV_DEFAULT_INDEX: MIRROR,
      },
      exclude: imageContextExclude(
        "enrichment",
        "packages/sources/database/enrichment/Dockerfile",
      ),
    });
    expect(props.exclude).toContain(
      "!packages/sources/database/enrichment/Dockerfile",
    );
    // The caller's object is not written to.
    expect(own).toEqual({ PREFER_IPV4: "true" });
    // An asset without a `file` (the Dockerfile of its directory) gets none.
    expect(
      imageAssetSource(scope({ image_pip_index_url: MIRROR }), "vkg"),
    ).toEqual({
      buildArgs: { PIP_INDEX_URL: MIRROR, UV_DEFAULT_INDEX: MIRROR },
    });
  });
});

describe("image build sources — values that are refused at synth", () => {
  it.each([
    ["image_pip_index_url", "http://pypi.cn.example/simple"],
    ["image_pip_index_url", "pypi.cn.example/simple"],
    [
      "image_pip_index_url",
      "https://pypi.cn.example/simple --extra-index-url https://x",
    ],
    ["image_pip_index_url", 'https://pypi.cn.example/simple"; touch /tmp/x'],
    ["image_torch_find_links", "https://torch.cn.example/$(id)"],
    ["image_ontop_base", "https://files.cn.example/`id`"],
    // The model wheel from a copy must be pinned to its content.
    [
      "image_spacy_model_url",
      "https://files.cn.example/en_core_web_sm-3.8.0-py3-none-any.whl",
    ],
    [
      "image_spacy_model_url",
      "https://files.cn.example/en_core_web_sm-3.8.0-py3-none-any.whl#sha256=abc",
    ],
    ["image_nginx_image", "nginx"],
    ["image_nginx_image", "nginxinc/nginx-unprivileged:1.28 --privileged"],
    ["image_keycloak_image", "https://quay.io/keycloak/keycloak:26"],
    // A tag alone floats, and a first component that is not a
    // registry host is a docker.io namespace.
    [
      "image_nginx_image",
      "public.ecr.aws/nginx/nginx-unprivileged:1.28-alpine",
    ],
    ["image_nginx_image", "public.ecr.aws/nginx/nginx"],
    ["image_nginx_image", `evil/nginx:1@sha256:${IMAGE_DIGEST}`],
    ["image_nginx_image", `nginx@sha256:${IMAGE_DIGEST}`],
    [
      "image_keycloak_image",
      "quay.io/keycloak/keycloak:26.8.2@sha256:7e66a96e",
    ],
    // pip checks the first hash of a fragment.
    [
      "image_spacy_model_url",
      "https://files.cn.example/en_core_web_sm-3.8.0-py3-none-any.whl" +
        "#md5=0123456789abcdef0123456789abcdef&x#sha256=1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85",
    ],
    [
      "image_spacy_model_url",
      "https://files.cn.example/a#b/en_core_web_sm-3.8.0-py3-none-any.whl" +
        "#sha256=1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85",
    ],
  ])("%s=%p", (key, value) => {
    // Whichever image is asked about: a bad value never passes unnoticed.
    for (const image of ["context-manager", "keycloak"] as ImageName[]) {
      expect(() => imageBuildSource(scope({ [key]: value }), image)).toThrow(
        new RegExp(key),
      );
    }
  });

  it("accepts a presigned URL of the model wheel with its checksum fragment", () => {
    const url =
      "https://bucket.s3.cn-northwest-1.amazonaws.com.cn/wheels/en_core_web_sm-3.8.0-py3-none-any.whl" +
      "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Expires=604800&X-Amz-Signature=0123abcd" +
      "#sha256=1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85";
    expect(
      imageBuildSource(scope({ image_spacy_model_url: url }), "preprocessing")
        .buildArgs,
    ).toEqual({ SPACY_MODEL_URL: url });
  });

  // A file server on the build host. In the China partition an account
  // without an ICP filing cannot serve an S3 object over HTTPS (anonymous or
  // presigned GET: 401), so the two artifacts that have no public mirror are
  // served from the host itself. Plain http is admitted for that, and only
  // where the build checks every download against a pinned SHA-256.
  describe("http:// on the build host or a private address", () => {
    const WHEEL =
      "/spacy/en_core_web_sm-3.8.0-py3-none-any.whl" +
      "#sha256=1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85";
    const PRIVATE = [
      "http://172.17.0.1:8765",
      "http://127.0.0.1:8765",
      "http://localhost:8765",
      "http://10.0.12.34",
      "http://172.16.0.1:80",
      "http://172.31.255.254:8080",
      "http://192.168.1.10:8000",
    ];
    const NOT_PRIVATE = [
      "http://169.254.169.254", // link-local: instance metadata
      "http://169.254.170.2:80",
      "http://172.15.0.1:8765", // just outside 172.16/12
      "http://172.32.0.1:8765",
      "http://192.169.1.1",
      "http://11.0.0.1",
      "http://8.8.8.8:8765",
      "http://203.0.113.10:8765",
      "http://0.0.0.0:8765",
      "http://256.1.1.1",
      "http://10.0.0.256",
      "http://10.256.0.1",
      "http://192.168.1.999",
      // A leading zero is octal to the resolver: 010.0.0.1 is 8.0.0.1.
      "http://010.0.0.1",
      "http://172.016.0.1",
      "http://192.168.01.1",
      "http://127.0.0.01:8765",
      "http://files.internal:8765", // a name can resolve to anywhere
      "http://localhost.cn.example",
      "http://[::1]:8765",
      "http://10.0.0.1@evil.example.com/x",
    ];

    it.each(PRIVATE)(
      "%s: accepted for the three checksum-verified sources",
      (base) => {
        expect(
          imageBuildSource(
            scope({ image_spacy_model_url: `${base}${WHEEL}` }),
            "preprocessing",
          ).buildArgs,
        ).toEqual({ SPACY_MODEL_URL: `${base}${WHEEL}` });
        expect(
          imageBuildSource(scope({ image_ontop_base: base }), "vkg").buildArgs,
        ).toEqual({ ONTOP_BASE: base });
        expect(
          imageBuildSource(scope({ image_maven_base: `${base}/maven2` }), "vkg")
            .buildArgs,
        ).toEqual({ MAVEN_BASE: `${base}/maven2` });
        expect(isPrivateHttpUrl(base)).toBe(true);
      },
    );

    it.each(NOT_PRIVATE)("%s: refused", (base) => {
      expect(isPrivateHttpUrl(base)).toBe(false);
      expect(() =>
        imageBuildSource(scope({ image_ontop_base: base }), "vkg"),
      ).toThrow(/image_ontop_base .* must be an https:\/\/ URL/);
      expect(() =>
        imageBuildSource(
          scope({ image_spacy_model_url: `${base}${WHEEL}` }),
          "preprocessing",
        ),
      ).toThrow(/image_spacy_model_url/);
    });

    it.each(["image_pip_index_url", "image_torch_index_url"])(
      "%s stays https only: pip does not check what it installs from an index against a pin",
      (key) => {
        for (const base of PRIVATE) {
          expect(() =>
            imageBuildSource(
              scope({ [key]: `${base}/simple` }),
              "preprocessing",
            ),
          ).toThrow(new RegExp(`${key} .* must be an https://`));
        }
      },
    );

    // The PyTorch wheel from the build host's file server (pip from the Aliyun
    // mirror got about 180 KiB/s): one file, pinned to its content.
    const TORCH_WHEEL =
      "torch-2.13.0%2Bcpu-cp312-cp312-manylinux_2_28_x86_64.whl";
    const TORCH_SHA =
      "4ca4a9394b0c771238a4f73590fdbbc4debad85ed0fa63d026ae1b085da7d6e2";

    it("image_torch_find_links may be one wheel on the build host, pinned by its SHA-256", () => {
      for (const base of PRIVATE) {
        const url = `${base}/torch/${TORCH_WHEEL}#sha256=${TORCH_SHA}`;
        expect(
          imageBuildSource(
            scope({ image_torch_find_links: url }),
            "preprocessing",
          ).buildArgs,
        ).toEqual({ TORCH_FIND_LINKS: url });
        // ... and no other image takes it.
        expect(
          imageBuildSource(scope({ image_torch_find_links: url }), "vkg")
            .buildArgs,
        ).toEqual({});
      }
    });

    it.each([
      // a page of links: pip ignores it over plain http, and nothing pins what it lists
      ["a directory page", `/torch/`],
      ["the wheel without a checksum", `/torch/${TORCH_WHEEL}`],
      ["a checksum that is not a SHA-256", `/torch/${TORCH_WHEEL}#sha256=abc`],
      [
        "a second fragment before the SHA-256",
        `/torch/${TORCH_WHEEL}#md5=0123456789abcdef0123456789abcdef&x#sha256=${TORCH_SHA}`,
      ],
      [
        "another hash",
        `/torch/${TORCH_WHEEL}#md5=0123456789abcdef0123456789abcdef`,
      ],
      // 64 digits and then more: pip would compare against the longer text, which no file matches
      ["text after the SHA-256", `/torch/${TORCH_WHEEL}#sha256=${TORCH_SHA}0`],
      [
        "a second parameter after the SHA-256",
        `/torch/${TORCH_WHEEL}#sha256=${TORCH_SHA}&egg=torch`,
      ],
    ])(
      "image_torch_find_links over http:// is refused for %s",
      (_what, pathAndFragment) => {
        for (const base of PRIVATE) {
          expect(() =>
            imageBuildSource(
              scope({ image_torch_find_links: `${base}${pathAndFragment}` }),
              "preprocessing",
            ),
          ).toThrow(
            /image_torch_find_links .* over http:\/\/ must be one file's URL/,
          );
        }
      },
    );

    it("image_torch_find_links over http:// is refused on a host that is not private, pinned or not", () => {
      for (const host of ["torch.cn.example", "8.8.8.8", "169.254.169.254"]) {
        expect(() =>
          imageBuildSource(
            scope({
              image_torch_find_links: `http://${host}/torch/${TORCH_WHEEL}#sha256=${TORCH_SHA}`,
            }),
            "preprocessing",
          ),
        ).toThrow(/image_torch_find_links .* must be an https:\/\/ URL/);
      }
    });

    it("image_torch_find_links over https:// is still free to be a page", () => {
      expect(
        imageBuildSource(
          scope({
            image_torch_find_links: "https://torch.cn.example/wheels/cpu/",
          }),
          "preprocessing",
        ).buildArgs,
      ).toEqual({ TORCH_FIND_LINKS: "https://torch.cn.example/wheels/cpu/" });
    });

    it("the wheel still needs its checksum on a private address, and shell characters are still refused", () => {
      expect(() =>
        imageBuildSource(
          scope({
            image_spacy_model_url:
              "http://172.17.0.1:8765/en_core_web_sm-3.8.0-py3-none-any.whl",
          }),
          "preprocessing",
        ),
      ).toThrow(/must have exactly one fragment, #sha256=/);
      expect(() =>
        imageBuildSource(
          scope({ image_ontop_base: "http://172.17.0.1:8765/$(id)" }),
          "vkg",
        ),
      ).toThrow(/image_ontop_base/);
    });

    it("says in the refusal that a private http address is possible, only where it is", () => {
      expect(() =>
        imageBuildSource(scope({ image_ontop_base: "ftp://x" }), "vkg"),
      ).toThrow(/or http:\/\/ on localhost, a loopback or a private address/);
      expect(() =>
        imageBuildSource(scope({ image_pip_index_url: "ftp://x" }), "vkg"),
      ).not.toThrow(/private address/);
    });
  });

  it.each([
    `public.ecr.aws/nginx/nginx-unprivileged:1.28-alpine@sha256:${IMAGE_DIGEST}`,
    `public.ecr.aws/nginx/nginx-unprivileged@sha256:${IMAGE_DIGEST}`,
    `registry.cn.example:5000/library/nginx@sha256:${IMAGE_DIGEST}`,
    `localhost:5000/nginx/nginx:1@sha256:${IMAGE_DIGEST}`,
    `registry:5000/nginx/nginx:1@sha256:${IMAGE_DIGEST}`,
  ])("accepts the image reference %s", (value) => {
    expect(
      imageBuildSource(scope({ image_nginx_image: value }), "jwks-proxy")
        .buildArgs,
    ).toEqual({ NGINX_IMAGE: value });
  });
});

describe("the Dockerfiles take the sources as build arguments", () => {
  const DOCKERFILES: Record<ImageName, string> = {
    "context-manager": "packages/context-manager/Dockerfile",
    "ontology-engine": "packages/ontology-engine/Dockerfile",
    enrichment: "packages/sources/database/enrichment/Dockerfile",
    "kg-build": "packages/sources/documents/kg-build/Dockerfile",
    preprocessing: "packages/sources/documents/preprocessing/Dockerfile",
    vkg: "packages/vkg/Dockerfile",
    entry: "entry/Dockerfile",
    keycloak: "idp/keycloak/Dockerfile",
    "jwks-proxy": "idp/jwks-proxy/Dockerfile",
  };
  const dockerfile = (image: ImageName) =>
    fs.readFileSync(path.join(REPO_ROOT, DOCKERFILES[image]), "utf8");
  const count = (text: string, part: string) => text.split(part).length - 1;
  const PYPI = "https://pypi.org/simple";
  // Every source set at once, each to a value its key accepts.
  const EVERYTHING = Object.fromEntries(
    Object.values(IMAGE_BUILD_SOURCES).map((s) => [
      s.contextKey,
      s.kind === "image"
        ? `registry.cn.example/library/image:1@sha256:${IMAGE_DIGEST}`
        : s === IMAGE_BUILD_SOURCES.spacyModelUrl
          ? `https://files.cn.example/model.whl#sha256=${IMAGE_DIGEST}`
          : "https://files.cn.example/x",
    ]),
  );
  const SOURCE_ARGUMENTS = new Set(
    Object.values(IMAGE_BUILD_SOURCES).flatMap((s) => s.buildArgs),
  );

  it.each(ALL_IMAGES)(
    "%s is passed exactly the source arguments its Dockerfile declares",
    (image) => {
      const declared = [
        ...new Set(
          [...dockerfile(image).matchAll(/^ARG ([A-Z0-9_]+)/gm)].map(
            (match) => match[1],
          ),
        ),
      ].filter((name) => SOURCE_ARGUMENTS.has(name));
      const passed = Object.keys(
        imageBuildSource(scope(EVERYTHING), image).buildArgs,
      );
      expect(passed.length).toBeGreaterThan(0);
      expect(passed.sort()).toEqual(declared.sort());
    },
  );

  it.each(PYTHON_IMAGES)(
    "%s: every stage declares the index arguments with pypi.org as default, and none as ENV",
    (image) => {
      const lines = dockerfile(image).split("\n");
      const stages = lines.flatMap((line, i) =>
        line.startsWith("FROM ") ? [i] : [],
      );
      expect(stages.length).toBeGreaterThan(0);
      for (const start of stages) {
        const block = lines.slice(start + 1, start + 9);
        expect(block).toContain(`ARG PIP_INDEX_URL=${PYPI}`);
        expect(block).toContain(`ARG UV_DEFAULT_INDEX=${PYPI}`);
      }
      // An ARG is in the environment of the stage's RUN steps only; as ENV the
      // index would be part of the image's own environment.
      expect(
        lines.filter(
          (line) => line.startsWith("ENV ") && line.includes("INDEX"),
        ),
      ).toEqual([]);
    },
  );

  it("every other argument defaults to the public source, and both vkg downloads keep their checksum", () => {
    const preprocessing = dockerfile("preprocessing");
    expect(preprocessing).toContain(
      "ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu\n",
    );
    expect(preprocessing).toContain("ARG TORCH_FIND_LINKS=\n");
    expect(preprocessing).toContain("ARG SPACY_MODEL_URL=\n");
    // No PyTorch index is named outside the argument's default.
    expect(count(preprocessing, "download.pytorch.org")).toBe(1);
    // Unset, the spaCy model comes from its own release page.
    expect(preprocessing).toContain(
      "else python -m spacy download en_core_web_sm; fi",
    );

    const vkg = dockerfile("vkg");
    expect(vkg).toContain(
      "ARG ONTOP_BASE=https://github.com/ontop/ontop/releases/download\n",
    );
    expect(vkg).toContain("ARG MAVEN_BASE=https://repo1.maven.org/maven2\n");
    expect(count(vkg, "github.com")).toBe(1);
    expect(count(vkg, "repo1.maven.org")).toBe(1);
    expect(count(vkg, "sha256sum -c -")).toBe(2);
  });
});

// ── the whole app ──────────────────────────────────────────────────────────

const DOCKERFILES_OF_THE_APP = [
  undefined, // `Dockerfile` of the asset's own directory (vkg, entry, keycloak, jwks-proxy)
  "packages/context-manager/Dockerfile",
  "packages/ontology-engine/Dockerfile",
  "packages/sources/database/enrichment/Dockerfile",
  "packages/sources/documents/kg-build/Dockerfile",
  "packages/sources/documents/preprocessing/Dockerfile",
];

describe("China app, nothing set: every image is built with its own arguments only", () => {
  let images: DockerImageAssetInfo[];
  beforeAll(() => {
    images = synthAppDockerImages(CHINA_REGION);
  }, 300_000);

  it("builds from each image's own Dockerfile with its own arguments only", () => {
    expect(images).toHaveLength(10);
    for (const image of images) {
      expect(DOCKERFILES_OF_THE_APP).toContain(image.dockerFile);
      expect(
        Object.keys(image.buildArgs).filter((name) => name !== "PREFER_IPV4"),
      ).toEqual([]);
    }
  });
});

describe("China app with mirrors set", () => {
  const CONTEXT = {
    image_pip_index_url: MIRROR,
    image_torch_find_links: "https://torch.cn.example/wheels/cpu/",
    image_spacy_model_url:
      "https://files.cn.example/en_core_web_sm-3.8.0-py3-none-any.whl" +
      "#sha256=1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85",
    image_ontop_base: "https://files.cn.example/ontop",
    image_maven_base: "https://maven.cn.example/repository/public",
    image_nginx_image: `public.ecr.aws/nginx/nginx-unprivileged:1.28-alpine@sha256:${IMAGE_DIGEST}`,
  };
  let plain: DockerImageAssetInfo[];
  let mirrored: DockerImageAssetInfo[];
  beforeAll(() => {
    plain = synthAppDockerImages(CHINA_REGION);
    mirrored = synthAppDockerImages(CHINA_REGION, CONTEXT);
  }, 600_000);

  const byFile = (images: DockerImageAssetInfo[], file: string) =>
    images.filter((image) => image.dockerFile === file);
  // The vkg asset names no Dockerfile: it is `Dockerfile` of packages/vkg.
  const vkgOf = (images: DockerImageAssetInfo[]) =>
    images.filter((image) => image.stack === "coa-dev-vkg");

  it("each of the six Python images builds from its own Dockerfile, which is in its staged context, with the sources as arguments", () => {
    const rootFiles = DOCKERFILES_OF_THE_APP.filter(
      (file): file is string => file !== undefined,
    );
    expect(rootFiles).toHaveLength(5);
    for (const file of rootFiles) {
      const found = byFile(mirrored, file);
      // The serve and MCP stacks share the context-manager image.
      expect(found.length).toBe(file.includes("context-manager") ? 2 : 1);
      for (const image of found) {
        expect(image.files).toContain(file);
        expect(image.buildArgs.PIP_INDEX_URL).toBe(MIRROR);
        expect(image.buildArgs.UV_DEFAULT_INDEX).toBe(MIRROR);
      }
    }
    const [preprocessing] = byFile(
      mirrored,
      "packages/sources/documents/preprocessing/Dockerfile",
    );
    expect(preprocessing.buildArgs).toMatchObject({
      TORCH_FIND_LINKS: CONTEXT.image_torch_find_links,
      SPACY_MODEL_URL: CONTEXT.image_spacy_model_url,
    });
    const vkg = vkgOf(mirrored);
    expect(vkg).toHaveLength(1);
    expect(vkg[0].dockerFile).toBeUndefined();
    expect(vkg[0].files).toContain("Dockerfile");
    expect(vkg[0].buildArgs).toEqual({
      PIP_INDEX_URL: MIRROR,
      UV_DEFAULT_INDEX: MIRROR,
      ONTOP_BASE: CONTEXT.image_ontop_base,
      MAVEN_BASE: CONTEXT.image_maven_base,
    });
    // A mirror changes build arguments only: the same Dockerfiles as without.
    const dockerfiles = (images: DockerImageAssetInfo[]) =>
      images.map((image) => `${image.stack}:${image.dockerFile}`).sort();
    expect(dockerfiles(mirrored)).toEqual(dockerfiles(plain));
    // A staged root context holds the Dockerfile it is built from and no other.
    for (const image of mirrored) {
      if (image.dockerFile?.includes("/")) {
        expect(image.files.filter((f) => /(^|\/)Dockerfile$/.test(f))).toEqual([
          image.dockerFile,
        ]);
      }
    }
  });

  it("the serve and MCP stacks still share one context-manager image", () => {
    const hashes = byFile(mirrored, "packages/context-manager/Dockerfile").map(
      (image) => image.hash,
    );
    expect(hashes).toHaveLength(2);
    expect(new Set(hashes).size).toBe(1);
  });

  it("the entry and the JWKS proxy take their argument; the identity provider's image is untouched", () => {
    const identity = (images: DockerImageAssetInfo[]) =>
      images.filter((image) => image.stack === "coa-dev-identity");
    const args = identity(mirrored).map((image) => image.buildArgs);
    expect(args).toContainEqual({
      PREFER_IPV4: "true",
      PIP_INDEX_URL: MIRROR,
    });
    expect(args).toContainEqual({ NGINX_IMAGE: CONTEXT.image_nginx_image });
    // Keycloak: no source set that it takes, so the very same asset.
    const plainHashes = identity(plain).map((image) => image.hash);
    const kept = identity(mirrored).filter((image) =>
      plainHashes.includes(image.hash),
    );
    expect(kept).toHaveLength(1);
    expect(kept[0].buildArgs).toEqual({});
  });

  it("every image that takes a source gets a new asset hash: the first deploy with mirrors rolls it once", () => {
    const plainHashes = new Set(plain.map((image) => image.hash));
    const changed = mirrored.filter((image) => !plainHashes.has(image.hash));
    // All but Keycloak.
    expect(changed).toHaveLength(mirrored.length - 1);
  });
});
