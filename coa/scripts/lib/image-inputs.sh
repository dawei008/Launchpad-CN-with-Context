# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0
# shellcheck shell=bash

# Tracked files that feed the container image assets, and a check that they are
# what git has.
#
# An image asset is named by a hash of its build context. A tracked file of a
# context that differs from the committed one therefore gives the image another
# name: the next deploy builds it again and rolls the service, even though no
# one meant to change the image. For example, `uv sync` with a package mirror
# rewrites every download address in uv.lock (the checksums stay), and five
# images have uv.lock in their context.
#
# Sourced, not run. coa_check_image_contexts needs scripts/lib/deployment-switches.sh
# sourced first.

# Paths, relative to the repository root, whose tracked files are part of an
# image's build context (.dockerignore, packages/vkg, entry, idp).
_COA_IMAGE_INPUT_PATHS=(
  uv.lock .dockerignore
  scripts/uv_lock_constraints.py scripts/image_import_check.py scripts/pip_sbom_check.py
  libs/common packages/context-manager packages/mcp-server packages/sources
  packages/ontology-engine packages/vkg
  entry idp
)

# Reduce a uv.lock read on standard input to what it pins: blank the value of
# every `registry = "…"` and `url = "…"`, and drop the two fields that describe
# a file without pinning it, `, size = <n>` and `, upload-time = "…"`. The hash
# and the version stay. A mirror does not serve size and upload time for every
# file (measured against the default mirror: nine of 2,369 file lines lose
# both), so a lock it rewrote lacks them there; the hash on the same line is
# what uv verifies a download against, and a file of another size cannot have it.
_coa_lock_pins() {
  sed -E 's/((registry|url) = )"[^"]*"/\1""/g; s/, size = [0-9]+//g; s/, upload-time = "[^"]*"//g'
}

# coa_uv_lock_only_index_rewrite <repo root> — success when uv.lock differs from
# the committed one in download addresses (and, with them, in the size and
# upload-time fields) and in NOTHING else: reduced by _coa_lock_pins, the two
# files are the same, byte for byte. That is what a package mirror does to the
# lock. A hash or a version that differs - also on a line whose address differs
# too - or a package or file added or removed is a real change of the lock, and
# this returns 1.
coa_uv_lock_only_index_rewrite() {
  local root="$1" committed current
  git -C "$root" diff --quiet HEAD -- uv.lock 2>/dev/null && return 1
  # HEAD:./uv.lock, not HEAD:uv.lock: the tree may be a subdirectory of its repository
  # (a path without "./" is taken from the repository's root, where there is no uv.lock).
  committed="$(git -C "$root" show HEAD:./uv.lock 2>/dev/null | _coa_lock_pins)" || return 1
  [ -n "$committed" ] || return 1
  current="$(_coa_lock_pins <"$root/uv.lock")" || return 1
  [ "$committed" = "$current" ]
}

# coa_check_image_inputs <repo root>
#
# What a deploy script does about tracked image inputs that differ from the
# committed ones. Needs scripts/lib/deployment-switches.sh sourced first.
#
# uv.lock rewritten by a package mirror (only download addresses differ):
# returns 1 after saying why and how to restore it (coa_rewritten_lock_policy;
# SCL_ALLOW_MODIFIED_IMAGE_INPUTS=true makes it a warning). Any other modified
# tracked file among the image inputs is a warning: a deployment of local
# changes is a normal thing to do, but it should not happen unnoticed. Outside
# a git work tree nothing can be compared, and nothing is said.
coa_check_image_inputs() {
  local policy
  policy="$(coa_rewritten_lock_policy)" || return 1
  coa_check_image_inputs_with_policy "$1" "$policy"
}

# coa_check_image_inputs_with_policy <repo root> refuse|warn — the same, with
# the policy for a rewritten lock given by the caller.
coa_check_image_inputs_with_policy() {
  local root="$1" policy="$2" modified
  command -v git >/dev/null 2>&1 || return 0
  git -C "$root" rev-parse --is-inside-work-tree >/dev/null 2>&1 || return 0
  modified="$(git -C "$root" status --porcelain --untracked-files=no -- "${_COA_IMAGE_INPUT_PATHS[@]}" 2>/dev/null || true)"
  [ -n "$modified" ] || return 0

  if coa_uv_lock_only_index_rewrite "$root"; then
    if [ "$policy" = "refuse" ]; then
      echo "ERROR: uv.lock differs from the committed file only in download addresses: a package" >&2
      echo "       mirror (UV_DEFAULT_INDEX / UV_INDEX_URL) rewrote it. Deploying like this gives every" >&2
      echo "       image with uv.lock in its build context a new asset hash, so those images would be" >&2
      echo "       rebuilt and their services rolled for no change. Restore it and deploy again:" >&2
      echo "           git -C \"$root\" checkout -- uv.lock" >&2
      echo "       (scripts/cn-inregion-setup.sh runs the setup with a mirror and restores the lock.)" >&2
      echo "       To deploy with the rewritten lock on purpose: SCL_ALLOW_MODIFIED_IMAGE_INPUTS=true." >&2
      return 1
    fi
    echo "WARNING: uv.lock was rewritten by a package mirror (only download addresses differ);" \
      "deploying anyway. Every image with uv.lock in its build context gets a new asset hash and" \
      "is rebuilt and rolled. Restore it with: git -C \"$root\" checkout -- uv.lock" >&2
  fi

  echo "WARNING: tracked files that feed the container images differ from the committed ones." >&2
  echo "         The images they belong to get a new asset hash and are rebuilt and rolled:" >&2
  printf '%s\n' "$modified" | sed 's/^/           /' >&2
  return 0
}

# coa_check_image_contexts <repo root> <cdk.out>
#
# After a synth: are there files in the images' build contexts, or in a Lambda
# function's plain code directory, that git does not track? They are not caught above (they are untracked or ignored), and each
# context's own ignore rules decide whether they count, so the staged contexts
# of the synth output are what is looked at (scripts/cn_image_context_check.py).
#
# With the policy `refuse` (coa_image_context_leftovers_policy: the default)
# returns 1 after naming the files and the remedy; with `warn` it says the
# same and returns 0. A check that could not run is treated
# as a finding: refused or warned about, never passed over in silence.
coa_check_image_contexts() {
  local root="$1" cdk_out="$2" policy rc=0
  policy="$(coa_image_context_leftovers_policy)" || return 1
  python3 "$root/scripts/cn_image_context_check.py" "$cdk_out" --repo "$root" || rc=$?
  [ "$rc" -ne 0 ] || return 0
  if [ "$rc" -ne 1 ]; then
    echo "The build contexts of images and Lambda code could not be checked for untracked files (exit $rc, above)." >&2
  else
    echo "Remove them and run again. They are test output or other leftovers; \`git status --ignored\` shows them," >&2
    echo "    git -C \"$root\" clean -X -n -- libs packages entry idp infra/lambda infra/lib/lambdas    # what would be removed (ignored files only)" >&2
    echo "    git -C \"$root\" clean -X -f -- libs packages entry idp infra/lambda infra/lib/lambdas    # remove them" >&2
    echo "or deploy from a fresh checkout of the same commit." >&2
  fi
  if [ "$policy" = "refuse" ]; then
    echo "ERROR: Refusing to deploy. To deploy anyway and accept that the images are rebuilt and rolled:" \
      "SCL_IMAGE_CONTEXT_LEFTOVERS=warn." >&2
    return 1
  fi
  echo "WARNING: deploying anyway (SCL_IMAGE_CONTEXT_LEFTOVERS=refuse makes this an error)." >&2
  return 0
}

# coa_check_asset_modes <repo root> <cdk.out>
#
# After a synth, before any image is built or any package published: can other
# users read every file of the images' build contexts and of the Lambda packages
# (scripts/cn_image_context_check.py --modes)? A checkout or a synth output made under a
# umask such as 077 holds 0600 files, and so does a tree whose dependencies were linked
# from a package cache filled under one; an image built from them cannot read its
# code as a non-root user and a Lambda function fails at its first import, after
# the deployment succeeded. The asset names do not change with the modes, so a
# package published that way is never replaced by a later, good one.
#
# Returns 1 after naming the files and the remedy. There is no switch to deploy
# anyway, and a check that could not run is refused like a finding.
coa_check_asset_modes() {
  local root="$1" cdk_out="$2" rc=0
  python3 "$root/scripts/cn_image_context_check.py" "$cdk_out" --modes || rc=$?
  [ "$rc" -ne 0 ] || return 0
  if [ "$rc" -ne 1 ]; then
    echo "The file modes of the image build contexts and Lambda packages could not be checked (exit $rc, above)." >&2
  else
    echo "Run scripts/cn-inregion-setup.sh in this tree: it gives other users read access to everything in it, this" >&2
    echo "infra/cdk.out and the package cache files linked into node_modules and .venv included. A fresh checkout" >&2
    echo "alone does not help while a package cache on the host (pnpm's store, uv's cache) holds the 0600 files." >&2
    echo "If an earlier run from this tree got as far as publishing, the asset bucket already holds packages under" >&2
    echo "these names and they will be reused. Find and remove them first:" >&2
    echo "    python3 \"$root/scripts/cn_image_context_check.py\" \"$cdk_out\" --modes --keys    # the object key of each package" >&2
    echo "    python3 \"$root/scripts/cn_image_context_check.py\" --zip <downloaded package>...    # is a published one affected" >&2
  fi
  echo "ERROR: Refusing to deploy: nothing was built or published." >&2
  return 1
}
