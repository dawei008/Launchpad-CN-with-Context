#!/usr/bin/env sh
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

set -eu

echo "=== SCL Dev Environment Setup ==="

# Check UV
if ! command -v uv >/dev/null 2>&1; then
    echo "Installing UV..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
else
    echo "✓ UV $(uv --version) found"
fi

# Check pnpm (installs the version .mise.toml pins when it is missing)
"$(dirname "$0")/install-pnpm.sh"

# Check Java (17 or newer; see check-java-version.sh)
if JAVA_CHECK="$("$(dirname "$0")/check-java-version.sh")"; then
    echo "✓ $JAVA_CHECK"
else
    echo "⚠ $JAVA_CHECK"
fi

# Check Gradle
if command -v gradle >/dev/null 2>&1; then
    echo "✓ Gradle found"
else
    echo "⚠ Gradle not found — required for Smithy code generation"
    echo "  Install via: brew install gradle  (macOS)"
fi

# Unset VIRTUAL_ENV to avoid interference from other activated environments
unset VIRTUAL_ENV

# Sync UV workspace (Python).
# --locked: install exactly what uv.lock pins, and stop when the lock no longer matches the
# pyproject files instead of rewriting it quietly (the rule --frozen-lockfile is for pnpm
# below). After changing a dependency, run `uv lock` yourself and commit the result.
# One caller must let uv write the lock: scripts/cn-inregion-setup.sh installs through a
# PyPI mirror, and given another index uv rewrites every download address in the lock.
# That script compares everything the lock pins with the committed lock afterwards and
# puts the file back; it says so with SCL_SETUP_UV_LOCK_REWRITE=mirror. Nothing else sets it.
echo ""
echo "Syncing UV workspace..."
if [ "${SCL_SETUP_UV_LOCK_REWRITE:-}" = "mirror" ]; then
    uv sync --all-packages
else
    uv sync --all-packages --locked
fi

# Install Node dependencies via pnpm (TS packages: infra, mcp-proxy, ts-shared).
# --frozen-lockfile: install exactly what pnpm-lock.yaml pins and never rewrite it.
# A plain install rewrites it on the public repo (it lists workspace packages the
# mirror leaves out), and the next `git pull` then fails on local changes. After
# changing a package.json, run a plain `pnpm install` yourself.
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
echo ""
echo "Installing Node dependencies..."
cd "$REPO_ROOT" && pnpm install --frozen-lockfile

echo ""
echo "=== Setup complete! ==="
echo "Run 'make test' to run the unit tests."
echo "To deploy, see docs/cn/interfaces/dev-setup.md."
