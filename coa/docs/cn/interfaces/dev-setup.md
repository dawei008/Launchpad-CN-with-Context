# Working in a worktree: setup and how to run the checks

Each trap below also reproduces on the pristine upstream v0.3.11 checkout, so none is caused by the China port.

## 1. Toolchain and dependencies

```bash
export PATH="$HOME/.local/bin:$PATH"
cd <your worktree>
mise trust .
mise exec -- make setup        # dependencies + Smithy codegen, several minutes
```

Prefix every command with `mise exec --` (Node 22.23.4, Python 3.12, JDK 17, pnpm, uv). After changing a `.smithy` file run `mise exec -- ./scripts/smithy-generate.sh`.

## 2. Block AWS credentials for every test and synth

Put this in the shell before running anything (it is the recipe the gates are run with):

```bash
unset AWS_PROFILE AWS_DEFAULT_PROFILE
unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
export AWS_EC2_METADATA_DISABLED=true
export AWS_CONFIG_FILE=/dev/null
export AWS_SHARED_CREDENTIALS_FILE=/dev/null
```

All five lines matter:

- **`AWS_PROFILE` must be unset, not set to a dummy name.** With `AWS_PROFILE=__none__` the SDKs raise `ProfileNotFound`: `infra` pytest gives `75 failed, 14 errors`.
- The key variables must be unset (or empty), so no static credential is picked up.
- The two files and the metadata switch close the remaining sources. Without them, on a host whose default profile is an assume-role profile whose source credentials the test process cannot get, `cd infra && uv run pytest test/lambdas -q` gives `75 failed, 14 errors` (`CredentialRetrievalError … Ec2InstanceMetadata`). With the recipe it gives `89 passed`.

It also guarantees a sub-session makes no AWS call: the CDK app takes its credentialless path and boto3 clients cannot sign anything.

`scripts/cn-synth.sh` applies the same blocking by itself; you do not need the recipe for it.

The unit tests do not depend on the region the shell exports when run through nx (`pnpm nx run-many -t test`): `nx.json` sets `AWS_REGION` and `AWS_DEFAULT_REGION` to `us-east-1` for every `test` target, and the suites of `context-manager`, `data-layer`, `sources` and `tests/unit` also pin it in their own `conftest.py`. The exception is a direct `uv run pytest libs/common`: in a shell with China region variables its 13 region-dependent tests (`test_sparql_config.py`) fail, so run it with the region unset or commercial — that suite cannot be pinned from a file outside `libs/common/`, and every file inside it is part of six images' build context.

## 3. esbuild wrapper (once per worktree)

CDK's `NodejsFunction` bundles with `pnpm exec -- esbuild` run from the repo root, where esbuild is not linked (it is a dependency of `infra/`). Without a fix, three infra jest suites fail (`auth-stack`, `user-pool-user`, `web-stack`, 25 tests, `Command "esbuild" not found`).

```bash
cd <your worktree>
printf '#!/bin/sh\nexec "%s/infra/node_modules/.bin/esbuild" "$@"\n' "$PWD" > node_modules/.bin/esbuild
chmod +x node_modules/.bin/esbuild
mise exec -- pnpm exec -- esbuild --version     # prints 0.28.2
```

Use a wrapper script, not a symlink: the target is a shell shim with relative paths and breaks when linked. `node_modules/` is untracked, so this is not a repo change and must be repeated in each worktree.

## 4. Commands

Run from the worktree root, with §2 in effect.

| What | Command |
|---|---|
| Partition lint | `make cn-lint` (= `scripts/cn_lint.sh`). **Not** part of `nx run-many`, so run it explicitly |
| Every project's tests | `mise exec -- pnpm nx run-many -t test --skip-nx-cache` |
| Every project's lint | `mise exec -- pnpm nx run-many -t lint --skip-nx-cache` (`make lint` adds the version check and `cn-lint`) |
| Infra jest only | `cd infra && mise exec -- pnpm exec jest --coverage=false [test/path]` |
| Partition regression only | `cd infra && mise exec -- pnpm exec jest --coverage=false test/partition-regression.test.ts` |
| Infra Python tests | `cd infra && mise exec -- uv run pytest test/lambdas -q` |
| One Python package | `mise exec -- uv run pytest packages/<name>/tests/unit -q` (one package per invocation; several together collide on `conftest`) |
| Repo-level suite | `mise exec -- uv run pytest tests/unit -q` |
| Synth | `mise exec -- scripts/cn-synth.sh cn-northwest-1 resource_prefix=<prefix> env=<env>` (or `SCL_PREFIX=<prefix> make cn-synth ENV=<env>`): the default switches. The app has no default prefix or environment, so both are named |
| cfn-lint for a region | `mise exec -- scripts/cn-cfn-lint.sh cn-northwest-1 resource_prefix=<prefix> env=<env>` (or `SCL_PREFIX=<prefix> make cn-cfn-lint ENV=<env>`); `-d <dir>` / `OUT=<dir>` lints an existing synth output and needs no names |
| Entry image as its task runs it | `flock /tmp/coa-cn-gate.lock make cn-entry-image-check` (= `entry/scripts/check_image_filesystem.sh`; needs docker; set `CDK_DOCKER` where docker runs through a wrapper). **Part of the gate for any change to `entry/Dockerfile` or to the volume, mount, user or read-only setting of the entry container in `infra/lib/constructs/cn/entry/public-entry.ts`**: no other gate runs the image, and unit tests cannot see what the task's volume looks like. Not part of `nx run-many` |

**Always synthesize through `scripts/cn-synth.sh`.** The CDK CLI overwrites `CDK_DEFAULT_REGION` with the region it resolves itself (`AWS_REGION`, `AWS_DEFAULT_REGION`, the profile, else `us-east-1`), so `CDK_DEFAULT_REGION=cn-northwest-1 cdk synth` synthesizes for another region and exits 0. The script sets all three variables, blocks credentials, and exits 3 unless the network template's VPC endpoint service names belong to the requested region's partition. `-o <dir>` keeps the templates; extra arguments are CDK context pairs. The "China full synth" gate is `scripts/cn-synth.sh cn-northwest-1`.

## 5. Git hooks

Hooks must never be skipped, not with `--no-verify` and not with `SKIP=`. The hooks are ruff, ruff-format, one mypy hook per package the project type-checks (the package's own nx lint command), and `cn-lint`. A mypy hook fires only for files under its own package's `src/`: after changing `libs/common`, run `mise exec -- pnpm nx run-many -t lint` to type-check the packages that import it. If a hook fails on a file you did not touch, stop and report it with the exact output.

## 6. Building and deploying from inside China

Optional. Everything here is off unless you set it, and a build without these inputs is what it always was: same Dockerfiles, same build arguments, same image asset hashes (`infra/test/utils/image-build-sources.test.ts`).

Why: from a host in `cn-northwest-1`, docker.io does not answer; pypi.org, registry.npmjs.org, github.com and services.gradle.org are unusable or very slow; public.ecr.aws, quay.io and the China mirrors are fast, and pushing images to the regional registry is tens of times faster than from abroad.

### 6.1 Toolchain without mise

mise fetches Python and pnpm from GitHub release assets, which do not arrive. The setup scripts only need the tools on `PATH`, whoever installed them (`scripts/cn-inregion-setup.sh --check` lists what is missing). On Amazon Linux 2023:

```bash
sudo dnf install -y git python3.12 python3.12-pip java-17-amazon-corretto-devel docker
# Node: the version .mise.toml pins, from the npm mirror's binary archive
NODE=22.23.4
curl -fsSL https://registry.npmmirror.com/-/binary/node/v$NODE/node-v$NODE-linux-x64.tar.xz | sudo tar -xJ -C /usr/local --strip-components=1
python3.12 -m pip install --user -i https://pypi.tuna.tsinghua.edu.cn/simple uv
npm install -g --registry https://registry.npmmirror.com pnpm@10.34.5      # the version .mise.toml pins
# The Node archive above is the one download here that nothing verifies: compare it with the SHASUMS256.txt
# nodejs.org publishes for that version (fetched where nodejs.org is reachable) before unpacking it as root.
```

On an x86 host the arm64 images (context-manager, vkg, the identity provider's two) are built under emulation: install your distribution's QEMU user-mode emulation with binfmt registration (the system package works). The `tonistiigi/binfmt` image is on docker.io and does not arrive.

Then drop the `mise exec --` prefix from the commands of §4. §2 (block AWS credentials for tests and synths) and §3 (the esbuild wrapper) apply unchanged.

### 6.2 `make setup`: use `scripts/cn-inregion-setup.sh`

```bash
scripts/cn-inregion-setup.sh
```

It replaces a bare `make setup` on such a host and changes no tracked file:

1. checks the toolchain;
2. puts the Gradle distribution that `models/gradle/wrapper/gradle-wrapper.properties` asks for into the wrapper's cache (`$GRADLE_USER_HOME/wrapper/dists/<name>/<hash>/`), from a mirror, **after checking its SHA-256** against `scripts/lib/gradle-distribution-sha256.txt` (the values published by services.gradle.org). The tracked wrapper properties keep the stock URL;
3. runs `make setup` with a PyPI mirror for uv and pip (`UV_DEFAULT_INDEX`, `PIP_INDEX_URL`) and an npm mirror (`npm_config_registry`). `make setup` syncs the Python workspace with `uv sync --all-packages --locked`, which stops when `uv.lock` is out of date instead of rewriting it; a mirror makes uv rewrite the lock's download addresses, so for this one run the script sets `SCL_SETUP_UV_LOCK_REWRITE=mirror` and the sync runs without `--locked` (step 4 is the check instead). Nothing else sets that variable;
4. **puts `uv.lock` back, if nothing but addresses changed.** Given another index, uv rewrites every download address in the lock (about 2,600 lines). For a few files the mirror serves neither size nor upload time, and uv drops those two fields there (nine lines with the default mirror). The script compares everything the lock pins (every hash and version, and which packages and files there are) with the committed lock before it restores the file. Five container images have `uv.lock` in their build context, so a deploy from the rewritten file would give them new asset hashes and rebuild and roll them for no change. There is no way to make uv use a mirror and leave the lock alone (`--frozen` installs from the addresses in the lock, which are the unreachable ones), so the script restores the file after the setup; the installed packages are unaffected;
5. fails unless every tracked file that feeds a container image is what git has.

Mirrors, each with a default: `SCL_SETUP_PYPI_MIRROR` (Tsinghua), `SCL_SETUP_NPM_REGISTRY` (npmmirror), `SCL_SETUP_GRADLE_DIST_BASE` (Tencent; the file is `<base>/gradle-<version>-bin.zip`). `--check` runs steps 1 and 5 and changes nothing; `--seed-gradle-only` runs step 2.

If you run `uv sync` yourself with a mirror later, restore the lock: `git checkout -- uv.lock`. While `uv.lock` differs from the committed file only in download addresses, `scripts/deploy.sh` and `scripts/deploy-serve.sh` **refuse** to deploy; `SCL_ALLOW_MODIFIED_IMAGE_INPUTS=true` makes it a warning. They **warn** about any other modified tracked file that feeds an image (`scripts/lib/image-inputs.sh`). "Only in download addresses" is checked, not assumed: the two locks are compared with every `registry =` and `url =` value blanked and the `size` and `upload-time` fields dropped (a mirror does not serve them for every file), and must then be the same byte for byte. A hash or version that differs, or a package or file added or removed, is a real change of the lock; the setup script does not put such a lock back, it leaves it and fails, because it means the mirror served something else than what is pinned.

**Untracked files in a build context.** The same goes for files git does not track at all: test output that lands inside an image's build context renames the image, and a stray file in the code directory of one of the four Lambda functions whose code is a plain directory renames that function's code asset (confirmed by a synth): `infra/lambda/vkg-reload`, `infra/lib/lambdas/lakeformation-admin` and `packages/sources/database/trigger`, where a `__pycache__` counts (importing the handler in a test creates it), and the identity provider's initializer `idp/init`, whose asset leaves caches out but not other files. Bundled Lambda code is not affected by caches: its hash is computed from the sources without them. `packages/vkg` has no ignore file, so `.coverage`, `junit.xml`, `.pytest_cache` and `__pycache__` there all count; the root `.dockerignore` leaves out `coverage.xml`, `junit.xml` and the caches but not `.coverage`, which a test run writes into `libs/common/` and `packages/sources/`, inside the context of five images (confirmed by a synth: with those two files the five hashes differ from a clean tree's). After their synth, `scripts/deploy.sh` and `scripts/deploy-serve.sh` look at the build contexts CDK staged and compare them with `git ls-files` (`scripts/cn_image_context_check.py`); what `make setup` generates under `smithy-generated/` is expected. A finding is listed with the remedy:

```bash
git clean -X -n -- libs packages entry idp infra/lambda infra/lib/lambdas     # what would be removed (ignored files only)
git clean -X -f -- libs packages entry idp infra/lambda infra/lib/lambdas     # remove them; or deploy from a fresh checkout of the same commit
```

The deploy is then **refused**. `SCL_IMAGE_CONTEXT_LEFTOVERS=warn` (deploy anyway and accept that the images are rebuilt and rolled) or `=refuse` decides explicitly. No `.dockerignore` was added or changed for this: that would change every image's fingerprint. Not covered by the check: an untracked file that is not a cache inside a source directory of bundled Lambda code (`packages/*/src`, `libs/common/src`): it enters that function's code hash and is not reported. Run the tests in another checkout than the one you deploy from, or clean before deploying.

### 6.3 Image builds through mirrors

One place: these variables, read by `scripts/deploy.sh` and `scripts/deploy-serve.sh` (`scripts/lib/cdk-context.sh`) and passed to the image assets as CDK context (`infra/lib/utils/image-build-sources.ts`). All unset by default. (`deploy-serve.sh` builds the context-manager image itself, outside CDK; it passes the same build arguments when `SCL_IMAGE_PIP_INDEX_URL` is set.)

| Variable (context key) | What | Images |
|---|---|---|
| `SCL_IMAGE_PIP_INDEX_URL` (`image_pip_index_url`) | PyPI index for `pip` and for `uv pip` inside the builds | context-manager, ontology-engine, enrichment, kg-build, preprocessing, vkg, entry |
| `SCL_IMAGE_TORCH_INDEX_URL` (`image_torch_index_url`) | index of the PyTorch CPU wheels (stock: `https://download.pytorch.org/whl/cpu`), for a mirror that is a package index | preprocessing |
| `SCL_IMAGE_TORCH_FIND_LINKS` (`image_torch_find_links`) | the same for a mirror that is a flat page of wheels (`pip --find-links`), or for the one wheel served from the build host: then its own URL **ending in `#sha256=<digest>`** (required over `http://`; pip refuses a file with another checksum, and ignores a *page* on a plain-http address). The stock index stays listed unless `SCL_IMAGE_TORCH_INDEX_URL` is set too; set that to your PyPI mirror to keep pip away from pytorch.org altogether | preprocessing |
| `SCL_IMAGE_SPACY_MODEL_URL` (`image_spacy_model_url`) | URL of the `en_core_web_sm` wheel, **ending in `#sha256=<digest>`** (required; pip refuses a file with another checksum). Stock: `python -m spacy download en_core_web_sm`, which fetches it from github.com; the wheel is not on PyPI, so serve a copy (below). May be `http://` on the build host or a private address | preprocessing |
| `SCL_IMAGE_ONTOP_BASE` (`image_ontop_base`) | base of the Ontop release archives (stock: `https://github.com/ontop/ontop/releases/download`); the build fetches `<base>/ontop-<version>/ontop-cli-<version>.zip` and checks its pinned SHA-256. May be `http://` on the build host or a private address | vkg |
| `SCL_IMAGE_MAVEN_BASE` (`image_maven_base`) | Maven Central mirror for the Ontop JAR overrides and the H2 JAR (each sha256-pinned). May be `http://` on the build host or a private address | vkg |
| `SCL_IMAGE_NGINX_IMAGE` (`image_nginx_image`) | base image of the JWKS proxy (stock: `nginxinc/nginx-unprivileged:1.28-alpine@sha256:7377697a…` on docker.io) | jwks-proxy |
| `SCL_IMAGE_KEYCLOAK_IMAGE` (`image_keycloak_image`) | base image of the identity provider (stock: quay.io, reachable; only if you mirror it) | keycloak |

Values must be `https://` URLs, or image references with their registry and their digest (`<registry>/<path>[:tag]@sha256:<digest>`; a tag alone is refused); anything else fails the synth. The one exception, plain `http://` on the build host or a private address for the three checksum-verified sources, is explained below.

**The JWKS proxy.** docker.io does not answer from inside China, so there the build needs `SCL_IMAGE_NGINX_IMAGE`. The same image is on public.ecr.aws under the same digest as the stock pin (checked: `public.ecr.aws/nginx/nginx-unprivileged:1.28-alpine` resolves to `sha256:7377697a821c131a924a7105fafbe7414db4e9fcc77a6f08f776f33f141ec3f8`), so this is the identical base image from another registry:

```bash
export SCL_IMAGE_NGINX_IMAGE=public.ecr.aws/nginx/nginx-unprivileged:1.28-alpine@sha256:7377697a821c131a924a7105fafbe7414db4e9fcc77a6f08f776f33f141ec3f8
```

It is not made the default: a default would change the image's asset hash for every existing deployment.

**The two artifacts without a public mirror: the spaCy model wheel and the Ontop archive.** Both come from github.com in the stock build, and both are checked against a SHA-256 in the build, whatever they are fetched from.

- The wheel. The image pins `spacy==3.8.7`, for which `spacy download en_core_web_sm` installs `en_core_web_sm-3.8.0` (spaCy's compatibility table, read): `en_core_web_sm-3.8.0-py3-none-any.whl`, 12,806,118 bytes, SHA-256 `1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85` (computed from the release file). `SCL_IMAGE_SPACY_MODEL_URL` is its URL **with `#sha256=<digest>` at the end**; pip refuses a file with another checksum. The file name must stay the wheel's own.
- The archive. `SCL_IMAGE_ONTOP_BASE=<base>`, with the file at `<base>/ontop-5.5.0/ontop-cli-5.5.0.zip`; the build checks it against the SHA-256 pinned in the Dockerfile.

**In the China partition, an S3 URL does not work for this unless the account has an ICP filing.** Measured in Ningxia, inside a VPC, through the S3 gateway endpoint: an anonymous GET that a bucket policy allows for the VPC endpoint, and a presigned GET signed by the instance role, both answer

```
401 UnauthorizedAccess: You are not authorized to perform this operation
```

It is the same restriction that makes this port serve downloads through the entry instead of presigned URLs. Authenticated API reads work (`aws s3 cp`, about 34 MiB/s there). So the supported recipe is: copy the two files to the build host with credentials, and serve them from the host itself to the image builds.

```bash
# 0. once, where github.com is reachable: fetch, check, and put both into a bucket of yours (private)
curl -fsSLO https://github.com/explosion/spacy-models/releases/download/en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl
echo "1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85  en_core_web_sm-3.8.0-py3-none-any.whl" | sha256sum -c -
curl -fsSLO https://github.com/ontop/ontop/releases/download/ontop-5.5.0/ontop-cli-5.5.0.zip
echo "430dff312e68e8ad41d26e6113160ca2365c28c4fe911926193000a33299458f  ontop-cli-5.5.0.zip" | sha256sum -c -    # ONTOP_SHA256 in packages/vkg/Dockerfile
aws s3 cp en_core_web_sm-3.8.0-py3-none-any.whl s3://<your-bucket>/build-inputs/spacy/
aws s3 cp ontop-cli-5.5.0.zip                   s3://<your-bucket>/build-inputs/ontop-5.5.0/

# 1. on the build host: an authenticated copy, in the layout the builds ask for.
#    One `cp` per file: it needs s3:GetObject only and fails loudly. (`aws s3 sync` also needs
#    s3:ListBucket on the prefix; with GetObject alone it fetches nothing and does not say so.)
mkdir -p /opt/coa-build-inputs/spacy /opt/coa-build-inputs/ontop-5.5.0
aws s3 cp s3://<your-bucket>/build-inputs/spacy/en_core_web_sm-3.8.0-py3-none-any.whl /opt/coa-build-inputs/spacy/
aws s3 cp s3://<your-bucket>/build-inputs/ontop-5.5.0/ontop-cli-5.5.0.zip             /opt/coa-build-inputs/ontop-5.5.0/

# 2. both files are there and are the right ones (stop here if not: an empty directory serves 404s
#    and the build fails minutes later), then serve the directory on the docker bridge address,
#    which build containers reach and nothing outside the host does
( cd /opt/coa-build-inputs && sha256sum -c - <<'SUMS'
1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85  spacy/en_core_web_sm-3.8.0-py3-none-any.whl
430dff312e68e8ad41d26e6113160ca2365c28c4fe911926193000a33299458f  ontop-5.5.0/ontop-cli-5.5.0.zip
SUMS
) && python3 -m http.server 8765 --bind 172.17.0.1 --directory /opt/coa-build-inputs &

# 3. the two inputs
export SCL_IMAGE_SPACY_MODEL_URL="http://172.17.0.1:8765/spacy/en_core_web_sm-3.8.0-py3-none-any.whl#sha256=1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85"
export SCL_IMAGE_ONTOP_BASE="http://172.17.0.1:8765"
```

`172.17.0.1` is docker's default bridge address (`docker network inspect bridge` shows yours); with host networking for builds (`CDK_DOCKER` set to a `--network host` wrapper) use `127.0.0.1` in both places.

Plain `http://` is accepted for these two inputs, for `SCL_IMAGE_MAVEN_BASE` and for `SCL_IMAGE_TORCH_FIND_LINKS` when it is one wheel's URL ending in `#sha256=<digest>`, and only on `localhost`, a loopback address or a private address (10/8, 172.16/12, 192.168/16) written as numbers; link-local addresses, public addresses and host names are refused, and so is `http://` for the pip and PyTorch indexes and for a page of links. The reason it is acceptable here: each of these downloads is checked in the build against a pinned SHA-256 (the wheel's URL fragment, `ONTOP_SHA256`, the JAR pins), so a file changed on the way is refused whatever the transport; what pip installs from an index or a page is not pinned that way, so those stay `https://`.

**The PyTorch wheel from the build host.** A mirror can be reachable and still slow for pip: in Ningxia pip gets the 192 MB CPU wheel from the Aliyun mirror at about 180 KiB/s (sixteen minutes of every preprocessing build), while curl gets the same file at 17 MB/s. Serve the wheel from the host like the two files above and give its URL as `SCL_IMAGE_TORCH_FIND_LINKS`, with the checksum: `http://172.17.0.1:8765/torch/torch-<version>%2Bcpu-cp312-cp312-manylinux_2_28_x86_64.whl#sha256=<digest>` (`%2B` is the `+` of the file name). A directory URL does not work there: pip ignores a page on a host that is neither https nor loopback. `constraints.txt` pins `torch==<version>+cpu`, which only that wheel satisfies; its dependencies and every other package still come from the PyPI mirror. `platform/buildhost/` has the file, its checksum and the fixed value for an environment.

**The URL is part of the image's asset hash** (it is a build argument). Keep the address, port and path the same between deployments and between hosts that deploy the same environment: a different address renames the preprocessing or vkg image, which is then rebuilt and its service rolled, for the same content.

With an ICP filing (or outside the China partition), an `https://` S3 address works as anywhere and is equally valid: `https://<bucket>.s3.<region>.<suffix>/build-inputs/spacy/en_core_web_sm-3.8.0-py3-none-any.whl#sha256=…` for the wheel, `https://<bucket>.s3.<region>.<suffix>/build-inputs` for the Ontop base. Use an address that needs no signature (a bucket policy for the build host's VPC endpoint): a presigned URL is different each time it is made, so it would rename the image on every deploy, and a base URL has no room for a query string.

When the spaCy or Ontop pin in a Dockerfile changes, the file follows it: host the new one and change the URL (and, for the wheel, the digest).

**How it works, and what it costs.** Each Dockerfile declares the sources it fetches from as build arguments (`ARG PIP_INDEX_URL`, `ARG UV_DEFAULT_INDEX`, `ARG TORCH_INDEX_URL`, …), every argument defaulting to the public source, so a build without arguments fetches from there. A variable above reaches the images in its row as those build arguments, on the image's own Dockerfile; with nothing set no argument is passed. (`infra/test/utils/image-build-sources.test.ts` holds each image to exactly the arguments its Dockerfile declares.) A Dockerfile that gains a download outside those arguments fails `make lint`: `scripts/cn_dockerfile_sources.py` (`make cn-dockerfile-sources`) reports a fixed `http(s)://` address, a package index named on a command line, a base image outside public.ecr.aws and a command that fetches by itself; what it does not recognise is listed at the top of the script.

**Setting any of these changes the asset hash of every image that uses it** (the build arguments are part of the hash). The first deploy with them builds those images again and rolls the services that run them, once; after that the hashes are stable for as long as the values are. Keep the values the same on every host that deploys the same environment, or each switch rolls the images again. A download added to a Dockerfile needs its own build argument (and a row above) to be reachable through a mirror: nothing checks a Dockerfile for a fixed address, a command that fetches by itself (`spacy download`, `git clone`, `uv sync`, `npm ci`, …) or a base image from a registry that does not answer from inside China; such a step shows when the image is built there.

### 6.4 The whole path, in order

```bash
# once per host
#   §6.1 toolchain; clone or unpack the tree as a git work tree
scripts/cn-inregion-setup.sh                      # §6.2
#   §3: the esbuild wrapper, once per work tree

# every deploy: the deployment's own inputs plus the build sources
export AWS_REGION=cn-northwest-1 SCL_IDP_ADMIN_USERNAME=admin SCL_LLM_BASE_URL=... SCL_LLM_API_KEY_SECRET_ARN=...
export SCL_IMAGE_PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
export SCL_IMAGE_NGINX_IMAGE=public.ecr.aws/nginx/nginx-unprivileged:1.28-alpine@sha256:7377697a821c131a924a7105fafbe7414db4e9fcc77a6f08f776f33f141ec3f8
export SCL_IMAGE_TORCH_FIND_LINKS=<flat page of PyTorch CPU wheels>   # or SCL_IMAGE_TORCH_INDEX_URL=<index>
export SCL_IMAGE_TORCH_INDEX_URL=$SCL_IMAGE_PIP_INDEX_URL             # with find-links: keeps pip off pytorch.org
# the two files served from this host (§6.3: aws s3 cp each, sha256sum -c, then python3 -m http.server 8765 --bind 172.17.0.1)
export SCL_IMAGE_SPACY_MODEL_URL="http://172.17.0.1:8765/spacy/en_core_web_sm-3.8.0-py3-none-any.whl#sha256=1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85"
export SCL_IMAGE_ONTOP_BASE=http://172.17.0.1:8765
export SCL_IMAGE_MAVEN_BASE=https://maven.aliyun.com/repository/public
# what the deploy scripts themselves download on this host (below)
export SCL_BUNDLING_PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple   # Lambda bundling during the synth
export npm_config_registry=https://registry.npmmirror.com                    # pnpm install --frozen-lockfile

# The deployment and the commit to deploy are named; none of the three has a default,
# and the checkout must be a clean one of that commit (scripts/lib/deploy_target.py).
export SCL_PREFIX=<prefix> SCL_EXPECT_COMMIT=<full commit id>

scripts/preflight-deploy.sh <env>
scripts/deploy.sh <env> --publish-assets-only       # builds and pushes all images; touches no stack
scripts/deploy.sh <env> --phase 2                   # or --phase 1 first, on a new deployment
```

Two artifacts have no public mirror named here: the `en_core_web_sm` wheel and the Ontop release archive (§6.3; both come from github.com in the stock build). Copy them to the build host and serve them from it; an S3 URL does not work in the China partition without an ICP filing. Both are checksum-checked in the build: the archive against the SHA-256 pinned in the Dockerfile, the wheel against the fragment of its URL.

**What the deploy scripts download on the host, besides the image builds.**

- **Lambda bundling, during every synth that has not bundled yet.** The CDK app installs the dependencies of each bundled Python function on the host: `uv pip install --no-config --require-hashes --target <cdk.out>/asset.<hash>-building --python-platform x86_64-manylinux2014 --python-version 3.12 --only-binary :all: -q --no-cache -r <the function's requirements.lock.txt>` (`infra/lib/utils/python-bundling.ts`, stock). In the default China configuration that is 10 installs, 213 distributions, about 450 MB unpacked, with no cache between them (`--no-cache`); a bundle already in `infra/cdk.out` is not built again. `--no-config` ignores uv's configuration files, not its environment: the index is `UV_DEFAULT_INDEX` (`UV_INDEX_URL` also works; `PIP_INDEX_URL` is **not** read by uv). `SCL_BUNDLING_PIP_INDEX_URL=<https index>` makes `deploy.sh` and `deploy-serve.sh` export `UV_DEFAULT_INDEX` right before their first `cdk` command, after the install and the build, so that nothing but the `cdk` commands sees it. It is not CDK context: a bundle is named by a hash of its sources, its lock and the runtime constraints, and the lock pins every file by SHA-256, so the mirror changes no asset hash and no template (confirmed by two synths, and the installed trees are identical). Unset, nothing changes; in the China partition the scripts then print a note. For a `cdk` command you run yourself (`cdk diff`, `cdk synth`, `scripts/cn-synth.sh`), put the variable on that command only: `UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple pnpm --filter coa-infra exec cdk diff …`. Do not export `UV_DEFAULT_INDEX` in the shell: a later `uv sync` or `uv run` there rewrites `uv.lock` (§6.2). `cdk ls` and `cdk destroy` bundle nothing.
- If uv fails for a bundle, the CDK falls back to Docker: it pulls `public.ecr.aws/sam/build-python3.12` and runs `pip install` in it, from pypi.org, with no way to name a mirror. On a host inside China that fallback stalls; a synth that sits in `docker run … sam/build-python3.12` means the uv install failed first (run the command above by hand to see why).
- Preflight's warning "Neither pip nor pip3 is functional. Docker bundling required." on a host installed as in §6.1 (which has `pip3.12`, no `pip`) is about the host's tools and can be ignored: the bundling uses uv, not pip, and falls back to Docker only when the uv install fails.
- **`pnpm install --frozen-lockfile`**, from the npm registry; `npm_config_registry` names a mirror, and the frozen install cannot change `pnpm-lock.yaml`. After `cn-inregion-setup.sh` it finds everything installed. esbuild's binary is one of these packages, not a separate download.
- `pnpm nx run-many -t build` (TypeScript and the web application's Vite build) and `preflight-deploy.sh` download nothing; with the self-hosted identity provider, preflight probes quay.io and docker.io for at most 15 s each unless the corresponding `SCL_IMAGE_*_IMAGE` is set.
- The CDK CLI looks for its notices on the network; that is not needed for a deploy (not measured from inside China whether it delays one).
- `scripts/deploy-serve.sh` only, on a host that has no `arm64builder` yet: `docker run tonistiigi/binfmt` and `docker buildx create`, which pull `tonistiigi/binfmt` and `moby/buildkit` from docker.io. Neither is covered by an input; once the builder exists they are not run. `deploy.sh` builds through the CDK and does not need them.

Not covered: `make test` and the other development commands on such a host (they need the same PyPI and npm mirrors in your own shell); anything the running services download at run time.

### 6.5 The build host's role

What the role of a build and deploy host must be allowed to do, for `scripts/preflight-deploy.sh` and `scripts/deploy.sh` (any phase, `--publish-assets-only` included) in the China configuration. Everything that changes the account is done by the four CDK bootstrap roles, which the CDK CLI assumes; the host's own role only assumes them and reads a few things before the CDK starts. `job-function/ViewOnlyAccess` is not needed.

**What "minimum" means here.** It describes the role's direct permissions only. Through the roles it may assume, the host can do far more: the deploy role can start CloudFormation with the bootstrap's execution role, which a default `cdk bootstrap` gives `AdministratorAccess`; the lookup role reads most of the account; the two publishing roles write the asset bucket and the asset repository. Whoever controls the build host can therefore deploy an arbitrary template with the execution role's rights. Narrowing that is done when the account is bootstrapped (`cdk bootstrap --cloudformation-execution-policies …`), not in this policy. Bootstrapping itself is outside this role: it needs an administrator, once per account and region.

`<ACCOUNT_ID>` is the account; the policy below is for region `cn-northwest-1`, prefix `coa`, environment `dev` and the default bootstrap qualifier `hnb659fds`. With another `SCL_PREFIX`, environment or region, change the names accordingly.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "AssumeCdkBootstrapRoles",
      "Effect": "Allow",
      "Action": "sts:AssumeRole",
      "Resource": [
        "arn:aws-cn:iam::<ACCOUNT_ID>:role/cdk-hnb659fds-deploy-role-<ACCOUNT_ID>-cn-northwest-1",
        "arn:aws-cn:iam::<ACCOUNT_ID>:role/cdk-hnb659fds-file-publishing-role-<ACCOUNT_ID>-cn-northwest-1",
        "arn:aws-cn:iam::<ACCOUNT_ID>:role/cdk-hnb659fds-image-publishing-role-<ACCOUNT_ID>-cn-northwest-1",
        "arn:aws-cn:iam::<ACCOUNT_ID>:role/cdk-hnb659fds-lookup-role-<ACCOUNT_ID>-cn-northwest-1"
      ]
    },
    {
      "Sid": "ReadDeploymentConfig",
      "Effect": "Allow",
      "Action": "ssm:GetParameter",
      "Resource": "arn:aws-cn:ssm:cn-northwest-1:<ACCOUNT_ID>:parameter/coa/config"
    },
    {
      "Sid": "ReadIdentityStack",
      "Effect": "Allow",
      "Action": "cloudformation:DescribeStacks",
      "Resource": "arn:aws-cn:cloudformation:cn-northwest-1:<ACCOUNT_ID>:stack/coa-dev-identity/*"
    },
    {
      "Sid": "ReadNetworkStack",
      "Effect": "Allow",
      "Action": ["cloudformation:DescribeStacks", "cloudformation:ListStackResources"],
      "Resource": "arn:aws-cn:cloudformation:cn-northwest-1:<ACCOUNT_ID>:stack/coa-dev-network/*"
    },
    {
      "Sid": "ReadBootstrapAndTestDatabaseStacks",
      "Effect": "Allow",
      "Action": "cloudformation:DescribeStacks",
      "Resource": [
        "arn:aws-cn:cloudformation:cn-northwest-1:<ACCOUNT_ID>:stack/CDKToolkit/*",
        "arn:aws-cn:cloudformation:cn-northwest-1:<ACCOUNT_ID>:stack/coa-integ-test-databases/*"
      ]
    },
    {
      "Sid": "ReadServeStackForQueryTraceGuard",
      "Effect": "Allow",
      "Action": "cloudformation:ListStackResources",
      "Resource": "arn:aws-cn:cloudformation:cn-northwest-1:<ACCOUNT_ID>:stack/coa-dev-serve/*"
    },
    {
      "Sid": "ReadQueryTraceTableForGuard",
      "Effect": "Allow",
      "Action": "dynamodb:DescribeTable",
      "Resource": "arn:aws-cn:dynamodb:cn-northwest-1:<ACCOUNT_ID>:table/coa-dev-query-traces"
    },
    {
      "Sid": "PreflightLambdaConcurrency",
      "Effect": "Allow",
      "Action": "lambda:GetAccountSettings",
      "Resource": "*"
    },
    {
      "Sid": "PreflightOpenSearchServiceLinkedRole",
      "Effect": "Allow",
      "Action": "iam:GetRole",
      "Resource": "arn:aws-cn:iam::<ACCOUNT_ID>:role/aws-service-role/*/AWSServiceRoleForAmazonOpenSearchService"
    },
    {
      "Sid": "PreflightNetworkQuotasAndTeardown",
      "Effect": "Allow",
      "Action": [
        "ec2:DescribeVpcs",
        "ec2:DescribeInternetGateways",
        "ec2:DescribeAddresses",
        "ec2:DescribeSecurityGroups",
        "servicequotas:GetServiceQuota"
      ],
      "Resource": "*"
    }
  ]
}
```

| Statement | Who calls it | Needed for | Without it |
|---|---|---|---|
| `AssumeCdkBootstrapRoles` | the CDK CLI, in `cdk synth` (context lookups), `cdk publish-assets`, `cdk deploy`, `cdk diff`. A `cdk diff` run by hand is read-only only with `--no-change-set`: by default this CLI version creates a change set, through the deploy role, on every stack that already exists and deletes it afterwards. `deploy.sh` runs no `cdk diff` | **required** | no asset is published and no stack deployed. The CLI falls back to the host's own credentials when it cannot assume a role, and those then lack everything else |
| `ReadDeploymentConfig` | `scripts/cn_deploy_config.py --check`; the CDK app itself at every synth (`infra/bin/app.ts`, `getConfigFromSSM`) | **required** | `deploy.sh` stops at "Checking /coa/config and the addresses against the identity stack"; a synth with credentials fails with `Could not read SSM /coa/config`. The parameter is a plain `String`: no KMS permission is involved |
| `ReadIdentityStack` | `scripts/cn_deploy_config.py --check`, and `--check-addresses` in phase 1: `describe-stacks` for the outputs, which hold the issuer, the key address and the addresses the stack was deployed with. Nothing lists the stack's resources: it allocates no Elastic IP (`platform/addresses` does), so there is none to look for | **required**, in every phase | by the code: `deploy.sh` stops there ("cannot read the outputs of …"); not run against a real role |
| `ReadNetworkStack`: `DescribeStacks` | `scripts/check-teardown-pending.sh`, run by preflight | preflight only, **a safety check** | measured: warning "Could not check for a pending teardown"; a deploy over a network stack that is `DELETE_IN_PROGRESS` or `DELETE_FAILED` is then not refused before it starts |
| `ReadNetworkStack`: `ListStackResources` | `scripts/cn_deploy_config.py --check`, and `--check-addresses` in phase 1: the types and states of the network stack's resources, which say whether it owns the environment's VPC | **required**, in every phase | by the code, not run against a real role: `deploy.sh` stops there ("cannot read the resources of …"). The check refuses a deploy that would move a deployed environment between a VPC of its own and one it is handed (`SCL_VPC_ID`), and does not guess when it cannot read |
| the same | `scripts/check-vpc-limit.sh`, run by preflight | preflight only, but **its absence can refuse a deploy wrongly** | the denial is silent (the script discards the error): it cannot see that the deployment already has its VPC and treats an update as a first deploy. Then either the EC2 counts of the next row are denied too (measured: warning "Network quota check incomplete"), or they are allowed and an account that is at its VPC, Internet-gateway or Elastic-IP quota gets the error "Network quota reached" and a stopped deploy, on an update that creates none of them. With it, an update prints "Network quota check skipped: update reuses the VPC" and makes no EC2 call (measured) |
| `ReadBootstrapAndTestDatabaseStacks`, `CDKToolkit` | `preflight-deploy.sh` | **required in effect**: preflight check, but a failing one | preflight reports "CDK is not bootstrapped" as an error, and `deploy.sh` stops |
| the same, `coa-integ-test-databases` | `deploy.sh` (`coa_add_jdbc_peering_context`) | **required if that stack exists** | **fully silent** (the script discards the error text): a denied call is read as "no such stack", exactly like a true absence, and the deploy goes on without the peering context and removes the cross-VPC egress rules an earlier deploy created. Nothing in the output tells the two apart; where the stack does not exist the call fails either way and only the usual warning is printed |
| `ReadServeStackForQueryTraceGuard` | `deploy.sh` and `deploy-serve.sh` (`coa_query_trace_guard` in `scripts/lib/deployment-switches.sh`): is the query trace table a resource of the serve stack? | **a safety check** (`query-trace-history.md` §9.5) | not run against a real role. By the code: the denial is silent when `SCL_QUERY_TRACE_HISTORY` is not set, and a note when it is; the guard then cannot refuse a deployment that would turn the history off by omission, or one through `deploy-serve.sh` that turns it on or off. The table is retained and deletion-protected, so no record is lost either way |
| `ReadQueryTraceTableForGuard` | the same guard, **only when the history is being turned on and its table is not in the stack** | a safety check | not run against a real role. By the code: a note ("could not check whether a table … already exists"); if a table was kept from an earlier deployment, the serve stack then fails in CloudFormation ("already exists") instead of being refused before anything is built |
| `PreflightLambdaConcurrency` | `preflight-deploy.sh` | preflight only | warning "Could not read Lambda account settings"; the headroom check is skipped |
| `PreflightNetworkQuotasAndTeardown`: the three `ec2:Describe*` of VPCs, Internet gateways, addresses, and `servicequotas:GetServiceQuota` | `scripts/check-vpc-limit.sh`, **only when the network stack has no settled VPC** (a first deployment, or after a failed one) | preflight only | measured: warning "Network quota check incomplete … could not count VPCs; …"; a region without room for one more VPC, Internet gateway or Elastic IP is then found only when the network stack fails. Without `GetServiceQuota` alone: "could not read the … quota", the counts are shown without limits. EC2 `Describe*` actions accept no resource; `*` is the only form. `servicequotas:GetServiceQuota` does accept a `quota` resource (`arn:aws-cn:servicequotas:cn-northwest-1:<ACCOUNT_ID>:vpc/L-F678F1CE`, `…:vpc/L-A4707A72`, `…:ec2/L-0263D0A3` would be the three); it is left on `*` because the scoped form has not been run, and what it reads is three numbers |
| the same: `ec2:DescribeSecurityGroups` | `scripts/check-teardown-pending.sh`, **only when a teardown is pending** | preflight only | the refusal is the same; its message lacks the time at which AWS releases the AgentCore network interfaces |
| `PreflightOpenSearchServiceLinkedRole` | `preflight-deploy.sh` | preflight only | warning "Could not check the OpenSearch Service service-linked role", as measured; if the role really is missing, the deploy fails later, when the domain is created |

Not in the policy, on purpose:

- `sts:GetCallerIdentity` (preflight, the CDK CLI): needs no permission.
- `ssm:GetParameter` on `/cdk-bootstrap/hnb659fds/version`: the CLI reads the bootstrap version with the role it assumed, not with the host's credentials (read in the source of aws-cdk 2.1127.0, `EnvironmentResources.versionFromSsmParameter`). A deploy with that version passes without it. If a deploy on another CDK version stops on that parameter, add `"arn:aws-cn:ssm:cn-northwest-1:<ACCOUNT_ID>:parameter/cdk-bootstrap/hnb659fds/version"` to `ReadDeploymentConfig`.
- Any ECR action: the image-publishing role logs in to the registry and pushes; base images come from public registries without credentials.
- EC2 actions for the CDK app: it asks EC2 for availability zones only in a region whose AgentCore zones are restricted (us-east-1), which no China region is. A deployment into a VPC it is handed by ID (`SCL_VPC_ID`) looks nothing up: everything that describes the VPC is given in variables.
- `codeartifact:GetAuthorizationToken`: `scripts/smithy-generate.sh` asks for a token only when `CODEARTIFACT_MAVEN_URL` is set. Preflight runs `make generate` by itself when `smithy-generated/` is missing or older than the models; on a host set up with `cn-inregion-setup.sh` at the same commit it is current.
- `secretsmanager:*`: no deploy script reads or describes the gateway key's secret; the stacks receive its ARN and the running services read it.
- Bedrock and ECR Public: preflight checks neither.

Also needed by such a host, outside this policy: whatever brings the tree and the two hosted files to it (`s3:GetObject` on that bucket's prefix for the `aws s3 cp` of §6.3) and how you log in to it (for Session Manager, the managed policy `AmazonSSMManagedInstanceCore`).

Other scripts need more, and are not covered above:

| Script | Additional actions |
|---|---|
| `scripts/cn_deploy_config.py --write` (after phase 1) | `ssm:PutParameter` on `parameter/coa/config`; `cloudformation:DescribeStacks` on `stack/coa-dev-identity/*` (in the policy) |
| `scripts/deploy-serve.sh` | `ecr:DescribeRepositories`, `ecr:CreateRepository`, `ecr:GetAuthorizationToken` and the push actions on its repository (it builds and pushes with the host's own credentials, not through the CDK); `cloudformation:DescribeStacks` on `stack/coa-dev-serve/*`; `bedrock-agentcore:GetAgentRuntime` |
| `scripts/destroy.sh`, the acceptance scripts | not derived here |

How this list was made: by reading every `aws` call and SDK client in `scripts/deploy.sh` and in everything it sources **or runs**: `scripts/preflight-deploy.sh`, `scripts/cn_deploy_config.py`, the libraries under `scripts/lib/`, the check scripts preflight starts as child processes (`check-teardown-pending.sh`, `check-vpc-limit.sh`, `check-tool-version.sh`, `check-java-version.sh`, `smithy-fingerprint.sh`, and `smithy-generate.sh` through `make generate`), and `infra/bin/app.ts`; `scripts/cn_deploy_blockers.py` and `scripts/cn_image_context_check.py` make no AWS call (they read `infra/cdk.out` and git).

**Measured in cn-northwest-1 (an existing deployment, `scripts/deploy.sh dev --phase 2` with no change to deploy):**

| Role | Result |
|---|---|
| without the CloudFormation reads | stopped after 2 s at `cn-deploy-config`, AccessDenied on a CloudFormation read |
| the policy without the network-stack and EC2 statements | exit 0, 16 stacks; but two warnings: "Could not check for a pending teardown" and "Network quota check incomplete". Lambda concurrency, service-linked role, bootstrap check as in the table; no permission on `/cdk-bootstrap/*` was needed |
| with the network-stack statement as well | exit 0, no AccessDenied line; "No teardown of coa-dev pending"; "Network quota check skipped: update reuses the VPC" |

**Not exercised by any run:** the statement `PreflightNetworkQuotasAndTeardown` (its calls are made only on a first deployment or with a teardown pending); a first deployment as a whole, including how stack-scoped `DescribeStacks` answers for a stack that does not exist yet (the scripts need "does not exist", not AccessDenied, to say "no teardown pending"); `--phase 1`; `cn_deploy_config.py --write`; `deploy-serve.sh`; whether Service Quotas answers in cn-northwest-1; any other prefix, environment or region.

**What the test does and does not see** (`tests/unit/test_cn_build_host_role_doc.py`). It walks the scripts from `deploy.sh` and fails on: a new `aws <service> <operation>` in a reached shell script; a new child script named as `scripts/…`; a CloudFormation read on a stack the policy does not name, a stack missing from the policy, or a stack resource widened to a pattern; another parameter or role; a policy action no call needs; a new SDK client in `infra/bin/app.ts`. It does **not** see (each shown by a mutation that left it green): a child script reached through a path without the literal `scripts/`; a new library sourced by a relative path; a call inside a line that starts with `ok`, `warn`, `err` or `echo`; `aws` run through a variable; in Python, a `subprocess` call that does not go through `_aws()`, or a boto3 client; an `aws` call in the Makefile's `generate` target; a new SDK client in a module under `infra/lib` used at synth. A change of that kind needs this section read again by a person.
