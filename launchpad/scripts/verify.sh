#!/usr/bin/env bash
# Canonical verify gate for AgentCore Launchpad.
# Each section runs only if its directory exists; any failure exits non-zero.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FAIL=0

section() { printf '\n════ %s ════\n' "$1"; }
result() {
  if [ "$1" -eq 0 ]; then printf '── %s: OK\n' "$2"; else printf '── %s: FAIL (exit %s)\n' "$2" "$1"; FAIL=1; fi
}

# Every pytest step goes through the queue script when HEAVY_RUN names one (a machine several
# worktrees share: it runs the command under a memory cap) and runs directly when it does not:
# `$VIA` waits for a slot (a whole suite), `$VIA --now` does not (a few files, a small
# directory). See tools/check/via-heavy-run.sh.
VIA="$ROOT/../tools/check/via-heavy-run.sh"

# Policy engine (Rust, policy-engine/):
# its own tests, then a release build so the backend's engine-service tests
# (tests/policy_principal/test_engine_*.py, skipped without the binary) run against it.
# `--locked` = the committed Cargo.lock only; SKIPPED with a notice where cargo is absent.
if [ -f "$ROOT/policy-engine/Cargo.toml" ]; then
  section "policy-engine · cargo test + release build"
  if ! command -v cargo >/dev/null 2>&1; then
    printf '── policy-engine: SKIPPED (cargo not on PATH — engine tests and the backend engine-service tests do not run)\n'
  else
    (cd "$ROOT/policy-engine" && cargo test --locked -q && cargo build --locked --release -q)
    result $? "policy-engine"
  fi
fi

if [ -d "$ROOT/backend" ]; then
  section "backend · ruff"
  (cd "$ROOT/backend" && uv run ruff check .); result $? "ruff"

  section "backend · pytest"
  # -n auto fans the ~2.8k hermetic tests across every core (6.4 min -> ~1 min).
  # The tests are process-safe: conftest.py redirects the ledger to a per-process
  # temp SQLite file before any app import. Kept out of addopts so a single
  # `uv run pytest tests/foo.py::bar` stays serial.
  (cd "$ROOT/backend" && "$VIA" uv run pytest -q -n auto); result $? "pytest"

  section "CN distribution · deployment scripts"
  (
    cd "$ROOT/backend" &&
    uv run ruff check ../scripts/deploy_cn.py \
      ../scripts/deploy_cn_host_state.py ../scripts/host_stack_update.py \
      ../scripts/host_interceptor_network.py \
      ../scripts/role_boundary.py ../scripts/stack_template.py \
      ../scripts/verify_deployment_host.py \
      ../samples/api-client &&
    bash -n ../scripts/install_policy_host.sh
  ); result $? "CN distribution"

  # The refusal lists (scripts/env_guard.py) and every entry point that must not default to
  # an environment: the bash copies of the lists, the base image mirror, the host
  # installer, the Makefile's eval targets and the e2e smoke script. Hermetic (fake aws /
  # docker / curl on PATH, `make -n`).
  section "scripts · environment guards"
  (
    cd "$ROOT/backend" &&
    uv run ruff check ../scripts/env_guard.py ../scripts/bootstrap.py ../scripts/teardown.py \
      ../scripts/delete_console_nlb.py \
      ../scripts/tests/test_env_guard.py ../scripts/tests/test_entry_defaults.py \
      ../scripts/tests/test_host_script_guards.py ../scripts/tests/test_delete_console_nlb.py &&
    bash -n ../scripts/mirror_base_images.sh &&
    "$VIA" --now uv run pytest -q -p no:cacheprovider ../scripts/tests/test_env_guard.py \
      ../scripts/tests/test_entry_defaults.py ../scripts/tests/test_host_script_guards.py \
      ../scripts/tests/test_delete_console_nlb.py
  ); result $? "environment guards"
fi

if [ -d "$ROOT/infra" ]; then
  section "infra · ruff"
  (cd "$ROOT/infra" && uv run ruff check .); result $? "infra ruff"

  section "infra · pytest"
  (cd "$ROOT/infra" && "$VIA" --now uv run pytest -q); result $? "infra pytest"
fi

# The chat channel's process is a project of its own (its dependencies never enter the
# back end's environment).
if [ -d "$ROOT/channels/feishu" ]; then
  section "channels/feishu · ruff"
  (cd "$ROOT/channels/feishu" && uv run ruff check .); result $? "feishu channel ruff"

  section "channels/feishu · pytest"
  (cd "$ROOT/channels/feishu" && "$VIA" --now uv run pytest -q); result $? "feishu channel pytest"
fi

# A template-grammar error (`Fn::Equals` against a bare number) reaches
# CloudFormation unless something local catches it — the static YAML tests parse the
# template, they do not validate it. cfn-lint runs from uv's tool cache, so after its
# first use it needs no network; when `uvx` is missing or cfn-lint cannot be fetched
# (offline before that first use) the step is SKIPPED with a notice rather than
# failing the gate — only real lint findings fail it.
if [ -f "$ROOT/infra/ec2/launchpad-cn-ec2.yaml" ]; then
  section "infra · cfn-lint"
  if ! command -v uvx >/dev/null 2>&1; then
    printf '── cfn-lint: SKIPPED (uvx not on PATH — install uv to lint infra/ec2/*.yaml)\n'
  elif ! uvx cfn-lint --version >/dev/null 2>&1; then
    printf '── cfn-lint: SKIPPED (uvx could not provide cfn-lint — run `uvx cfn-lint --version` once with network)\n'
  else
    uvx cfn-lint "$ROOT"/infra/ec2/*.yaml; result $? "cfn-lint"
  fi
fi

if [ -f "$ROOT/start.py" ] && [ -f "$ROOT/stop.sh" ]; then
  section "local lifecycle · syntax"
  (
    cd "$ROOT/backend" &&
    uv run ruff check ../start.py &&
    python3 -m py_compile ../start.py &&
    bash -n ../stop.sh
  ); result $? "local lifecycle"
fi

if [ -d "$ROOT/frontend" ]; then
  section "frontend · eslint"
  (cd "$ROOT/frontend" && npm run --silent lint); result $? "eslint"

  section "frontend · tsc"
  (cd "$ROOT/frontend" && npx tsc --noEmit); result $? "tsc"

  section "frontend · vitest"
  (cd "$ROOT/frontend" && npm run --silent test); result $? "vitest"

  section "frontend · vite build"
  (cd "$ROOT/frontend" && npm run --silent build); result $? "vite build"
fi

# The combination suites' pairwise generator and wizard option tables are pure TS
# with node:test unit tests (tests/e2e/cn/combinations/*.unit.test.ts). Node strips the types
# in place from 22.6 on; an older runtime SKIPs with a notice (same convention as cfn-lint)
# rather than failing the gate — only a failing test does.
if ls "$ROOT"/tests/e2e/cn/combinations/*.unit.test.ts >/dev/null 2>&1; then
  section "e2e · combination generators (node --test)"
  if node -e 'const [a,b]=process.versions.node.split(".").map(Number); process.exit(a>22||(a===22&&b>=6)?0:1)'; then
    (cd "$ROOT/tests/e2e" && node --no-warnings --test cn/combinations/*.unit.test.ts cn/target.unit.test.ts cn/language.unit.test.ts); result $? "combination generators"
  else
    printf '── combination generators: SKIPPED (node %s < 22.6 cannot strip types; run with a newer node)\n' "$(node --version)"
  fi
fi
# The aws-cn trace hook for TypeScript agents against every supported ADOT Node
# version (lockfile-pinned npm aliases): an ADOT release that moves an internal the hook needs
# must fail loudly here. node_modules is installed from the lockfile (`npm ci`) when missing or
# stale (npm's own node_modules/.package-lock.json differs from package-lock.json); an install
# that fails is one clear FAIL line, never a confusing test error.
if [ -f "$ROOT/backend/app/deployer/adot_cn/test/hook.test.cjs" ]; then
  section "deploy · ADOT Node aws-cn hook matrix (node --test)"
  ADOT_CN="$ROOT/backend/app/deployer/adot_cn"
  if ! node -e '
    const fs = require("fs"); const [lock, installed] = process.argv.slice(1);
    if (!fs.existsSync(installed)) process.exit(1);
    const pkgs = (f) => { const p = { ...JSON.parse(fs.readFileSync(f)).packages }; delete p[""];
      return JSON.stringify(Object.keys(p).sort().map((k) => [k, p[k].version, p[k].integrity])); };
    process.exit(pkgs(lock) === pkgs(installed) ? 0 : 1);
  ' "$ADOT_CN/package-lock.json" "$ADOT_CN/node_modules/.package-lock.json"; then
    printf '── adot-cn hook matrix: node_modules missing or stale — npm ci from the lockfile\n'
    if ! (cd "$ADOT_CN" && npm ci --no-audit --no-fund --silent >/dev/null 2>&1); then
      printf '── adot-cn hook matrix: FAIL (npm ci failed in backend/app/deployer/adot_cn — check the npm registry / network, then rerun)\n'
      FAIL=1
    fi
  fi
  if [ -f "$ADOT_CN/node_modules/.package-lock.json" ]; then
    (cd "$ADOT_CN" && node --test test/hook.test.cjs); result $? "adot-cn hook matrix"
  fi
fi

if [ -f "$ROOT/scripts/i18n_check.py" ] && [ -d "$ROOT/frontend/src/locales" ]; then
  section "i18n · key parity"
  python3 "$ROOT/scripts/i18n_check.py"; result $? "i18n_check"

  section "i18n · zh-CN full-width punctuation"
  python3 "$ROOT/scripts/i18n_zh_punct.py" --check; result $? "i18n_zh_punct"
fi

if [ -f "$ROOT/scripts/cn_lint.sh" ]; then
  section "cn · partition lint"
  bash "$ROOT/scripts/cn_lint.sh"; result $? "cn_lint"
fi

# Region boundary: no AWS call leaves the China partition;
# every non-China region literal in shipped code fails unless marked.
if [ -f "$ROOT/scripts/region_boundary_check.py" ]; then
  section "cn · region boundary"
  python3 "$ROOT/scripts/region_boundary_check.py" | grep -v '^   allowed' ; result ${PIPESTATUS[0]} "region_boundary"
fi

# The BYOC samples mirror the templates' model-credential helper block;
# their hermetic tests (fake bedrock_agentcore/boto3) + py_compile live outside
# backend/tests because samples/ is not a package of the backend.
if [ -f "$ROOT/samples/byoc/check.sh" ]; then
  section "cn · BYOC sample self-check"
  PYTHON="uv run --directory $ROOT/backend python" bash "$ROOT/samples/byoc/check.sh"; result $? "byoc_samples_check"
fi

# The vendored Harness template keeps every anchor the renderer grafts on
# (docs/cn/interfaces/harness-template.md) and renders+compiles for a representative spec.
if [ -f "$ROOT/backend/app/templates/harness_runtime/main.py.tmpl" ]; then
  section "cn · harness template self-check"
  (cd "$ROOT/backend" && uv run python ../scripts/harness_template_check.py); result $? "harness_template_check"
fi

# China-region correctness: the AgentCore Evaluations / Optimizations / Datasets / ABTests /
# ConfigurationBundles / Gateway-rule APIs do not exist in aws-cn and must not be called from
# shipped code (backend/app backend/lambdas infra scripts). Always enforced; a scan that reads
# zero files fails instead of reporting OK (scripts/cn_forbidden_api_check.py).
if [ -f "$ROOT/scripts/cn_forbidden_api_check.py" ]; then
  section "cn · forbidden AgentCore eval/opt APIs"
  python3 "$ROOT/scripts/cn_forbidden_api_check.py"; result $? "cn_forbidden_api"
fi

printf '\n════ verify: %s ════\n' "$([ $FAIL -eq 0 ] && echo PASS || echo FAIL)"
exit $FAIL
