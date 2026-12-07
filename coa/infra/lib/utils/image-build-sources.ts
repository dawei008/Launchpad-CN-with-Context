// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Where the container images fetch their packages from when they are built:
 * optional mirrors, for a build host that cannot reach the default sources at
 * a usable speed (inside China: pypi.org, download.pytorch.org, github.com and
 * docker.io; docs/cn/interfaces/dev-setup.md §6).
 *
 * ONE place: every value is a CDK context key (an `SCL_IMAGE_*` variable of
 * the deploy scripts), and every image asset of the app asks this module for
 * its build arguments.
 *
 * Each Dockerfile declares its sources as build arguments that default to the
 * public sources. Nothing is set by default, and then this module adds
 * nothing: each image is built with its own build arguments only.
 *
 * The images built from the repository root also get their build context
 * here (`imageAssetSource()`): each one only the paths its own build reads,
 * with the one Dockerfile it is built from (image-build-contexts.ts).
 *
 * Setting a value changes the asset hash of every image that uses it (the
 * build arguments are part of the hash): the next deploy builds those images
 * again and rolls the services that run them, once.
 *
 * This is not a deployment switch and does not look at the region: it is about
 * the host that builds, not about where the deployment runs.
 */

import { Platform } from "aws-cdk-lib/aws-ecr-assets";
import * as ecs from "aws-cdk-lib/aws-ecs";
import { Construct } from "constructs";
import { fromRoot } from "../paths";
import {
  imageContextExclude,
  isRootContextImage,
} from "./image-build-contexts";

/** The images of the app that are built from a Dockerfile. */
export type ImageName =
  | "context-manager"
  | "ontology-engine"
  | "enrichment"
  | "kg-build"
  | "preprocessing"
  | "vkg"
  | "entry"
  | "keycloak"
  | "jwks-proxy";

interface SourceSpec {
  /** CDK context key. */
  readonly contextKey: string;
  /** Variable of the deploy scripts that sets it. */
  readonly envVar: string;
  /** What the value must be. */
  readonly kind: "url" | "image";
  /**
   * Whether the value may also be a plain `http://` URL on the build host
   * itself or on a private address (loopback, 10/8, 172.16/12, 192.168/16).
   * Only for sources whose every download the build checks against a pinned
   * SHA-256, so that a file changed on the way is refused whatever the
   * transport. It exists for a file server on the build host: in the China
   * partition an account without an ICP filing cannot serve an object from
   * S3 over HTTPS at all, anonymously or presigned.
   *
   * `"pinned"` is for a source that is checked that way only when the value
   * itself says so: over plain `http://` it must be one file's URL ending in
   * `#sha256=<digest>`, which pip checks the download against. Over `https://`
   * such a source is free to be a page.
   */
  readonly httpOnPrivateHost?: boolean | "pinned";
  /** Build arguments that carry the value. */
  readonly buildArgs: readonly string[];
  /** Images whose Dockerfile declares those arguments. */
  readonly images: readonly ImageName[];
}

const PYTHON_IMAGES: readonly ImageName[] = [
  "context-manager",
  "ontology-engine",
  "enrichment",
  "kg-build",
  "preprocessing",
  "vkg",
];

/** Every source that can be set, and which images take it. */
export const IMAGE_BUILD_SOURCES: Readonly<Record<string, SourceSpec>> = {
  pipIndexUrl: {
    contextKey: "image_pip_index_url",
    envVar: "SCL_IMAGE_PIP_INDEX_URL",
    kind: "url",
    // pip reads the first, uv (`uv pip install`, context-manager) the second.
    buildArgs: ["PIP_INDEX_URL", "UV_DEFAULT_INDEX"],
    images: [...PYTHON_IMAGES, "entry"],
  },
  torchIndexUrl: {
    contextKey: "image_torch_index_url",
    envVar: "SCL_IMAGE_TORCH_INDEX_URL",
    kind: "url",
    buildArgs: ["TORCH_INDEX_URL"],
    images: ["preprocessing"],
  },
  torchFindLinks: {
    contextKey: "image_torch_find_links",
    envVar: "SCL_IMAGE_TORCH_FIND_LINKS",
    kind: "url",
    // A flat page of wheels over https, or the one wheel on the build host's
    // file server: then the value is that wheel's URL with `#sha256=`, and pip
    // refuses a file with another checksum. A page over plain http would be no
    // use anyway: pip ignores a page on a host that is neither https nor
    // loopback ("not a trusted or secure host") and finds no wheel there.
    httpOnPrivateHost: "pinned",
    buildArgs: ["TORCH_FIND_LINKS"],
    images: ["preprocessing"],
  },
  spacyModelUrl: {
    contextKey: "image_spacy_model_url",
    envVar: "SCL_IMAGE_SPACY_MODEL_URL",
    kind: "url",
    // pip checks the wheel against the `#sha256=` fragment the value must carry.
    httpOnPrivateHost: true,
    buildArgs: ["SPACY_MODEL_URL"],
    images: ["preprocessing"],
  },
  ontopBase: {
    contextKey: "image_ontop_base",
    envVar: "SCL_IMAGE_ONTOP_BASE",
    kind: "url",
    // The archive is checked against the SHA-256 pinned in the Dockerfile.
    httpOnPrivateHost: true,
    buildArgs: ["ONTOP_BASE"],
    images: ["vkg"],
  },
  mavenBase: {
    contextKey: "image_maven_base",
    envVar: "SCL_IMAGE_MAVEN_BASE",
    kind: "url",
    // Every JAR is checked against a pinned SHA-256.
    httpOnPrivateHost: true,
    buildArgs: ["MAVEN_BASE"],
    images: ["vkg"],
  },
  nginxImage: {
    contextKey: "image_nginx_image",
    envVar: "SCL_IMAGE_NGINX_IMAGE",
    kind: "image",
    buildArgs: ["NGINX_IMAGE"],
    images: ["jwks-proxy"],
  },
  keycloakImage: {
    contextKey: "image_keycloak_image",
    envVar: "SCL_IMAGE_KEYCLOAK_IMAGE",
    kind: "image",
    buildArgs: ["KEYCLOAK_IMAGE"],
    images: ["keycloak"],
  },
};

/** Where one image's build fetches from. */
export interface ImageBuildSource {
  /** Build arguments to add to the image's own. Empty when nothing is set. */
  readonly buildArgs: Record<string, string>;
}

// Exactly one fragment, and it is the SHA-256: pip checks the first hash it
// finds in a fragment, so `#md5=…&x#sha256=…` would be checked as an md5.
const SHA256_FRAGMENT = /^[^#]*#sha256=[a-f0-9]{64}$/;
const URL_PATTERN = /^https:\/\/[A-Za-z0-9.-]+(:\d+)?(\/[^\s"'\\$`]*)?$/;
const PRIVATE_HTTP_PATTERN =
  /^http:\/\/(localhost|\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})(:\d+)?(\/[^\s"'\\$`]*)?$/;

/**
 * Whether `url` is `http://` on `localhost`, a loopback address or an RFC 1918
 * private address, written as a dotted quad. Link-local (169.254/16, where
 * instance metadata lives), any other address and every host name but
 * `localhost` are not: a name can resolve to anywhere.
 */
export function isPrivateHttpUrl(url: string): boolean {
  const match = PRIVATE_HTTP_PATTERN.exec(url);
  if (!match) return false;
  if (match[1] === "localhost") return true;
  // Canonical decimal octets only: a leading zero is read as octal by the
  // resolver and curl (`010.0.0.1` is 8.0.0.1), which is not a private address.
  const parts = match[1].split(".");
  if (parts.some((part) => !/^(0|[1-9]\d{0,2})$/.test(part))) return false;
  const octets = parts.map(Number);
  if (octets.some((octet) => octet > 255)) return false;
  const [a, b] = octets;
  return (
    a === 127 ||
    a === 10 ||
    (a === 172 && b >= 16 && b <= 31) ||
    (a === 192 && b === 168)
  );
}
// <registry>/<path>[:tag]@sha256:<digest>. The registry is named (a host with a
// dot or a port, or `localhost`: without one docker reads the first component
// as a docker.io namespace), and the digest is required: the default base images
// are pinned by digest, and a floating tag would let one asset hash stand for
// different image content over time.
const IMAGE_PATTERN =
  /^(localhost|[a-z0-9]+([.-][a-z0-9]+)*\.[a-z0-9]+([.-][a-z0-9]+)*|[a-z0-9]+([.-][a-z0-9]+)*(?=:\d))(:\d+)?(\/[a-z0-9]+([._-][a-z0-9]+)*)+(:[A-Za-z0-9_][A-Za-z0-9._-]{0,127})?@sha256:[a-f0-9]{64}$/;

function contextValue(scope: Construct, spec: SourceSpec): string | undefined {
  const raw: unknown = scope.node.tryGetContext(spec.contextKey);
  const text = raw === undefined || raw === null ? "" : String(raw).trim();
  if (text === "") return undefined;
  const onPrivateHttp = !!spec.httpOnPrivateHost && isPrivateHttpUrl(text);
  if (spec.kind === "url" && !URL_PATTERN.test(text) && !onPrivateHttp) {
    throw new Error(
      `${spec.contextKey} (${spec.envVar}) must be an https:// URL without blanks, quotes, backslashes, "$" or backticks` +
        (spec.httpOnPrivateHost === "pinned"
          ? " (or one file's http:// URL on localhost, a loopback or a private address, ending in #sha256=<digest>: a file server on the build host)"
          : spec.httpOnPrivateHost
            ? " (or http:// on localhost, a loopback or a private address: a file server on the build host)"
            : "") +
        `, got "${text}"`,
    );
  }
  if (
    onPrivateHttp &&
    spec.httpOnPrivateHost === "pinned" &&
    !SHA256_FRAGMENT.test(text)
  ) {
    // Over plain http nothing vouches for the file but its checksum, and pip
    // checks a download against the fragment of the link it came from.
    throw new Error(
      `${spec.contextKey} (${spec.envVar}) over http:// must be one file's URL with exactly one fragment, ` +
        "#sha256=<the file's SHA-256, 64 hex digits>, so that pip refuses any other file; " +
        `a page of links is accepted over https:// only, got "${text}"`,
    );
  }
  if (
    spec === IMAGE_BUILD_SOURCES.spacyModelUrl &&
    !SHA256_FRAGMENT.test(text)
  ) {
    // By default the build takes the wheel from the model's own release page
    // over TLS; a copy from elsewhere is pinned to its content. pip checks the
    // fragment of a direct URL against the file it downloaded.
    throw new Error(
      `${spec.contextKey} (${spec.envVar}) must have exactly one fragment, #sha256=<the wheel's SHA-256, 64 hex digits>, ` +
        "so that pip refuses a file that is not the model wheel",
    );
  }
  if (spec.kind === "image" && !IMAGE_PATTERN.test(text)) {
    throw new Error(
      `${spec.contextKey} (${spec.envVar}) must be an image reference with its registry and its digest, ` +
        `such as public.ecr.aws/nginx/nginx-unprivileged:1.28-alpine@sha256:<64 hex digits>, got "${text}"`,
    );
  }
  return text;
}

/**
 * The extra build arguments of `image`, from the context of `scope`. With no
 * source set that the image takes: no argument, i.e. the build with the
 * Dockerfile's defaults, unchanged.
 *
 * Throws at synth on a value that is not an https URL (or an image reference),
 * for every key, whichever image is asked about.
 */
export function imageBuildSource(
  scope: Construct,
  image: ImageName,
): ImageBuildSource {
  const buildArgs: Record<string, string> = {};
  for (const spec of Object.values(IMAGE_BUILD_SOURCES)) {
    const value = contextValue(scope, spec);
    if (value === undefined) continue;
    if (!spec.images.includes(image)) continue;
    for (const name of spec.buildArgs) {
      // The entry Dockerfile declares PIP_INDEX_URL only: it has no uv step.
      if (image === "entry" && name === "UV_DEFAULT_INDEX") continue;
      buildArgs[name] = value;
    }
  }
  return { buildArgs };
}

/** Whether any image build source is set (for messages). */
export function anyImageBuildSourceSet(scope: Construct): boolean {
  return Object.values(IMAGE_BUILD_SOURCES).some(
    (spec) => contextValue(scope, spec) !== undefined,
  );
}

/**
 * `file`, `buildArgs` and `exclude` of an image asset, to spread into its
 * props: the image's Dockerfile and its own build arguments, plus - when a
 * source the image takes is set - the arguments that carry the sources.
 *
 * For an image built from the repository root, `exclude` narrows the build
 * context to the paths that image's build reads and the Dockerfile it is built
 * from (image-build-contexts.ts), so a file only another image reads is not
 * part of this one's asset hash. The Dockerfile is named by its full path:
 * CDK re-includes a Dockerfile by its base name only, which matches at the
 * root of the context.
 *
 * For any other image the result holds `file` and `buildArgs` only, and a key
 * is left out when its value is undefined: with nothing set, exactly `file`
 * and `ownBuildArgs`.
 */
export function imageAssetSource(
  scope: Construct,
  image: ImageName,
  file?: string,
  ownBuildArgs?: Record<string, string>,
): { file?: string; buildArgs?: Record<string, string>; exclude?: string[] } {
  const source = imageBuildSource(scope, image);
  const extra = Object.keys(source.buildArgs).length > 0;
  const buildArgs = extra
    ? { ...(ownBuildArgs ?? {}), ...source.buildArgs }
    : ownBuildArgs;
  if (isRootContextImage(image) && file === undefined) {
    throw new Error(
      `The image ${image} is built from the repository root and needs the path of its Dockerfile`,
    );
  }
  return {
    ...(file !== undefined && { file }),
    ...(buildArgs !== undefined && { buildArgs }),
    ...(isRootContextImage(image) &&
      file !== undefined && { exclude: imageContextExclude(image, file) }),
  };
}

/**
 * The image of one of the three containers the identity-provider and entry
 * constructs build themselves (`keycloak`, `jwks-proxy`, `entry`), for the
 * construct's image prop, when an image build source is set that the image
 * takes: a base image or a package index reachable from the build host. This
 * is the construct's own asset with build arguments added. With nothing set
 * the result is undefined: the construct builds its image itself.
 *
 * `architecture` and `ownBuildArgs` must be what the construct uses by default
 * for that image (the identity provider's two containers are ARM64; the entry
 * is X86_64 and carries the IPv4-preference argument).
 */
export function mirroredContainerImage(
  scope: Construct,
  image: ImageName,
  directory: string[],
  architecture: ecs.CpuArchitecture = ecs.CpuArchitecture.ARM64,
  ownBuildArgs?: Record<string, string>,
): ecs.ContainerImage | undefined {
  const source = imageBuildSource(scope, image);
  if (Object.keys(source.buildArgs).length === 0) return undefined;
  return ecs.ContainerImage.fromAsset(fromRoot(...directory), {
    platform:
      architecture === ecs.CpuArchitecture.ARM64
        ? Platform.LINUX_ARM64
        : Platform.LINUX_AMD64,
    buildArgs: { ...(ownBuildArgs ?? {}), ...source.buildArgs },
  });
}
