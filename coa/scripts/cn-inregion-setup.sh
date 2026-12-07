#!/usr/bin/env bash
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

# `make setup` on a host inside China, where the stock download sources are
# unreachable or too slow to use (docs/cn/interfaces/dev-setup.md §6):
#
#   services.gradle.org   the Gradle wrapper's distribution (about 5 KB/s)
#   pypi.org              what `uv sync` installs
#   registry.npmjs.org    what `pnpm install` installs
#
# This script changes no tracked file and leaves the tree as git has it:
#
#   1. checks the toolchain (Python 3.12, Java 17+, Node, uv, pnpm, git) and
#      says how to install what is missing from system packages and mirrors;
#   2. puts the Gradle distribution the wrapper asks for into the wrapper's
#      cache, from a mirror, after checking its SHA-256 against the value
#      pinned here - the tracked gradle-wrapper.properties is not edited;
#   3. runs `make setup` with a PyPI mirror for uv and pip and an npm mirror;
#   4. puts uv.lock back: uv rewrites every download address in the lock when
#      it is given another index, and five container
#      images have uv.lock in their build context, so a deploy from the
#      rewritten file would rename, rebuild and roll them for no change. It is
#      put back only if nothing it pins changed (every hash and version
#      compared; a mirror also drops the size and upload time of some files);
#      otherwise it is left and the script fails;
#   5. fails unless every tracked file that feeds a container image is what
#      git has (scripts/lib/image-inputs.sh, the check deploy.sh runs too);
#   6. gives other users read access to every file and directory of the tree.
#      pnpm and uv link the dependencies in from caches outside the tree, and a
#      link has the mode its cache file was written with: a cache filled once
#      under a umask such as 077 hands 0600 files to every later checkout, and
#      what is published from the tree carries them.
#
# It makes no AWS call. It prints, at the end, the SCL_IMAGE_* variables that
# point the image builds at mirrors; set them for scripts/deploy.sh.
#
# Usage:
#   scripts/cn-inregion-setup.sh              # all six steps
#   scripts/cn-inregion-setup.sh --check      # steps 1, 5 and 6 as checks; changes nothing
#   scripts/cn-inregion-setup.sh --seed-gradle-only
#
# Mirrors (each has a default; set the variable to use another):
#   SCL_SETUP_PYPI_MIRROR       https://pypi.tuna.tsinghua.edu.cn/simple
#   SCL_SETUP_NPM_REGISTRY      https://registry.npmmirror.com
#   SCL_SETUP_GRADLE_DIST_BASE  https://mirrors.cloud.tencent.com/gradle
#                               (the file is <base>/gradle-<version>-bin.zip)
#   GRADLE_USER_HOME            where the wrapper keeps its cache (default ~/.gradle)
#
# Exit status: 0 done and the tree is clean; 1 a step failed (the message says
# which); 2 usage error.
set -euo pipefail
# What this script puts into the tree is copied into images and Lambda packages
# with its modes, so it is written under 022 whatever the caller's umask is.
umask 022

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYPI_MIRROR="${SCL_SETUP_PYPI_MIRROR:-https://pypi.tuna.tsinghua.edu.cn/simple}"
NPM_REGISTRY="${SCL_SETUP_NPM_REGISTRY:-https://registry.npmmirror.com}"
GRADLE_DIST_BASE="${SCL_SETUP_GRADLE_DIST_BASE:-https://mirrors.cloud.tencent.com/gradle}"
GRADLE_HOME_DIR="${GRADLE_USER_HOME:-$HOME/.gradle}"
WRAPPER_PROPERTIES="${REPO_ROOT}/models/gradle/wrapper/gradle-wrapper.properties"

# SHA-256 of the Gradle distribution `$1`, from the pinned list next to this
# script; fails when the file has no entry. A mirror's copy must match it.
GRADLE_SHA256_LIST="${REPO_ROOT}/scripts/lib/gradle-distribution-sha256.txt"
gradle_distribution_sha256() {
  local sha file
  while read -r sha file; do
    case "$sha" in "" | \#*) continue ;; esac
    if [ "$file" = "$1" ]; then
      echo "$sha"
      return 0
    fi
  done <"$GRADLE_SHA256_LIST"
  return 1
}

MODE="all"
case "${1:-}" in
  "") ;;
  --check) MODE="check" ;;
  --seed-gradle-only) MODE="gradle" ;;
  -h | --help)
    sed -n '5,48p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0
    ;;
  *)
    echo "cn-inregion-setup: unknown argument '$1' (use --check, --seed-gradle-only or no argument)" >&2
    exit 2
    ;;
esac

say() { echo "cn-inregion-setup: $*"; }
fail() {
  echo "cn-inregion-setup: ERROR: $*" >&2
  exit 1
}

# shellcheck source=lib/image-inputs.sh source-path=SCRIPTDIR
source "${REPO_ROOT}/scripts/lib/image-inputs.sh"

# ── 1. Toolchain ─────────────────────────────────────────────────────────────
# mise fetches Python and pnpm from GitHub release assets, which do not arrive
# here; the setup scripts only need the tools on PATH, whoever installed them.
check_tools() {
  local missing=0 tool
  for tool in git python3.12 java node npm uv pnpm; do
    if command -v "$tool" >/dev/null 2>&1; then
      say "found $tool ($(command -v "$tool"))"
    else
      echo "cn-inregion-setup: missing: $tool" >&2
      missing=1
    fi
  done
  if [ "$missing" -ne 0 ]; then
    cat >&2 <<EOF
cn-inregion-setup: install what is missing without mise (Amazon Linux 2023 shown):
    sudo dnf install -y git python3.12 python3.12-pip java-17-amazon-corretto-devel
    # Node, the version .mise.toml pins, from the npm mirror's binary archive:
    curl -fsSL https://registry.npmmirror.com/-/binary/node/v<version>/node-v<version>-linux-x64.tar.xz | sudo tar -xJ -C /usr/local --strip-components=1
    python3.12 -m pip install --user -i ${PYPI_MIRROR} uv
    npm install -g --registry ${NPM_REGISTRY} pnpm@<the version .mise.toml pins>
EOF
    return 1
  fi
  return 0
}

# ── 2. Gradle distribution ───────────────────────────────────────────────────
# The wrapper looks for <GRADLE_USER_HOME>/wrapper/dists/<name>/<hash>/<file>,
# where <hash> is the MD5 of the distribution URL in base 36, and unpacks a
# file it finds there instead of downloading it.
seed_gradle_distribution() {
  local url file name hash dir expected actual tmp
  url="$(sed -n 's/^distributionUrl=//p' "$WRAPPER_PROPERTIES" | sed 's/\\:/:/g')"
  [ -n "$url" ] || fail "no distributionUrl in ${WRAPPER_PROPERTIES}"
  file="${url##*/}"
  name="${file%.zip}"
  expected="$(gradle_distribution_sha256 "$file")" \
    || fail "no pinned SHA-256 for ${file}: add its line to scripts/lib/gradle-distribution-sha256.txt (from ${url}.sha256, fetched where that host is reachable)"
  hash="$(python3 -c '
import hashlib, sys
number = int(hashlib.md5(sys.argv[1].encode()).hexdigest(), 16)
digits, text = "0123456789abcdefghijklmnopqrstuvwxyz", ""
while number:
    number, remainder = divmod(number, 36)
    text = digits[remainder] + text
print(text or "0")' "$url")"
  dir="${GRADLE_HOME_DIR}/wrapper/dists/${name}/${hash}"
  if [ -f "${dir}/${file}.ok" ]; then
    say "Gradle distribution already unpacked in ${dir}"
    return 0
  fi
  if [ -f "${dir}/${file}" ]; then
    actual="$(sha256sum "${dir}/${file}" | cut -d' ' -f1)"
    if [ "$actual" = "$expected" ]; then
      say "Gradle distribution already in ${dir} (SHA-256 matches)"
      return 0
    fi
    fail "${dir}/${file} is there but its SHA-256 is ${actual}, not the pinned ${expected}. Move it away and run again."
  fi
  mkdir -p "$dir"
  tmp="$(mktemp "${dir}/${file}.download.XXXXXX")"
  say "fetching ${GRADLE_DIST_BASE}/${file}"
  if ! curl -fsSL --retry 2 -o "$tmp" "${GRADLE_DIST_BASE}/${file}"; then
    mv "$tmp" "${tmp}.failed" 2>/dev/null || true
    fail "could not fetch ${GRADLE_DIST_BASE}/${file}. Set SCL_SETUP_GRADLE_DIST_BASE to a mirror that has <base>/${file}."
  fi
  actual="$(sha256sum "$tmp" | cut -d' ' -f1)"
  if [ "$actual" != "$expected" ]; then
    mv "$tmp" "${tmp}.rejected"
    fail "${GRADLE_DIST_BASE}/${file} has SHA-256 ${actual}, not the pinned ${expected}. It was not put in the wrapper's cache (kept as ${tmp}.rejected)."
  fi
  mv "$tmp" "${dir}/${file}"
  say "Gradle distribution verified (SHA-256 ${expected}) and placed in ${dir}"
}

# ── 5. The tree is what git has ──────────────────────────────────────────────
verify_tree() {
  local modified
  coa_check_image_inputs_with_policy "$REPO_ROOT" refuse || return 1
  modified="$(git -C "$REPO_ROOT" status --porcelain --untracked-files=no -- "${_COA_IMAGE_INPUT_PATHS[@]}" 2>/dev/null || true)"
  if [ -n "$modified" ]; then
    echo "cn-inregion-setup: ERROR: tracked files that feed the container images are modified (above)." >&2
    return 1
  fi
  say "every tracked file that feeds a container image is what git has"
}

# ── 6. Other users can read the tree ─────────────────────────────────────────
# An image build copies its context into a container whose user is not root, and
# a Lambda package records each file's mode (scripts/cn_image_context_check.py
# --modes, which deploy.sh runs after its synth and which stops the deploy).
# CDK stages what it finds in node_modules as it is, and those files are links
# into pnpm's store; uv links .venv from its cache the same way. The cache file
# behind a link is the same file, so opening the tree opens that cache entry too.
unreadable_in_tree() {
  find "$REPO_ROOT" -path "$REPO_ROOT/.git" -prune -o \
    \( -type f ! -perm -444 -o -type d ! -perm -555 \) -print
}

report_unreadable() {
  local count="$1" first="$2"
  echo "cn-inregion-setup: ERROR: other users cannot read ${count} file(s) or directories in ${REPO_ROOT}," >&2
  echo "    the first: $(stat -c '%A' "$first" 2>/dev/null) ${first#"$REPO_ROOT"/}" >&2
}

check_tree_modes() {
  local found count
  found="$(unreadable_in_tree)"
  if [ -z "$found" ]; then
    say "other users can read every file and directory in the tree"
    return 0
  fi
  count="$(printf '%s\n' "$found" | wc -l)"
  report_unreadable "$count" "$(printf '%s\n' "$found" | head -n 1)"
  echo "    They came from a checkout or a package cache (pnpm's store, uv's cache) written under a umask" >&2
  echo "    such as 077. Run this script without --check in this tree: it gives them read access." >&2
  return 1
}

open_tree_modes() {
  local found count left
  found="$(unreadable_in_tree)"
  if [ -z "$found" ]; then
    say "other users can read every file and directory in the tree"
    return 0
  fi
  count="$(printf '%s\n' "$found" | wc -l)"
  find "$REPO_ROOT" -path "$REPO_ROOT/.git" -prune -o \
    \( -type f ! -perm -444 -o -type d ! -perm -555 \) -exec chmod a+rX {} + 2>/dev/null || true
  left="$(unreadable_in_tree)"
  if [ -n "$left" ]; then
    report_unreadable "$(printf '%s\n' "$left" | wc -l)" "$(printf '%s\n' "$left" | head -n 1)"
    echo "    Their modes could not be changed (another user owns them). Nothing may be deployed from this tree." >&2
    return 1
  fi
  say "gave other users read access to ${count} file(s) and directories in the tree (the first: ${found%%$'\n'*})."
  say "A package cache on this host was filled under a umask such as 077; the cache files linked here are readable now."
}

if [ "$MODE" = "check" ]; then
  rc=0
  check_tools || rc=1
  verify_tree || rc=1
  check_tree_modes || rc=1
  exit "$rc"
fi
if [ "$MODE" = "gradle" ]; then
  seed_gradle_distribution
  exit 0
fi

check_tools || exit 1
git -C "$REPO_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1 \
  || fail "${REPO_ROOT} is not a git work tree: the script could not tell what the setup changed."
# Nothing of ours to lose, and nothing to mistake for a change the setup made.
before="$(git -C "$REPO_ROOT" status --porcelain --untracked-files=no -- "${_COA_IMAGE_INPUT_PATHS[@]}" pnpm-lock.yaml)"
[ -z "$before" ] || fail "tracked files that feed the images, or pnpm-lock.yaml, are already modified; commit or restore them first:
${before}"

seed_gradle_distribution

# ── 3. make setup, through the mirrors ───────────────────────────────────────
LOCK_COPY="$(mktemp "${TMPDIR:-/tmp}/coa-uv-lock.XXXXXX")"
cp "${REPO_ROOT}/uv.lock" "$LOCK_COPY"

# ── 4. uv.lock back, whatever make setup returned ────────────────────────────
# Put the committed lock back when the mirror changed its download addresses and
# nothing the lock pins: with the addresses blanked and the size and upload-time
# fields dropped (a mirror does not serve them for every file), the rewritten
# lock and the committed one must be the same, byte for byte - every hash and
# version the mirror resolved is then the pinned one. A lock that differs in anything else (a hash
# above all: the mirror served another file than the one pinned) is NOT put
# back: it is the only record of the difference. Also runs on an interrupt.
LOCK_SETTLED=false
settle_lock() {
  [ "$LOCK_SETTLED" = false ] || return 0
  LOCK_SETTLED=true
  if cmp -s "$LOCK_COPY" "${REPO_ROOT}/uv.lock"; then
    rm -f "$LOCK_COPY"
    return 0
  fi
  if coa_uv_lock_only_index_rewrite "$REPO_ROOT"; then
    cp "$LOCK_COPY" "${REPO_ROOT}/uv.lock"
    rm -f "$LOCK_COPY"
    say "uv.lock restored: the mirror had rewritten its download addresses and nothing that is pinned (every hash and version in it equals the committed lock's)"
    return 0
  fi
  echo "cn-inregion-setup: ERROR: uv.lock differs from the committed lock in more than download addresses" >&2
  echo "    (a hash, a version, or a package or file added or removed): the mirror resolved something else than what is pinned." >&2
  echo "    It is left as it is, and nothing installed from it should be trusted. Compare:" >&2
  echo "        git -C \"${REPO_ROOT}\" diff -- uv.lock        (the copy taken before the setup: ${LOCK_COPY})" >&2
  return 1
}
trap 'settle_lock || true' INT TERM

say "running make setup (PyPI ${PYPI_MIRROR}, npm ${NPM_REGISTRY})"
setup_rc=0
(
  cd "$REPO_ROOT"
  # SCL_SETUP_UV_LOCK_REWRITE=mirror: setup-dev.sh syncs with --locked, which a mirror cannot
  # satisfy (uv rewrites the lock's download addresses). Step 4 below is the check instead.
  UV_DEFAULT_INDEX="$PYPI_MIRROR" PIP_INDEX_URL="$PYPI_MIRROR" SCL_SETUP_UV_LOCK_REWRITE=mirror \
    npm_config_registry="$NPM_REGISTRY" make setup
) || setup_rc=$?

settle_lock || exit 1
trap - INT TERM
[ "$setup_rc" -eq 0 ] || fail "make setup failed (exit ${setup_rc}); see its output above."

verify_tree || exit 1
other="$(git -C "$REPO_ROOT" status --porcelain --untracked-files=no -- pnpm-lock.yaml)"
[ -z "$other" ] || fail "pnpm-lock.yaml was modified by the setup: restore it (git checkout -- pnpm-lock.yaml) and report this."
open_tree_modes || exit 1

cat <<EOF

cn-inregion-setup: done. For scripts/deploy.sh, set the package index its synth installs the
Lambda functions' dependencies from (it changes no asset hash and no file):

    export SCL_BUNDLING_PIP_INDEX_URL=${PYPI_MIRROR}
    export npm_config_registry=${NPM_REGISTRY}

To build the container images through mirrors as well, set
these for scripts/deploy.sh (docs/cn/interfaces/dev-setup.md §6 says what each is, and
that setting them gives the images new asset hashes: the first such deploy rolls them once):

    export SCL_IMAGE_PIP_INDEX_URL=${PYPI_MIRROR}
    export SCL_IMAGE_NGINX_IMAGE=<the JWKS proxy's base image from a registry reachable here, with its digest>
    export SCL_IMAGE_TORCH_INDEX_URL=<a PyTorch CPU wheel index>     # or SCL_IMAGE_TORCH_FIND_LINKS=<a flat page of wheels>
    export SCL_IMAGE_SPACY_MODEL_URL=<URL of the en_core_web_sm wheel>
    export SCL_IMAGE_ONTOP_BASE=<base of the Ontop release archives>
    export SCL_IMAGE_MAVEN_BASE=<a Maven Central mirror>
EOF
