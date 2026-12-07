#!/usr/bin/env bash
# The build host's toolchain, at the versions pinned in toolchain.env, from
# sources that answer inside the region. Run on the build host, as root.
#
#   install-toolchain.sh            install what is missing or at another version, then check
#   install-toolchain.sh --check    check only; changes nothing
#
# It installs: the system packages (git, Python 3.12, Java 17, Maven, docker, user-mode
# emulation for the arm64 images), Node from the npm mirror's binary archive after
# checking its SHA-256, uv, pnpm and the AWS CDK CLI. mise is not used: it fetches
# Python and pnpm from GitHub release assets, which do not arrive here.
#
# It makes no AWS call and never runs `cdk bootstrap`: the CDKToolkit stack is shared
# by everything that deploys with CDK in this account, and upgrading it is a separate,
# recorded action.
#
# After it passes, in a checkout of the release: coa/scripts/cn-inregion-setup.sh
# (the dependencies of COA, through the same mirrors).
#
# Exit status: 0 every tool is present at its pinned version; 1 something is missing,
# at another version, or a step failed (the message says which); 2 usage error.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PINS="${LPCOA_TOOLCHAIN_PINS:-${HERE}/toolchain.env}"
PREFIX=/usr/local

MODE=install
case "${1:-}" in
  "") ;;
  --check) MODE=check ;;
  -h | --help)
    sed -n '2,22p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0
    ;;
  *)
    echo "install-toolchain: unknown argument '$1' (use --check or no argument)" >&2
    exit 2
    ;;
esac

say() { echo "install-toolchain: $*"; }
fail() {
  echo "install-toolchain: ERROR: $*" >&2
  exit 1
}

[ -r "$PINS" ] || fail "cannot read the pins ${PINS}"
# shellcheck disable=SC1090,SC1091 # plain KEY=value lines; the path is chosen at run time
. "$PINS"
for pin in NODE_VERSION PNPM_VERSION UV_VERSION CDK_CLI_VERSION NODE_MIRROR NPM_REGISTRY PYPI_MIRROR DNF_PACKAGES QEMU_PACKAGES; do
  [ -n "${!pin:-}" ] || fail "${PINS} does not set ${pin}"
done

export PATH="${PREFIX}/bin:${PATH}"

# ── What is there ────────────────────────────────────────────────────────────
have_node() { node --version 2>/dev/null | sed 's/^v//'; }
have_pnpm() { pnpm --version 2>/dev/null | tail -n 1; }
have_uv() { uv --version 2>/dev/null | awk '{print $2}'; }
have_cdk() { cdk --version 2>/dev/null | head -n 1 | awk '{print $1}'; }

# An arm64 handler is registered with the kernel. Any name that starts with
# qemu-aarch64 counts, as in COA's preflight (the package registers
# "qemu-aarch64-static", `tonistiigi/binfmt` registers "qemu-aarch64").
BINFMT_DIR="${LPCOA_BINFMT_DIR:-/proc/sys/fs/binfmt_misc}"
arm64_emulation() {
  local entry
  for entry in "$BINFMT_DIR"/qemu-aarch64*; do
    if [ -e "$entry" ]; then
      echo "${entry##*/}"
      return 0
    fi
  done
  return 1
}

check_exact() { # <name> <have> <want>
  if [ "$2" = "$3" ]; then
    say "ok: $1 $2"
    return 0
  fi
  echo "install-toolchain: $1 is ${2:-not installed}, the pin is $3" >&2
  return 1
}

check_all() {
  local rc=0 tool
  check_exact node "$(have_node)" "$NODE_VERSION" || rc=1
  check_exact pnpm "$(have_pnpm)" "$PNPM_VERSION" || rc=1
  check_exact uv "$(have_uv)" "$UV_VERSION" || rc=1
  check_exact "aws-cdk" "$(have_cdk)" "$CDK_CLI_VERSION" || rc=1
  for tool in git make python3.12 java mvn docker aws curl; do
    if command -v "$tool" >/dev/null 2>&1; then
      say "ok: $tool ($(command -v "$tool"))"
    else
      echo "install-toolchain: missing: $tool" >&2
      rc=1
    fi
  done
  if java -version 2>&1 | grep -q 'version "17\.'; then
    say "ok: java 17"
  else
    echo "install-toolchain: java is not version 17" >&2
    rc=1
  fi
  if systemctl is-active --quiet docker; then
    say "ok: docker is running"
  else
    echo "install-toolchain: docker is not running" >&2
    rc=1
  fi
  local handler
  if handler="$(arm64_emulation)"; then
    say "ok: arm64 emulation is registered (${handler})"
  else
    echo "install-toolchain: arm64 emulation is not registered (no ${BINFMT_DIR}/qemu-aarch64*): the arm64 images cannot be built" >&2
    rc=1
  fi
  return "$rc"
}

if [ "$MODE" = check ]; then
  check_all
  exit $?
fi

# ── Install ──────────────────────────────────────────────────────────────────
[ "$(id -u)" -eq 0 ] || fail "run as root (sudo): it installs system packages and writes ${PREFIX}"
[ "$(uname -m)" = x86_64 ] || fail "this host is $(uname -m); the pins and the Node archive are for x86_64"
if ! grep -qs '^ID="amzn"' /etc/os-release || ! grep -qs '^VERSION_ID="2023"' /etc/os-release; then
  fail "this is not Amazon Linux 2023; the package names are for it"
fi

say "system packages: ${DNF_PACKAGES} ${QEMU_PACKAGES}"
# shellcheck disable=SC2086 # two lists of package names
dnf install -y ${DNF_PACKAGES} ${QEMU_PACKAGES}
systemctl enable --now docker
if ! arm64_emulation >/dev/null; then
  # the package's registrations are read by systemd-binfmt, at boot or on restart
  systemctl restart systemd-binfmt
fi

if [ "$(have_node)" != "$NODE_VERSION" ]; then
  [ -n "${NODE_SHA256:-}" ] || fail "NODE_SHA256 is empty in ${PINS}: the Node archive would be unpacked as root without a check. Take the value for node-v${NODE_VERSION}-linux-x64.tar.xz from nodejs.org's SHASUMS256.txt for v${NODE_VERSION} and commit it"
  archive="node-v${NODE_VERSION}-linux-x64.tar.xz"
  work="$(mktemp -d)"
  trap 'rm -rf "$work"' EXIT
  say "fetching ${NODE_MIRROR}/v${NODE_VERSION}/${archive}"
  curl -fsSL --retry 2 -o "${work}/${archive}" "${NODE_MIRROR}/v${NODE_VERSION}/${archive}" \
    || fail "could not fetch ${archive} from ${NODE_MIRROR}"
  actual="$(sha256sum "${work}/${archive}" | cut -d' ' -f1)"
  [ "$actual" = "$NODE_SHA256" ] \
    || fail "${archive} has SHA-256 ${actual}, not the pinned ${NODE_SHA256}; it was not unpacked"
  tar -xJ -C "$PREFIX" --strip-components=1 -f "${work}/${archive}"
  say "Node ${NODE_VERSION} unpacked into ${PREFIX} (SHA-256 verified)"
fi

if [ "$(have_uv)" != "$UV_VERSION" ]; then
  python3.12 -m pip install --quiet --prefix "$PREFIX" -i "$PYPI_MIRROR" "uv==${UV_VERSION}"
fi
if [ "$(have_pnpm)" != "$PNPM_VERSION" ]; then
  npm install --global --no-audit --no-fund --registry "$NPM_REGISTRY" "pnpm@${PNPM_VERSION}"
fi
if [ "$(have_cdk)" != "$CDK_CLI_VERSION" ]; then
  npm install --global --no-audit --no-fund --registry "$NPM_REGISTRY" "aws-cdk@${CDK_CLI_VERSION}"
fi

# Sessions and commands sent through Systems Manager do not all have these on PATH:
# the toolchain, and ~/.local/bin, where COA's setup installs pre-commit with
# `uv tool install` and then calls it (`make setup` stops with "pre-commit: command
# not found" without it).
# shellcheck disable=SC2016 # $PATH and $HOME are for the shell that reads the file
printf 'export PATH="%s/bin:$HOME/.local/bin:$PATH"\n' "$PREFIX" >/etc/profile.d/lpcoa-toolchain.sh

check_all || fail "the toolchain is not complete (above)"
say "done. Next, in a checkout of the release: coa/scripts/cn-inregion-setup.sh"
