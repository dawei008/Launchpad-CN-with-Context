#!/usr/bin/env bash
# Bring one commit of the repository to the build host and check it out clean.
# Run on the build host, as root.
#
#   fetch-bundle.sh --commit <full commit id>
#
# The host does not reach GitHub. The code arrives as a git bundle that
# `buildhost.py send-bundle` put into the environment's own artifact bucket:
#
#   s3://<bucket>/bundles/<commit>.bundle          the bundle
#   s3://<bucket>/bundles/<commit>.bundle.sha256   its SHA-256, as sha256sum prints it
#
# Steps, each checked by itself (a failed step stops the script; nothing here is an
# `a && b && c` chain, which under `set -e` goes on after a failure in the middle):
#
#   1. copy the bundle and its checksum from the bucket, and compare;
#   2. `git bundle verify` in the host's repository (/opt/lpcoa/repo.git): a bundle
#      that is not the whole history (made by hand from a range of commits) is
#      refused here when the host lacks what it builds on;
#   3. fetch it; every tag or branch it carries must be at the commit asked for;
#   4. check the commit out into /opt/lpcoa/src/<commit>, a directory of its own
#      that nothing else is built or tested in;
#   5. the checkout's HEAD must be the commit, `git status` must be empty, and
#      every tracked file must be readable by other users (below).
#
# A checkout that already exists is checked the same way and never changed: if it
# is not clean, or not readable, the script fails and says so. Deploy from the directory it prints,
# with SCL_EXPECT_COMMIT set to the same commit (coa/scripts/deploy.sh checks again).
#
# Which bucket: /etc/lpcoa/buildhost.env, written when the host was created. There
# is no default and no other bucket is read.
#
# Exit status: 0 the checkout is at the commit, clean and readable (its path is the last line
# of the output); 1 a step failed; 2 usage error.
set -euo pipefail
# The checkout is read by others than root: an image build copies it into a
# container whose user is not root, and Lambda packages carry the modes found
# here. So it is made under 022 whatever the caller's umask is (a job started
# under 077 produces a checkout of 0600 files), and step 5 checks it.
umask 022

HOST_ENV="${LPCOA_HOST_ENV:-/etc/lpcoa/buildhost.env}"
ROOT="${LPCOA_ROOT:-/opt/lpcoa}"

say() { echo "fetch-bundle: $*"; }
fail() {
  echo "fetch-bundle: ERROR: $*" >&2
  exit 1
}
usage() {
  echo "usage: fetch-bundle.sh --commit <full commit id, 40 lower-case hex digits>" >&2
  exit 2
}

COMMIT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --commit)
      [ $# -ge 2 ] || usage
      COMMIT="$2"
      shift 2
      ;;
    -h | --help)
      sed -n '2,33p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *) usage ;;
  esac
done
# A full commit id and nothing else: a branch or tag name can move.
[[ "$COMMIT" =~ ^[0-9a-f]{40}$ ]] || usage

[ -r "$HOST_ENV" ] || fail "cannot read ${HOST_ENV}: this is not a build host created from buildhost.yaml"
# shellcheck disable=SC1090 # written by the stack's first-boot script
. "$HOST_ENV"
[ -n "${LPCOA_ARTIFACT_BUCKET:-}" ] || fail "${HOST_ENV} does not name the artifact bucket"
[ -n "${LPCOA_REGION:-}" ] || fail "${HOST_ENV} does not name the region"

REPO="${ROOT}/repo.git"
CHECKOUT="${ROOT}/src/${COMMIT}"
SOURCE="s3://${LPCOA_ARTIFACT_BUCKET}/bundles/${COMMIT}.bundle"

# HEAD is the commit and nothing is changed or untracked, in every directory.
verify_checkout() {
  local head changes unreadable
  head="$(git -C "$CHECKOUT" rev-parse --verify 'HEAD^{commit}')" \
    || fail "${CHECKOUT} has no commit checked out"
  [ "$head" = "$COMMIT" ] || fail "${CHECKOUT} is at ${head}, not at ${COMMIT}"
  changes="$(git -C "$CHECKOUT" status --porcelain=v1 --untracked-files=all)" \
    || fail "the state of ${CHECKOUT} cannot be read"
  if [ -n "$changes" ]; then
    echo "$changes" | head -n 10 >&2
    fail "${CHECKOUT} is not clean (above). Do not deploy from it; move it away and run this again for a fresh checkout"
  fi
  unreadable="$(unreadable_paths)" || fail "the file modes of ${CHECKOUT} cannot be read"
  if [ -n "$unreadable" ]; then
    echo "$unreadable" | head -n 10 >&2
    fail "$(echo "$unreadable" | wc -l) tracked path(s) of ${CHECKOUT} cannot be read by other users (the first are above):" \
      "it was checked out under a umask such as 077. Images built from it fail or cannot read their code, and" \
      "Lambda packages built from it are published with unreadable files. Do not deploy from it; move it away" \
      "and run this again for a fresh checkout"
  fi
}

# Tracked files other users cannot read, and the checkout's directories other users
# cannot enter, as `ls -l` mode and path. Tracked files only: what a build leaves behind
# later (dependencies, synth output) is not this script's to judge.
unreadable_paths() {
  (
    cd "$CHECKOUT"
    git ls-files -z | xargs -0 -r stat -c '%A %n' -- | awk '$1 !~ /^(l|.......r)/'
    { printf '.\0'; git ls-tree -r -d -z --name-only HEAD; } | xargs -0 -r stat -c '%A %n' -- | awk '$1 !~ /^.......r.x/'
  )
}

if [ -e "$CHECKOUT" ]; then
  verify_checkout
  say "the checkout already exists, is at ${COMMIT} and is clean"
  echo "$CHECKOUT"
  exit 0
fi

# ── 1. The bundle, and that it is the file that was sent ─────────────────────
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
BUNDLE="${WORK}/${COMMIT}.bundle"
say "copying ${SOURCE}"
aws s3 cp --only-show-errors --region "$LPCOA_REGION" "$SOURCE" "$BUNDLE" \
  || fail "could not copy ${SOURCE} (was it sent? buildhost.py send-bundle)"
aws s3 cp --only-show-errors --region "$LPCOA_REGION" "${SOURCE}.sha256" "${BUNDLE}.sha256" \
  || fail "could not copy ${SOURCE}.sha256"
expected="$(awk 'NR == 1 {print $1}' "${BUNDLE}.sha256")"
actual="$(sha256sum "$BUNDLE" | cut -d' ' -f1)"
[ -n "$expected" ] || fail "${SOURCE}.sha256 is empty"
[ "$actual" = "$expected" ] || fail "the bundle has SHA-256 ${actual}, the checksum sent with it says ${expected}"

# ── 2. The bundle is complete for this host ──────────────────────────────────
if [ ! -d "$REPO" ]; then
  install -d -m 0755 "$ROOT"
  git init --quiet --bare "$REPO"
fi
git -C "$REPO" bundle verify --quiet "$BUNDLE" \
  || fail "the bundle does not verify here: it builds on a commit this host does not have. send-bundle sends the whole history; send it again"

# ── 3. Fetch it, and it offers the commit asked for and nothing else ─────────
git -C "$REPO" fetch --quiet --no-tags "$BUNDLE" "+refs/*:refs/bundles/${COMMIT}/*" \
  || fail "could not fetch from the bundle"
refs="$(git -C "$REPO" for-each-ref --format='%(refname)' "refs/bundles/${COMMIT}/")"
[ -n "$refs" ] || fail "the bundle carried no tag or branch"
while read -r ref; do
  # a tag is followed to the commit it names
  at="$(git -C "$REPO" rev-parse --verify --quiet "${ref}^{commit}")" || at="(not a commit)"
  if [ "$at" != "$COMMIT" ]; then
    while read -r stale; do git -C "$REPO" update-ref -d "$stale"; done <<<"$refs"
    fail "the bundle's ${ref#"refs/bundles/${COMMIT}/"} is at ${at}, not at ${COMMIT}; nothing was checked out"
  fi
done <<<"$refs"

# ── 4. A checkout of its own ─────────────────────────────────────────────────
install -d -m 0755 "${ROOT}/src"
git -C "$REPO" worktree add --quiet --detach "$CHECKOUT" "$COMMIT" \
  || fail "could not check ${COMMIT} out into ${CHECKOUT}"

# ── 5. It is that commit, and clean ──────────────────────────────────────────
verify_checkout
say "checked out ${COMMIT}, clean"
echo "$CHECKOUT"
