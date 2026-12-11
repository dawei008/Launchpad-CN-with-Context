#!/usr/bin/env bash
# Update an existing Launchpad-CN host in place — the code-only path.
# The contract is docs/cn/interfaces/deploy.md §8.
#
#   sudo scripts/host-update.sh [--root <checkout>] (--ref <tag|commit> | --branch <name>)
#                               --bundle <s3-uri|file>
#                               [--engine-artifact <s3-uri|file> --engine-sha256 <hex>]
#                               [--with-cdk] [--verify] [--full] [--no-restart]
#                               [--fix-ownership] [--interrupt-jobs]
#                               [--dry-run] [--help]
#
# The repository is launchpad-coa-cn and Launchpad is its `launchpad/` subdirectory: the
# checkout this script updates (--root) is that SUBDIRECTORY — /home/ubuntu/launchpad on a
# host, a symlink into the sparse checkout at /home/ubuntu/launchpad-coa-cn — and every
# path below is relative to it. git is asked for paths relative to it too (`--relative`,
# `rev-parse --show-prefix`), so nothing here depends on where in the repository it sits.
# A host is pinned to a commit: `--ref <tag>` or `--ref <full commit id>` moves it to
# exactly that commit, forwards or BACK (a rollback is the same command with an older
# ref); `--branch <name>` fast-forwards to a branch tip instead.
#
# A fast-forward must never rewrite the EXECUTING file, so a NEW version of
# this script is run from a copy outside the checkout (deploy.md §8.1 "copy-then-run").
# The checkout it operates on is, in order of precedence: --root, $LAUNCHPAD_ROOT, the
# parent of this script's own directory (the default for an in-checkout run).
#
# Runs on the EC2 host, as root — but root is used ONLY for systemctl/journalctl and for
# reading /etc/launchpad/env. Every step that writes under the checkout (uv sync, npm,
# the bootstrap, cdk, make verify) runs as the CHECKOUT OWNER through `as_owner_env`
# (`runuser -m`: the sourced environment travels, nothing on a command line), exactly as
# the stack's UserData ran the first bootstrap: a root-run update leaves
# backend/.venv, frontend/dist, backend/app/**/__pycache__ and the
# agent build dirs root-owned and the backend service (User=<owner>) fails its next
# repair with PermissionError. The code is a git bundle (--bundle): a host has no git
# remote and reaches no git server. Every step is idempotent; the service keeps running
# until the restart at the end.
#
#   1. preflight    root, the checkout (--root / LAUNCHPAD_ROOT / own path), uv,
#                   /etc/launchpad/env. Then the ledger is asked for JOBS IN FLIGHT — a
#                   deploy or repair (`deploy_agent`), a workspace bootstrap, a system-preset
#                   uninstall that is `queued` or `running`: the restart of step 13 would cut
#                   it short, so the update stops here, before anything changed, and names
#                   the job. Wait for it and re-run. --interrupt-jobs goes on regardless
#                   (a restart that lands in the middle of an automatic eval-worker
#                   repair leaves the preset `failed`). Not
#                   asked with --no-restart (nothing is interrupted). Last, one read of the
#                   host STATE stack's outputs: the back end makes a role only under the
#                   environment's permissions boundary, and the state stack of an environment
#                   whose roles have none has no such policy — the update stops, before anything changed,
#                   with what the operator runs first (docs/cn/interfaces/deploy.md §14.4)
#        (the script numbers no step 2, and the ledger has no backup.
#                   NOTHING copies the ledger: step 10 migrates it in
#                   place and no step can take that back — deploy.md §12.3. A run that
#                   stops midway says how far it got: `report_stop` below)
#   3. lock drift   `git checkout -- backend/uv.lock infra/uv.lock` — the committed locks
#                   are the only locks a host may run; any OTHER local
#                   change under the Launchpad subdirectory aborts the update (resolve it
#                   by hand)
#   4. fetch        the bundle named by --bundle is copied from the environment's artifact
#                   bucket (or is a file on this host) and compared with the checksum
#                   beside it, `<bundle>.sha256`; then `git fetch <bundle> <what>` as the
#                   owner. What is fetched is what was named: with --ref the one tag
#                   (`refs/tags/<tag>:refs/tags/<tag>`: a tag the bundle has on another
#                   commit than this host already knows it by is refused, never silently
#                   followed) or the one commit, otherwise the branch
#                   (`refs/heads/<branch>` into `origin/<branch>`). A bundle that does
#                   not carry it stops the update here, before anything changed
#   5. pull         `git merge --ff-only origin/<branch>` — never a merge commit on a host —
#                   or, with --ref, `git checkout --detach <commit>`: forwards, or back to an
#                   ancestor (a ROLLBACK — code, dependencies and the console bundle go
#                   back; the ledger and the AWS resources do not, and the step says so).
#                   Then the Launchpad subtree of both commits is compared
#                   (`git rev-parse <commit>:<subdirectory>`): the repository's commit id
#                   also moves when only COA changed, and such an update must not look
#                   like a new Launchpad version — step 13 does not restart for it, PROVIDED
#                   the backend is known to run that subtree. That is data/backend-tree:
#                   the subtree the backend was last restarted on (and a digest of what it
#                   read when it started, see step 13), written by step 14 and removed here —
#                   before the checkout moves — by any run that moves the Launchpad code,
#                   and by step 13 before every restart (an update that moved the
#                   code and ended without a restart — --no-restart, exit 3, a failure
#                   after this step — leaves no record, so the next update restarts
#                   whatever it changed).
#                   Then `git diff --name-only --no-renames --relative <old> <new> -- ${CDK_PATHS[@]}`; a
#                   non-empty result without --with-cdk prints a WARNING (stdout + stderr),
#                   is repeated in step 9 and in the final summary (`cdk: pending (<n> files)`)
#                   — never an abort, the rest of the update is valid. A dry run plans
#                   against the fetched origin/<branch> tip so it reports the same set
#   6. deps         `scripts/uv_lock_fresh.py` first — the committed uv.lock
#                   must still match pyproject.toml (`--frozen` never checks, and
#                   `uv lock --check` cannot run on a host: it resolves against the env's
#                   mirror index); a stale lock aborts the update. Then `uv sync --frozen` in
#                   backend/ and infra/ (installs exactly the committed lock and never
#                   rewrites it); frontend `npm ci` when package-lock.json changed — as the
#                   checkout owner
#   7. build        `npm run build` whenever frontend/dist/.launchpad-build (the commit the
#                   dist was built from, written after every build) is missing, names an
#                   unknown commit, or frontend/ differs between it and HEAD (or --full) —
#                   Deciding from the ff range alone would keep a dist/ built from an
#                   OLDER pin, and the restart would serve a stale UI. Then writes
#                   data/build-info.json {sha, built_at, branch, ref, tree, dist_built_from}
#                   — what a backend reads when it STARTS and then serves as `build` on
#                   `GET /api/health`: a backend this update does not restart
#                   keeps reporting the commit it was started on; `tree` is the Launchpad
#                   subtree of `sha`
#   8. verify       optional `make verify` (--verify), with the region env unset as the
#                   prod runbook requires
#   9. cdk          ONLY with --with-cdk: explicit `cdk deploy --all` with the context from
#                   LAUNCHPAD_CDK_CONTEXT (+ env_name from LAUNCHPAD_ENV_NAME, always) —
#                   `make bootstrap` never re-deploys a stack that already exists. Prints
#                   `cdk: <n> CDK-owned files changed — deploying` / `cdk: no CDK-owned
#                   changes — deploy is a no-op` first. Before the deploy, the
#                   checks of infra/ec2/cdk-cli.sh: the account's CDK bootstrap stack is
#                   READ (present, recent enough) and never bootstrapped or upgraded from
#                   here, and the `cdk` on PATH is brought to the pinned version when it is
#                   not that already. Then
#                   `scripts/bootstrap.py --check-memory-admin`: aborts when
#                   this host's ops role cannot assume launchpad-memory-admin-<region>-<env>
#                   (deploy.md §8.3)
#                   Every `uv run` here and in step 10 is `uv run --frozen` (a
#                   plain `uv run` re-locks against the env's CN index mirror and leaves the
#                   checkout's uv.lock rewritten)
#  9a. policy engine  the engine moves with the code. Step 10 republishes the gateway
#                   interceptor whenever its source changed, and an interceptor must never
#                   run against an engine older than the one it was written for (it sends
#                   what only that engine reads). So before the checkout moves (step 5) the
#                   version the installed engine reports
#                   (`/opt/launchpad-policy-engine/bin/launchpad-policy-engine version`) is
#                   compared with the one the target commit is written for
#                   (`policy-engine/crates/lp-policy-engine/Cargo.toml`): the same — nothing
#                   to do; the host's is OLDER — the update stops there, nothing changed,
#                   unless `--engine-artifact` names that version's artifact
#                   (`launchpad-policy-engine-<version>-aarch64.tar.gz`, an s3:// URI the
#                   instance role can read or a file on the host) with its
#                   `--engine-sha256`; the host's is NEWER (a rollback of the code) — it
#                   stays, and says so: an engine serves the interceptor and the hub of an
#                   earlier release. The artifact is fetched and its checksum checked there
#                   too, before anything moved. Here it is installed with the checkout's
#                   `policy-engine/packaging/install.sh` (rolling restart of the shards, the
#                   number this host already runs), and the installed binary is asked its
#                   version again. An EARLIER engine (a rollback with its artifact) is
#                   installed after step 10 instead (10a): the earlier interceptor is
#                   published first. When the installer fails, the previous binary is put
#                   back on disk — the installer replaces the file before it restarts the
#                   shards, and the file is what this check and the bootstrap's read next
#                   time — and the update stops; it also stops when the installer finished
#                   and the binary is not the version asked for (the file then stays: it is
#                   what the shards run). Versions are release numbers (`N.N.N`); anything else stops the
#                   update before the checkout moves. A host with no engine installed has
#                   nothing to update (the first install is scripts/install_policy_host.sh).
#                   LAUNCHPAD_POLICY_ENGINE_INSTALLED / LAUNCHPAD_POLICY_ENGINE_ENV override
#                   the binary's and `engine.env`'s paths (tests)
#  10. bootstrap    `scripts/bootstrap.py --skip-cdk` as the checkout owner (idempotent;
#                   prints reused/created)
#  11. ownership    lists anything under data/, config/, backend/.venv,
#                   infra/.venv, frontend/dist, frontend/node_modules, backend/app, the
#                   owner's ~/.cache/uv, ~/.cache/npm, ~/.npm (the home is
#                   LAUNCHPAD_OWNER_HOME or getent's) not owned by the checkout
#                   owner — a WARNING, never an abort.
#                   A `.tmp*` entry younger than 60 s (a concurrent uv/npm
#                   still writing it) is not a stray, and every candidate is stat'ed again
#                   before it counts, so one that vanished is never reported.
#                   `restore_ownership` (chown -R of a path only when it holds a stray)
#                   runs as a safety net after steps 7 and 10; a host that carries
#                   root-owned venvs (an update run as root leaves them) would make the owner-run
#                   steps fail, so step 1 refuses until `--fix-ownership` runs the same
#                   repair once, up front
#  12. nginx        `refresh_nginx_site` from infra/ec2/nginx-site.sh — the SAME
#                   file bootstrap-host.sh rendered on first boot — re-renders
#                   /etc/nginx/sites-available/launchpad (TLS and port read from the live
#                   site's `listen` line, dist root = this checkout's frontend/dist) and
#                   installs + `nginx -t` + `systemctl reload nginx` ONLY when the rendered
#                   file differs from the one nginx runs: an unchanged host never touches
#                   nginx; a host whose site lacks the /assets/ 404 + immutable-cache rule
#                   picks it up here. The step NEVER aborts the update: a config that
#                   already fails `nginx -t` is skipped with a WARNING, a rendering nginx
#                   rejects is rolled back to <site>.prev with a WARNING — either way step 13
#                   still restarts the backend (an abort here would leave the OLD backend
#                   serving the NEW dist). Skipped (with a note) when the host has no site
#                   file (not an nginx host). LAUNCHPAD_NGINX_SITE overrides the path (tests)
#                   Just before it, `refresh_data_pages` (infra/ec2/data-pages.sh) re-reads
#                   the stack's /launchpad/<EnvName>/data-pages parameter and rewrites
#                   /runtime-config.json and the COA entry origin the site forwards to, each
#                   only when changed; it never aborts the update either.
# 12a. console cert  a unified sign-in host serves the certificate the entry CA issued; the
#                   identity stack renews it in Secrets Manager. `refresh_entry_tls_cert`
#                   (infra/ec2/entry-tls-refresh.sh) fetches the current one with the instance
#                   role, replaces the pair only after checking it, and runs `nginx -t` +
#                   reload ONLY when the certificate changed. Never aborts the update; skipped
#                   on a host whose /etc/launchpad/env has no LAUNCHPAD_CONSOLE_TLS_SECRET
#                   (the template's ConsoleTlsSecretName, written at first boot).
#                   LAUNCHPAD_TLS_DIR overrides the certificate directory (tests)
#                   Right after it `refresh_entry_ca` (same file) follows a REPLACED entry
#                   CA: it re-reads the CA certificate's SSM parameter (LAUNCHPAD_ENTRY_CA_
#                   PARAMETER in /etc/launchpad/env) and replaces the copy the backend and
#                   nginx trust (/etc/ssl/launchpad-entry-ca.pem; LAUNCHPAD_ENTRY_CA_FILE
#                   overrides it) only after checking it — a CA certificate, and the issuer
#                   of the certificate just refreshed — then `nginx -t` + reload, only when
#                   it changed. A host whose env file has no such line: one WARNING
#                   naming the line to add, nothing changed.
# 12b. public origin /etc/launchpad/env caches LAUNCHPAD_PUBLIC_BASE_URL from the
#                   first boot; the Elastic IP association made once that boot ended (deploy.md
#                   §8.2) or a stop/start without one changes the public IPv4 and the 3LO
#                   return URL goes stale. Re-reads IMDSv2 public-ipv4 (the EIP when one is
#                   associated) and rewrites the line when its host is an IPv4 literal that
#                   differs; a hostname (operator override) is never touched
# 12c. uv frozen    the env file gets `UV_FROZEN=1` (appended once) and every
#                   `ExecStart=… uv run uvicorn` in the backend unit or its drop-ins becomes
#                   `uv run --frozen uvicorn` (then `systemctl daemon-reload`), so neither the
#                   service nor an operator's `uv run` re-locks against the mirror. Idempotent;
#                   applied before the restart. The first-boot path
#                   (infra/ec2/bootstrap-host.sh) does neither: a new instance gets both at
#                   its first update
#  13. restart      `systemctl restart launchpad-backend`
#                   — skipped when this run moved the commit, the Launchpad subtree is
#                   identical in both, data/backend-tree names it (step 5) AND what the
#                   backend reads when it starts is what it was restarted with: the env
#                   file, config/launchpad.yaml, the unit and its drop-ins, compared by
#                   one digest kept in the same record — before this run rewrites
#                   anything (step 5) and again here. Steps 9–12c rewrite those "before
#                   the restart", so an update that only changed COA but, say, followed a
#                   new public address (12b) restarts all the same; so does one made after
#                   somebody edited the env file. With no record of what the backend
#                   runs, it is restarted — after a `systemctl daemon-reload`, so the
#                   unit that starts is the one on disk.
#                   The jobs in flight are asked for AGAIN right before it (one may have
#                   started while the update ran): with one there, nothing is restarted, the
#                   summary reads `host-update incomplete … backend NOT restarted` and the
#                   exit status is 3 — the checkout is updated, the backend still runs the
#                   previous code; re-run the same command (or restart the unit) once the job
#                   is done. --interrupt-jobs restarts over it
#  14a. chat channel on a host with a registered chat channel (/etc/launchpad-feishu/
#                   channel.env): refresh and restart its process
#                   (scripts/install_feishu_channel.sh), after the back end. A failure
#                   is a WARNING, never a failed update. No channel: skipped.
#  14. health       poll /api/health, then count error/traceback lines in the journal;
#                   once the restarted backend answered, write the Launchpad subtree it now
#                   runs, and the digest of what it read when it started, to
#                   data/backend-tree (as the owner)
#
# The host's environment is LAUNCHPAD_ENV_NAME from the env file and there is no default:
# an empty or frozen name stops the script in the preflight (the frozen default
# environment's stacks are unsuffixed — see step 1).
set -Eeuo pipefail
# What this script makes is read by others than its owner: the checkout and the frontend
# build by the web server, the Lambda packages it publishes (interceptor, CDK assets) by
# their functions, with the file modes found here. So it does not take the caller's umask
# — a job runner may start it under 077 — and `runuser -m` below inherits this one. The
# one owner-only file (the backend-tree record) sets its own.
umask 022

SELF_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ROOT_ARG=""                      # --root wins over LAUNCHPAD_ROOT, which wins over SELF_ROOT
BRANCH=""
REF=""                           # --ref <tag|commit>: pin to exactly this commit
BUNDLE=""                        # --bundle: the git bundle that carries the target
WITH_CDK=0
VERIFY=0
FULL=0
RESTART=1
FIX_OWNERSHIP=0
INTERRUPT_JOBS=0                 # --interrupt-jobs: restart although a deploy / repair is in flight
ENGINE_ARTIFACT=""               # --engine-artifact: the policy engine artifact of the target release
ENGINE_SHA256=""                 # --engine-sha256: its sha256 (as build-artifact.sh printed it)
DRY_RUN=0
HEALTH_TIMEOUT="${LAUNCHPAD_HEALTH_TIMEOUT:-180}"
ENV_FILE="${LAUNCHPAD_ENV_FILE:-/etc/launchpad/env}"
BACKEND_UNIT="${LAUNCHPAD_BACKEND_UNIT:-launchpad-backend}"
NGINX_SITE="${LAUNCHPAD_NGINX_SITE:-/etc/nginx/sites-available/launchpad}"
TLS_DIR="${LAUNCHPAD_TLS_DIR:-/etc/nginx/launchpad-tls}"
ENTRY_CA_FILE="${LAUNCHPAD_ENTRY_CA_FILE:-/etc/ssl/launchpad-entry-ca.pem}"
SYSTEMD_DIR="${LAUNCHPAD_SYSTEMD_DIR:-/etc/systemd/system}"
ENGINE_BIN="${LAUNCHPAD_POLICY_ENGINE_INSTALLED:-/opt/launchpad-policy-engine/bin/launchpad-policy-engine}"
ENGINE_ENV="${LAUNCHPAD_POLICY_ENGINE_ENV:-/etc/launchpad-policy-engine/engine.env}"

usage() {
  cat <<'EOF'
usage: sudo scripts/host-update.sh [options]

  --root <checkout> the Launchpad checkout to update (default: $LAUNCHPAD_ROOT, else the
                    parent of this script's directory). Lets a NEW copy of the script run
                    from outside the checkout — a fast-forward must never rewrite the
                    executing file (deploy.md §8.1 copy-then-run)
  --ref <tag|commit>  move the host to exactly this release tag or full (40-character)
                    commit id and leave it pinned there (detached HEAD). Works in both
                    directions: an older tag or commit is a ROLLBACK of the code, the
                    dependencies and the console bundle — not of the ledger or of AWS
                    resources (step 5 says what stays). A host created from the EC2 template
                    is pinned from its first boot, so every update names its target
  --bundle <s3-uri|file>  where the code comes from: the bundle that carries the target —
                    s3://<artifact bucket>/bundles/<commit>.bundle, as
                    platform/buildhost/buildhost.py send-bundle put it there, or a file
                    on this host. Its checksum is read from <bundle>.sha256 beside it
                    and compared before the bundle is read. Always needed: a host has
                    no remote repository
  --branch <name>   fast-forward to the tip of this branch instead (default: the
                    checked-out branch, when the checkout is on one). Not with --ref
  --engine-artifact <s3-uri|file>  the policy engine artifact of the target release
                    (launchpad-policy-engine-<version>-aarch64.tar.gz, as
                    policy-engine/packaging/build-artifact.sh names it): an s3:// URI the
                    instance role can read, or a file on this host. Needed when the target
                    is written for a newer engine than the host runs — the update stops
                    before the checkout moves without it (step 9a) — and installed before
                    the bootstrap republishes the interceptor. Always with
  --engine-sha256 <hex>  the artifact's sha256 (the .sha256 file build-artifact.sh wrote):
                    checked before anything on the host changes
  --with-cdk        also run `cdk deploy --all` for pulled CDK-owned changes (the CDK app
                    under infra/ and the Lambda asset dirs it packages — CDK_PATHS in this
                    script, deploy.md §8.1), before bootstrap. Without it such changes are
                    detected and reported (WARNING + `cdk: pending` in the summary) but
                    NOT applied
  --verify          run `make verify` before restarting
  --full            force `npm ci` + `npm run build` even when dist/ matches HEAD
  --no-restart      stop after bootstrap; do not restart the services. The backend then
                    keeps running the code and the configuration it was started on; when
                    this run moved the Launchpad code or changed what the backend reads
                    when it starts, the next update without this flag restarts it, even
                    one that changes nothing in Launchpad
  --fix-ownership   one-time repair: chown -R <owner> every checkout path that
                    still holds root-owned files from an
                    update that ran as root; without it such files abort
                    step 1 with the hint to pass this flag
  --interrupt-jobs  update and restart although a deploy, repair, workspace bootstrap or
                    system-preset uninstall is in flight. Without it such a job stops the
                    update in step 1 (nothing changed) and, when it started while the update
                    ran, keeps step 13 from restarting (exit status 3). The restart cuts the
                    job short; the new backend resumes it from its first unfinished stage —
                    check afterwards that it finished. Also the way past a ledger that cannot
                    be asked
  --dry-run         print the commands instead of running them (no root needed)
  --help            this text

env: LAUNCHPAD_ROOT (the checkout; --root wins) · LAUNCHPAD_HEALTH_TIMEOUT (180 s) ·
     LAUNCHPAD_ENV_FILE (/etc/launchpad/env) · UV ·
     LAUNCHPAD_NGINX_SITE (/etc/nginx/sites-available/launchpad — the site step 12 re-renders;
     a path that does not exist skips the step) ·
     LAUNCHPAD_OWNER_HOME (the checkout owner's home whose ~/.cache/uv, ~/.cache/npm and
     ~/.npm the ownership check scans; default: the owner's passwd entry — a test/ops knob:
     the hermetic dry-run tests point it at a scratch directory so they never
     read the live home) ·
     LAUNCHPAD_PUBLIC_IP / LAUNCHPAD_IMDS_ENDPOINT (step 12b: override the public
     IPv4 / redirect the IMDSv2 public-ipv4 probe that refreshes LAUNCHPAD_PUBLIC_BASE_URL —
     test/ops knobs; the hermetic dry-run tests never reach 169.254.169.254) ·
     LAUNCHPAD_SYSTEMD_DIR (/etc/systemd/system — where step 12c looks for the backend unit
     and its drop-ins; a test/ops knob) ·
     LAUNCHPAD_POLICY_ENGINE_INSTALLED / LAUNCHPAD_POLICY_ENGINE_ENV (step 9a: the installed
     policy engine binary and its engine.env — test knobs)
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --root) ROOT_ARG="${2:-}"; [ -n "$ROOT_ARG" ] || { echo "--root needs a value" >&2; exit 2; }; shift 2 ;;
    --branch) BRANCH="${2:-}"; [ -n "$BRANCH" ] || { echo "--branch needs a value" >&2; exit 2; }; shift 2 ;;
    --ref) REF="${2:-}"; [ -n "$REF" ] || { echo "--ref needs a value" >&2; exit 2; }; shift 2 ;;
    --bundle) BUNDLE="${2:-}"; [ -n "$BUNDLE" ] || { echo "--bundle needs a value" >&2; exit 2; }; shift 2 ;;
    --with-cdk) WITH_CDK=1; shift ;;
    --verify) VERIFY=1; shift ;;
    --full) FULL=1; shift ;;
    --no-restart) RESTART=0; shift ;;
    --fix-ownership) FIX_OWNERSHIP=1; shift ;;
    --interrupt-jobs) INTERRUPT_JOBS=1; shift ;;
    --engine-artifact) ENGINE_ARTIFACT="${2:-}"; [ -n "$ENGINE_ARTIFACT" ] || { echo "--engine-artifact needs a value" >&2; exit 2; }; shift 2 ;;
    --engine-sha256) ENGINE_SHA256="${2:-}"; [ -n "$ENGINE_SHA256" ] || { echo "--engine-sha256 needs a value" >&2; exit 2; }; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [ -n "$REF" ] && [ -n "$BRANCH" ]; then
  echo "--ref and --branch are two different updates — pass one" >&2; exit 2
fi
if [ -z "$BUNDLE" ]; then
  echo "name the code: --bundle s3://<artifact bucket>/bundles/<commit>.bundle (or a bundle file on this host) — a host has no git remote to fetch from" >&2; exit 2
fi
if [ -n "$ENGINE_ARTIFACT" ] && [ -z "$ENGINE_SHA256" ]; then
  echo "--engine-artifact comes with --engine-sha256 <the artifact's sha256>: an artifact is never installed unchecked" >&2; exit 2
fi
if [ -n "$ENGINE_SHA256" ] && [ -z "$ENGINE_ARTIFACT" ]; then
  echo "--engine-sha256 is the checksum of --engine-artifact <s3-uri|file> — pass both" >&2; exit 2
fi
if [ -n "$ENGINE_SHA256" ] && ! [[ "$ENGINE_SHA256" =~ ^[0-9a-f]{64}$ ]]; then
  echo "--engine-sha256 is a sha256: 64 hex digits, lower case" >&2; exit 2
fi

# The step that is running: every step announces itself through log(), "<n>/14 <name>".
STEP=""
LEDGER_OPENED=0      # 1 once step 10 has run bootstrap.py: the new code opens and migrates the ledger
BACKEND_RESTARTED=0  # 1 once step 13 has restarted the backend on the new code
log() { STEP="${1%%/*}"; printf '\n── %s\n' "$*"; }
die() { printf 'host-update: %s\n' "$*" >&2; exit 1; }

# There is no copy of the ledger to go back to (deploy.md §12.3), so a run that stops
# midway says what it has changed by then instead of leaving it to be guessed: the step,
# the commit the checkout is on, whether the new code has opened (and so migrated) the
# ledger, and which code the backend is running. Nothing is undone here. Silent on
# success, on a dry run, on a refusal before the first step, and on exit 3 (a restart held
# back by a job in flight: the summary says that already).
report_stop() {
  local status=$? head=""
  trap - EXIT
  # (the bundle fetched in step 4 and the engine artifact fetched in step 5, when there is
  # one: this is the script's one EXIT trap, so the stop report below is never replaced by
  # a cleanup)
  [ -z "${BUNDLE_STAGE:-}" ] || rm -rf "$BUNDLE_STAGE"
  [ -z "${ENGINE_STAGE:-}" ] || rm -rf "$ENGINE_STAGE"
  if [ "$status" = 0 ] || [ "$status" = 3 ] || [ -z "$STEP" ] || [ "$DRY_RUN" = 1 ]; then
    exit "$status"
  fi
  {
    printf '\n══ host-update STOPPED in step %s (exit %s) ══\n' "$STEP" "$status"
    if [ -n "${OLD:-}" ]; then
      head="$(as_owner git rev-parse HEAD 2>/dev/null || true)"
      if [ -n "$head" ] && [ "$head" != "$OLD" ]; then
        echo "  checkout: moved, $OLD -> $head (the new code is on disk)"
      else
        echo "  checkout: still at $OLD"
      fi
    else
      echo "  checkout: not moved (the update had not reached the fetch)"
    fi
    if [ "$LEDGER_OPENED" = 1 ]; then
      echo "  ledger:   OPENED BY THE NEW CODE in step 10 — it may have been migrated, and there is no copy of what it was"
    else
      echo "  ledger:   not touched by this run"
    fi
    if [ "$BACKEND_RESTARTED" = 1 ]; then
      echo "  backend:  ${BACKEND_UNIT:-the backend} was restarted on the new code; see above for why the run still failed"
    else
      echo "  backend:  ${BACKEND_UNIT:-the backend} was NOT restarted by this run — it is running the code it ran before"
    fi
    echo "  next:     fix what the step reported and run the same command again — every step can be repeated."
    echo "            Going back with --ref <the previous tag> takes the code back, never the ledger; a ledger that"
    echo "            cannot be used any more is answered by deploying again (docs/cn/interfaces/deploy.md §12.3)."
  } >&2
  exit "$status"
}
trap report_stop EXIT
plural() { if [ "$1" = 1 ]; then printf '%s %s' "$1" "$2"; else printf '%s %ss' "$1" "$2"; fi; }

# The paths only a `cdk deploy` applies — the CDK app itself and every directory
# it packages as a Lambda asset (`Code.from_asset` in infra/stacks/*.py: the memory extractor
# from backend/lambdas/memory_extractor). A routine
# update that pulls a handler.py change leaves the deployed extractor on the old code:
# nothing but --with-cdk redeploys an asset. NOT CDK-owned, and deliberately absent: infra/ec2/
# (the EC2 template, applied with CloudFormation from outside the host — deploy.md §8.2 — and
# the UserData/nginx scripts the host runs directly), infra/spoke/ (the spoke-account
# CloudFormation template) and infra/tests/. This list is the single source of truth; the
# "CDK-owned paths and --with-cdk" paragraph of deploy.md §8.1 mirrors it (test-enforced).
CDK_PATHS=(
  infra/app.py
  infra/cdk.json
  infra/pyproject.toml
  infra/uv.lock
  infra/stacks
  backend/lambdas
)
run() {
  if [ "$DRY_RUN" = 1 ]; then printf '  + %s\n' "$*"; else "$@"; fi
}

# The console's public origin. IMDS `public-ipv4` returns the address the
# instance is reachable at — the Elastic IP once one is associated (the association
# supersedes the auto-assigned address) — so the same probe bootstrap-host.sh used on the
# first boot is the source here. LAUNCHPAD_PUBLIC_IP overrides the probe (a test/ops knob:
# the hermetic dry-run tests never reach 169.254.169.254); LAUNCHPAD_IMDS_ENDPOINT points
# the probe elsewhere. Off EC2 (or without a public address) the probe is empty and the
# step is skipped — never a failure: the probe is bounded by --max-time.
IMDS_ENDPOINT="${LAUNCHPAD_IMDS_ENDPOINT:-http://169.254.169.254}"
imds_public_ipv4() {   # stdout: current public IPv4 (the EIP when associated), empty when unknown
  if [ -n "${LAUNCHPAD_PUBLIC_IP:-}" ]; then printf '%s' "$LAUNCHPAD_PUBLIC_IP"; return 0; fi
  local token
  token="$(curl --fail --silent --max-time 2 --request PUT \
    --header 'X-aws-ec2-metadata-token-ttl-seconds: 300' \
    "$IMDS_ENDPOINT/latest/api/token" 2>/dev/null)" || return 0
  curl --fail --silent --max-time 2 --header "X-aws-ec2-metadata-token: $token" \
    "$IMDS_ENDPOINT/latest/meta-data/public-ipv4" 2>/dev/null || true
}
refresh_public_base_url() {   # refresh_public_base_url <env-file>: rewrite an IPv4 origin that drifted
  local env_file="$1" current console_entry scheme rest host port_part public_ip new
  if [ ! -r "$env_file" ]; then
    echo "  skipped — no readable $env_file"; return 0
  fi
  current="$(grep -E '^LAUNCHPAD_PUBLIC_BASE_URL=' "$env_file" | tail -1 | cut -d= -f2- || true)"
  if [ -z "$current" ]; then
    echo "  skipped — $env_file has no LAUNCHPAD_PUBLIC_BASE_URL line (set elsewhere, e.g. a systemd drop-in)"
    return 0
  fi
  # install_policy_host.sh records which entry owns this origin. An NLB's static IP
  # deliberately differs from IMDS's host IP; only direct entries follow the host.
  console_entry="$(grep -E '^LAUNCHPAD_CONSOLE_ENTRY=' "$env_file" | tail -1 | cut -d= -f2- || true)"
  if [ "$console_entry" = public_nlb ]; then
    echo "  kept — $current: public_nlb origin is independent of the host IP"
    return 0
  fi
  scheme="${current%%://*}"
  rest="${current#*://}"
  host="${rest%%:*}"; host="${host%%/*}"
  if ! printf '%s' "$host" | grep -qE '^[0-9]{1,3}(\.[0-9]{1,3}){3}$'; then
    echo "  kept — $current: host is not an IPv4 literal (operator-set origin, deploy.md §3)"
    return 0
  fi
  public_ip="$(imds_public_ipv4)"
  if [ -z "$public_ip" ]; then
    echo "  skipped — IMDS reports no public IPv4 (not on EC2, or no public address); $current kept"
    return 0
  fi
  if [ "$host" = "$public_ip" ]; then
    echo "  unchanged — $current matches IMDS public-ipv4"
    return 0
  fi
  port_part="${rest#"$host"}"
  new="$scheme://$public_ip$port_part"
  echo "  $current -> $new (public IPv4 changed: Elastic IP association or stop/start)"
  run sed -i "s|^LAUNCHPAD_PUBLIC_BASE_URL=.*|LAUNCHPAD_PUBLIC_BASE_URL=$new|" "$env_file"
  echo "  note: the 3LO return URL is now $new/auth/return — re-register it with every OAuth2 provider used by as-user tools"
}

# A `uv run` without --frozen re-locks first and records the index it resolved
# against — the env file's CN mirror (UV_DEFAULT_INDEX), not the committed lock's pypi.org —
# so every restart / bootstrap / operator `uv run` would leave backend/uv.lock (and
# infra/uv.lock) rewritten in the checkout, hiding a real local edit in `git status`.
# UV_FROZEN=1 in the env file and `--frozen` in the unit's ExecStart stop it at the source;
# step 3 still discards a lock that was rewritten.
ensure_uv_frozen_env() {   # ensure_uv_frozen_env <env-file>: exactly one effective UV_FROZEN=1
  local env_file="$1" current
  if [ ! -r "$env_file" ]; then
    echo "  env: skipped — no readable $env_file"; return 0
  fi
  current="$(grep -E '^UV_FROZEN=' "$env_file" | tail -1 | cut -d= -f2- || true)"
  if [ "$current" = 1 ]; then
    echo "  env: unchanged — UV_FROZEN=1"
  elif [ -n "$current" ]; then
    echo "  env: UV_FROZEN=$current -> 1"
    run sed -i "s|^UV_FROZEN=.*|UV_FROZEN=1|" "$env_file"
  else
    echo "  env: + UV_FROZEN=1 ($env_file)"
    # keep a last line without a newline intact, then append (>> keeps the 0600 mode)
    run sh -c '[ -z "$(tail -c 1 "$1")" ] || printf "\n" >> "$1"; printf "UV_FROZEN=1\n" >> "$1"' _ "$env_file"
  fi
}
ensure_uv_frozen_unit() {   # ensure_uv_frozen_unit <unit>: `uv run --frozen uvicorn` in ExecStart
  local unit="$1" f stale=() frozen=0
  for f in "$SYSTEMD_DIR/$unit.service" "$SYSTEMD_DIR/$unit.service.d"/*.conf; do
    [ -f "$f" ] || continue
    if grep -qE '^ExecStart=.*[/ ]uv run uvicorn' "$f"; then stale+=("$f"); fi
    if grep -qE '^ExecStart=.*[/ ]uv run --frozen uvicorn' "$f"; then frozen=1; fi
  done
  if [ "${#stale[@]}" -eq 0 ]; then
    if [ "$frozen" = 1 ]; then echo "  unit: unchanged — ExecStart already runs \`uv run --frozen uvicorn\`"
    else echo "  unit: skipped — no ExecStart running \`uv run uvicorn\` in $SYSTEMD_DIR/$unit.service[.d]"
    fi
    return 0
  fi
  for f in "${stale[@]}"; do
    echo "  unit: $f: uv run uvicorn -> uv run --frozen uvicorn"
    run sed -i -E 's#^(ExecStart=.*[/ ]uv) run uvicorn#\1 run --frozen uvicorn#' "$f"
  done
  run systemctl daemon-reload
}

# ── 1. preflight ────────────────────────────────────────────────────────────────
# Resolve the checkout before anything else — flag, then env, then own path.
if [ -n "$ROOT_ARG" ]; then ROOT_SRC="--root"; ROOT_RAW="$ROOT_ARG"
elif [ -n "${LAUNCHPAD_ROOT:-}" ]; then ROOT_SRC="LAUNCHPAD_ROOT"; ROOT_RAW="$LAUNCHPAD_ROOT"
else ROOT_SRC="script location"; ROOT_RAW="$SELF_ROOT"
fi
[ -d "$ROOT_RAW" ] || die "$ROOT_RAW ($ROOT_SRC) is not a directory"
ROOT="$(cd "$ROOT_RAW" && pwd)"
log "1/14 preflight ($ROOT · from $ROOT_SRC)"
cd "$ROOT"
# The Launchpad root is a SUBDIRECTORY of the repository (launchpad-coa-cn/launchpad), so
# `.git` is looked for upwards from it — on the physical path: /home/ubuntu/launchpad is a
# symlink into the checkout. The lock file is what tells the Launchpad root apart from the
# repository's own top level (or any other directory inside it), where every later step
# would fail only after the checkout had already been moved.
inside_git_checkout() {
  local dir
  dir="$(pwd -P)"
  while :; do
    if [ -e "$dir/.git" ]; then return 0; fi
    if [ "$dir" = / ]; then return 1; fi
    dir="$(dirname "$dir")"
  done
}
inside_git_checkout || die "$ROOT ($ROOT_SRC) is not a git checkout — pass --root <checkout> (or set LAUNCHPAD_ROOT) when running a copy of this script from outside it"
[ -f backend/uv.lock ] || die "$ROOT ($ROOT_SRC) is not the Launchpad root of a git checkout (no backend/uv.lock) — in launchpad-coa-cn that is the launchpad/ subdirectory; pass --root <checkout>"
if [ "$ROOT_SRC" != "script location" ] && [ "$SELF_ROOT" = "$ROOT" ]; then
  echo "  (this script is itself inside the checkout; a fast-forward may rewrite it — prefer the copy-then-run procedure, deploy.md §8.1)"
fi
if [ "$DRY_RUN" != 1 ] && [ "$(id -u)" != 0 ]; then
  die "run as root (sudo): systemctl, $ENV_FILE and the bootstrap need it"
fi
# -L: on a host $ROOT is a symlink into the checkout — the owner is the directory's
OWNER="$(stat -L -c %U "$ROOT")"
OWNER_UID="$(stat -L -c %u "$ROOT")"
# LAUNCHPAD_OWNER_HOME overrides the passwd lookup — a test/ops knob so the
# hermetic dry-run tests scan a scratch home instead of the live one (deploy.md §8.1).
if [ -n "${LAUNCHPAD_OWNER_HOME:-}" ]; then
  OWNER_HOME="$LAUNCHPAD_OWNER_HOME"
else
  OWNER_HOME="$(getent passwd "$OWNER" | cut -d: -f6)"
  [ -n "$OWNER_HOME" ] || OWNER_HOME="$HOME"
fi
OWNER_GROUP="$(id -gn "$OWNER" 2>/dev/null || echo "$OWNER")"
export HOME="$OWNER_HOME"   # uv / npm caches where UserData left them


UV="${UV:-}"
if [ -z "$UV" ]; then
  for cand in "$(command -v uv || true)" /usr/local/bin/uv "$OWNER_HOME/.local/bin/uv"; do
    if [ -n "$cand" ] && [ -x "$cand" ]; then UV="$cand"; break; fi
  done
fi
[ -n "$UV" ] || die "uv not found (PATH, /usr/local/bin/uv, $OWNER_HOME/.local/bin/uv) — set UV=/path/to/uv"

# LAUNCHPAD_RETIRE_REPLAY_PARTITIONS=delete is the switch of ONE run: put in front of this
# command it reaches the bootstrap of step 10, which then deletes what the shared replay
# partitions hold (backend/app/services/replay_memory_retired.py) instead of only listing
# it. In the env file it would be loaded below and carried into step 10 of EVERY update.
# The bootstrap runs as the checkout owner and cannot read that root-only file, so the
# refusal is here: before anything changed, dry run included.
if [ -r "$ENV_FILE" ] \
  && grep -Eq '^[[:space:]]*(export[[:space:]]+)?LAUNCHPAD_RETIRE_REPLAY_PARTITIONS=' "$ENV_FILE"; then
  die "$ENV_FILE sets LAUNCHPAD_RETIRE_REPLAY_PARTITIONS — remove that line and run again. The switch is never kept in the env file (every update would delete); give it once, in front of this command: LAUNCHPAD_RETIRE_REPLAY_PARTITIONS=delete $0 …"
fi
if [ -r "$ENV_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
elif [ "$DRY_RUN" = 1 ]; then
  echo "  (no readable $ENV_FILE — dry run continues without the host environment)"
else
  die "$ENV_FILE is not readable — this does not look like a Launchpad host (or run with sudo)"
fi
# The environment this host belongs to — no default. An empty LAUNCHPAD_ENV_NAME is the
# frozen default environment: the bootstrap and `--with-cdk` would deploy and update its
# unsuffixed stacks. Refused here, before anything is fetched, built or called, dry run
# included. scripts/env_guard.py holds the same lists (scripts/tests/test_env_guard.py
# fails when a copy drifts).
FROZEN_ENV_NAMES="default"
RESERVED_ENV_NAMES="kb"
require_env_name() {
  local name="$1" word
  if [ -z "$name" ]; then
    die "LAUNCHPAD_ENV_NAME is empty: every resource name ends in -<name>, so an empty name is refused. This host must name its environment in $ENV_FILE; there is no default"
  fi
  for word in $FROZEN_ENV_NAMES; do
    [ "$name" != "$word" ] || die "LAUNCHPAD_ENV_NAME '$name' is a frozen environment"
  done
  [[ "$name" =~ ^[a-z][a-z0-9]{0,2}$ ]] ||
    die "LAUNCHPAD_ENV_NAME '$name' is not an environment name (1-3 lowercase letters/digits, the first a letter)"
  for word in $RESERVED_ENV_NAMES; do
    [ "$name" != "$word" ] || die "LAUNCHPAD_ENV_NAME '$name' is a reserved environment name"
  done
}
require_env_name "${LAUNCHPAD_ENV_NAME:-}"

# A root-run update leaves root-owned entries in the owner's ~/.cache/uv (archive-v0,
# wheels-v7) and ~/.npm, and an owner-run bootstrap then dies at its first cache write
# (`Failed to write to the client cache … Permission denied`).
# Pin both caches UNDER the asserted tree so every owner-run
# step (6 deps, 7 build, 8 verify, 10 bootstrap) and the backend service share one
# owner-owned cache the ownership check covers; bootstrap-host.sh writes the same two keys
# into /etc/launchpad/env on a cold host (sourced above), so this is a no-op there and the
# repair for a host whose env file has neither key. Exported, never on a command line — runuser -m carries it.
export UV_CACHE_DIR="$ROOT/data/.uv-cache"
export npm_config_cache="$ROOT/data/.npm-cache"
CACHE_NOTE="UV_CACHE_DIR=data/.uv-cache npm_config_cache=data/.npm-cache"

# git runs as the checkout owner (its safe.directory).
as_owner() {
  if [ "$(id -un)" = "$OWNER" ]; then
    "$@"
  else
    sudo -u "$OWNER" -H "$@"
  fi
}
# Root is for systemctl and the env file only. Everything that WRITES under the
# checkout (uv sync, npm, the bootstrap, cdk, make verify) runs as the checkout owner — the
# backend service runs as that user and rewrites data/ (ledger, builds) and config/ on every
# repair/redeploy, and a root-owned file there fails it with PermissionError. as_owner_env
# hands the WHOLE current environment down (the sourced env file, HOME, PATH) through
# `runuser -m` — never VAR=value on a command line, which /proc/<pid>/cmdline would expose.
as_owner_env() {   # a dry run prints the exact runuser form the host will execute
  if [ "$DRY_RUN" = 1 ]; then printf '  + runuser -u %s -m -- %s\n' "$OWNER" "$*"
  elif [ "$(id -un)" = "$OWNER" ]; then "$@"
  else runuser -u "$OWNER" -m -- "$@"
  fi
}
# ── jobs a restart would cut short ──────────────────────────────────────────────────────
# The backend runs a deploy, a repair, a workspace bootstrap and a system-preset uninstall as
# staged jobs on its own threads, and `systemctl restart` kills the process under them. The
# new process does resume such a job from its first unfinished stage
# (deployer/pipeline.resume_pending_jobs), but that is the recovery from an accident, not a
# way to update: a restart that lands in the middle of an automatic eval-worker repair can
# leave the resumed job failed at `deploy` and the preset
# `failed` until an administrator repairs it by hand. So the ledger is asked, twice
# (step 1 and right before step 13), and a job in flight keeps the backend from being
# restarted unless --interrupt-jobs says otherwise.
#
# Only these three types: each is resumed at every backend start, so a `queued` / `running`
# row of them is a job that is really there — never a leftover that would block every later
# update. The short cleanup job (log_group_settle) re-runs from recorded checkpoints and is
# not waited for, and neither is a type nothing resumes any more (a 1.0.9 ledger's
# kb_cleanup). backend/tests/
# test_host_update_real_run.py checks the three names against the backend's resume table.
GUARDED_JOB_TYPES=(deploy_agent bootstrap_workspace uninstall_system_agent)
LEDGER="$ROOT/data/launchpad.db"
# Read-only, as the checkout owner (a root-run reader could leave root-owned SQLite side
# files beside the ledger). One line per job; a ledger without a `jobs` table is a backend
# that never started. Exit 1 = the ledger could not be asked.
JOBS_QUERY='
import json, sqlite3, sys, urllib.parse
ledger, kinds = sys.argv[1], sys.argv[2:]
try:
    db = sqlite3.connect("file:" + urllib.parse.quote(ledger) + "?mode=ro", uri=True, timeout=10)
    rows = db.execute(
        "SELECT id, type, status, payload, created_at FROM jobs WHERE status IN (?, ?) "
        "AND type IN (" + ",".join("?" * len(kinds)) + ") ORDER BY created_at, id",
        ["queued", "running", *kinds]).fetchall()
except sqlite3.Error as exc:
    if "no such table" in str(exc):
        sys.exit(0)
    print("  " + ledger + ": " + str(exc), file=sys.stderr)
    sys.exit(1)
for job_id, kind, status, payload, created in rows:
    what = ""
    try:
        agent_id = (json.loads(payload or "{}") or {}).get("agent_id")
        found = db.execute("SELECT name FROM agents WHERE id = ?", [agent_id]).fetchone()
        if found and found[0]:
            what = " · agent " + str(found[0])
    except Exception:
        pass
    print(kind + " · " + status + what + " · job " + str(job_id)
          + " · since " + str(created or "?")[:19] + " UTC")
'
jobs_in_flight() {
  [ -f "$LEDGER" ] || return 0
  as_owner python3 -I -c "$JOBS_QUERY" "$LEDGER" "${GUARDED_JOB_TYPES[@]}"
}
# 0 = the backend may be restarted (nothing in flight, or --interrupt-jobs); 1 = it may not:
# JOBS_BLOCK says why in a few words (the summary), JOBS_WHY in a sentence. Prints what it found.
JOBS_BLOCK=""
JOBS_WHY=""
restart_is_clear() {
  local found count
  if ! found="$(jobs_in_flight)"; then
    if [ "$INTERRUPT_JOBS" = 1 ]; then
      echo "  WARNING: the ledger could not be asked for jobs in flight — --interrupt-jobs: going on without knowing" >&2
      return 0
    fi
    JOBS_BLOCK="jobs in flight unknown"
    JOBS_WHY="the ledger could not be asked for jobs in flight (the error is above), so it cannot be told whether a restart would cut one short"
    return 1
  fi
  if [ -z "$found" ]; then
    echo "  jobs in flight: none"
    return 0
  fi
  count="$(printf '%s\n' "$found" | grep -c .)"
  echo "  jobs in flight: $count"
  printf '%s\n' "$found" | sed 's/^/    /'
  if [ "$INTERRUPT_JOBS" = 1 ]; then
    echo "  WARNING: --interrupt-jobs — the restart will cut $(plural "$count" job) short; the new backend resumes from the first unfinished stage. Check afterwards that each finished" >&2
    return 0
  fi
  JOBS_BLOCK="$(plural "$count" job) in flight"
  JOBS_WHY="$JOBS_BLOCK (listed above): a restart of $BACKEND_UNIT would cut it short"
  return 1
}

# data/ covers the ledger, data/builds/<agent> and
# the pinned uv/npm caches (data/.uv-cache, data/.npm-cache)
OWNED_PATHS=(data config backend/.venv infra/.venv frontend/dist frontend/node_modules backend/app)
# The owner's default cache dirs — what a root-run update pollutes and
# what a service/bootstrap reads while /etc/launchpad/env does not pin the caches.
# Scanned to depth 3 only: a root-run uv/npm creates WHOLE entries (wheels-v7/<hash>/…,
# _cacache/content-v2/<xx>/…), so their top levels carry the stray ownership, and a full walk
# of a mature uv cache (millions of files) would cost minutes on every update; the repair is a
# chown -R of the whole dir regardless.
OWNER_HOME_PATHS=("$OWNER_HOME/.cache/uv" "$OWNER_HOME/.cache/npm" "$OWNER_HOME/.npm")
OWNER_HOME_SCAN_DEPTH=3
# A shared cache is written by OTHER processes while this script scans it — uv
# and npm stage downloads as `.tmpXXXX` entries that exist for seconds. A `.tmp*`
# entry younger than STRAY_TRANSIENT_MAX_AGE is therefore not a stray, and every candidate
# `find` produced is stat'ed ONCE more before it counts: one that vanished (or was chowned)
# in between is not reported. A real root-owned file (any name, or an old `.tmp*`) still is.
STRAY_TRANSIENT_MAX_AGE=60   # seconds
settle_strays() {   # stdin: candidates from find → stdout: the ones that are really stray
  local -a candidates=() kept=()
  local entry name mtime uid now
  mapfile -t candidates
  now="$(date +%s)"
  for entry in "${candidates[@]}"; do
    name="${entry##*/}"
    if [[ "$name" == .tmp* ]]; then
      mtime="$(stat -c %Y "$entry" 2>/dev/null)" || continue                  # already gone
      [ $((now - mtime)) -ge "${STRAY_TRANSIENT_MAX_AGE:-60}" ] || continue   # still being written
    fi
    uid="$(stat -c %u "$entry" 2>/dev/null)" || continue   # vanished between find and now
    [ "$uid" != "$OWNER_UID" ] || continue                 # chowned in the meantime
    kept+=("$entry")
  done
  if [ ${#kept[@]} -gt 0 ]; then printf '%s\n' "${kept[@]}" 2>/dev/null || true; fi
  return 0
}
find_strays() {   # find_strays <path> [find options, e.g. -maxdepth N] → settled stray list
  local path="$1"
  shift
  find "$path" "$@" ! -user "$OWNER" -print 2>/dev/null | settle_strays
}
stray_files() {   # every file under the owned paths (+ owner caches) not owned by $OWNER
  local path
  for path in "${OWNED_PATHS[@]}"; do
    if [ -e "$ROOT/$path" ]; then find_strays "$ROOT/$path"; fi
  done
  for path in "${OWNER_HOME_PATHS[@]}"; do
    if [ -e "$path" ]; then find_strays "$path" -maxdepth "$OWNER_HOME_SCAN_DEPTH"; fi
  done
  return 0
}
restore_ownership() {   # chown -R only the top-level paths that hold a stray (idempotent)
  local path n=0
  for path in "${OWNED_PATHS[@]/#/$ROOT/}"; do
    if [ -e "$path" ] && [ -n "$(find_strays "$path")" ]; then
      run chown -R "$OWNER:$OWNER_GROUP" "$path"
      n=$((n + 1))
    fi
  done
  for path in "${OWNER_HOME_PATHS[@]}"; do
    if [ -e "$path" ] && [ -n "$(find_strays "$path" -maxdepth "$OWNER_HOME_SCAN_DEPTH")" ]; then
      run chown -R "$OWNER:$OWNER_GROUP" "$path"
      n=$((n + 1))
    fi
  done
  echo "  ownership: $n path(s) repaired"
}
assert_ownership() {    # warn — never fail — on anything still not owned by $OWNER
  local stray
  stray="$(stray_files | head -20)"
  if [ -n "$stray" ]; then
    echo "  WARNING: not owned by $OWNER (the $BACKEND_UNIT service runs as $OWNER) — re-run with --fix-ownership:" >&2
    printf '%s\n' "$stray" | sed 's/^/    /' >&2
  else
    echo "  ${OWNED_PATHS[*]} ${OWNER_HOME_PATHS[*]}: all files owned by $OWNER"
  fi
  return 0
}

# Every git call runs as the checkout owner — root has no safe.directory for
# the ubuntu-owned tree on a UserData host and would die with "dubious ownership".
as_owner git rev-parse --is-inside-work-tree >/dev/null 2>&1 || die "$ROOT is not a readable git checkout for $OWNER"
# Where the Launchpad root sits in the repository: "launchpad/" on a host ("" when the
# repository root is the Launchpad root). Only two things need it — `git status` prints
# repository-relative paths, and `<commit>:<path>` names the Launchpad subtree.
PREFIX="$(as_owner git rev-parse --show-prefix)"
REF_KIND=""
if [ -n "$REF" ]; then
  # a full commit id, or else a tag: an abbreviated id cannot be fetched and a branch
  # name is --branch — a host pinned by --ref must land on ONE commit, the same every time
  if [[ "$REF" =~ ^[0-9a-f]{40}$ ]]; then
    REF_KIND=commit
  else
    # (a leading "-" is a valid ref component to git, and an option to every git command)
    { [[ "$REF" != -* ]] && as_owner git check-ref-format "refs/tags/$REF"; } || die "--ref $REF is neither a full 40-character commit id nor a valid tag name"
    REF_KIND=tag
  fi
  TARGET_NOTE="ref=$REF ($REF_KIND)"
else
  [ -n "$BRANCH" ] || BRANCH="$(as_owner git rev-parse --abbrev-ref HEAD)"
  [ "$BRANCH" != "HEAD" ] || die "this checkout is pinned to a commit (detached HEAD) — name the target: --ref <tag|commit>, or --branch <name>"
  TARGET_NOTE="branch=$BRANCH"
fi
echo "  owner=$OWNER uv=$UV $TARGET_NOTE subdir=${PREFIX:-.} env_name=$LAUNCHPAD_ENV_NAME with_cdk=$WITH_CDK"
if [ "$FIX_OWNERSHIP" = 1 ]; then
  echo "  --fix-ownership: repairing ownership before anything runs as $OWNER"
  restore_ownership
else
  STRAY="$(stray_files | head -5)"
  if [ -n "$STRAY" ]; then
    printf '%s\n' "$STRAY" >&2
    die "files under the checkout are not owned by $OWNER (an earlier update ran as root) — re-run once with --fix-ownership"
  fi
fi
# Before anything changes: a job the restart of step 13 would cut short stops the update here.
if [ "$RESTART" = 0 ]; then
  echo "  jobs in flight: not asked (--no-restart interrupts nothing)"
else
  restart_is_clear ||
    die "$JOBS_WHY — nothing was changed. Wait until it has finished (the console's Agents and System agents pages show it) and run this again; --interrupt-jobs updates and restarts regardless"
fi

# The roles the back end makes carry the environment's permissions boundary: it
# names launchpad-role-boundary-<env> in every CreateRole, and the policy is the host STATE
# stack's (infra/ec2/launchpad-host-state.yaml). The state stack of an environment whose
# roles have no permissions boundary has no such policy — updating the code on top of it would leave every new Agent failing
# at its role. One read of that stack's outputs, nothing is created or changed, and the
# update stops here, before the checkout moves, with what the operator has to do first
# (docs/cn/interfaces/deploy.md §14.4).
require_role_boundary() {
  local region="${LAUNCHPAD_REGION:-${AWS_REGION:-cn-northwest-1}}" stack out
  stack="launchpad-cn-host-state-${LAUNCHPAD_ENV_NAME}"
  if ! out="$(aws cloudformation describe-stacks --stack-name "$stack" --region "$region" \
      --query "Stacks[0].Outputs[?OutputKey=='RoleBoundaryArn'].OutputValue" \
      --output text 2>&1)"; then
    echo "  role boundary: could not read the outputs of $stack in $region:" >&2
    printf '%s\n' "$out" | sed 's/^/    /' >&2
    return 1
  fi
  case "$out" in
    arn:*:iam::*:policy/launchpad-role-boundary-"$LAUNCHPAD_ENV_NAME")
      echo "  role boundary: ${out##*/} (the host state stack's; read only)"
      return 0 ;;
  esac
  echo "  role boundary: $stack has no RoleBoundaryArn output naming this environment's permissions boundary" >&2
  return 1
}
run require_role_boundary ||
  die "this release creates a role only under the environment's permissions boundary, and the host state stack does not have it yet — nothing was changed. From the operator's machine: scripts/host_stack_update.py apply --config C --state S --stack state --current-template, then scripts/role_boundary.py apply --env $LAUNCHPAD_ENV_NAME, then run this again (docs/cn/interfaces/deploy.md §14.4)"

# Where the policy interceptor function is attached to the network is two settings of this
# host: policy_interceptor_subnet_ids (two private subnets) and
# policy_interceptor_security_group_id — the host stack's PolicySubnetIds and
# PolicyInterceptorSecurityGroupId outputs. The back end looks nothing up by tag (the
# subnets may be the operator's own). A host whose config has neither setting would have
# its bootstrap leave the interceptor as it was last published, under a hub that has
# moved on. One read of a local file — it is
# made in a dry run too — nothing is created or changed, and the update stops here, before
# the checkout moves, with what the operator has to do first. The running back end ignores
# settings it does not know, so they are written while it still runs. A host whose
# interceptor is off needs neither (docs/cn/interfaces/deploy.md §8.12).
require_interceptor_network() {
  local config="config/launchpad.yaml" on="" subnets="" group="" from="config/launchpad.yaml"
  case "${LAUNCHPAD_POLICY_GATEWAY_INTERCEPTOR:-}" in 1|true|True|TRUE|yes|on) on=1 ;; esac
  if [ -f "$config" ]; then
    grep -Eq '^policy_gateway_interceptor:[[:space:]]*(true|True|TRUE|yes|on)[[:space:]]*$' "$config" && on=1
    # the file is written by yaml.safe_dump: a block list, or [a, b] on the key's own line
    subnets="$(awk '
      /^policy_interceptor_subnet_ids:/ { inside = 1; line = $0 }
      inside && !/^policy_interceptor_subnet_ids:/ { if ($0 ~ /^[[:space:]]*-[[:space:]]/) line = $0; else { inside = 0; next } }
      inside { while (match(line, /subnet-[0-9a-f]+/)) { found = found (found == "" ? "" : ",") substr(line, RSTART, RLENGTH); line = substr(line, RSTART + RLENGTH) } }
      END { print found }' "$config")"
    group="$(sed -n "s/^policy_interceptor_security_group_id:[[:space:]]*['\"]\{0,1\}\(sg-[0-9a-f]\{1,\}\)['\"]\{0,1\}[[:space:]]*\$/\1/p" "$config" | tail -n 1)"
  fi
  if [ -z "$on" ]; then
    echo "  interceptor network: not asked (the policy interceptor is off on this host)"
    return 0
  fi
  # LAUNCHPAD_-prefixed variables are settings too, and win over the file
  if [ -n "${LAUNCHPAD_POLICY_INTERCEPTOR_SUBNET_IDS:-}" ] || [ -n "${LAUNCHPAD_POLICY_INTERCEPTOR_SECURITY_GROUP_ID:-}" ]; then
    from="the environment"
    subnets="$(printf '%s' "${LAUNCHPAD_POLICY_INTERCEPTOR_SUBNET_IDS:-}" | grep -Eo 'subnet-[0-9a-f]+' | paste -sd, - || true)"
    group="$(printf '%s' "${LAUNCHPAD_POLICY_INTERCEPTOR_SECURITY_GROUP_ID:-}" | grep -Eo '^sg-[0-9a-f]+$' || true)"
  fi
  local missing=""
  [[ "$subnets" =~ ^subnet-[0-9a-f]+,subnet-[0-9a-f]+$ ]] || missing="policy_interceptor_subnet_ids"
  [ -n "$group" ] || missing="${missing:+$missing and }policy_interceptor_security_group_id"
  if [ -n "$missing" ]; then
    echo "  interceptor network: $from does not name $missing" >&2
    return 1
  fi
  echo "  interceptor network: $subnets behind $group ($from; read only)"
}
require_interceptor_network ||
  die "this release attaches the policy interceptor where this host's settings say and looks nothing up by tag, and the settings do not name that network yet — nothing was changed. From the operator's machine, in this release's checkout: scripts/host_interceptor_network.py apply --config C --state S (it writes both settings from the host stack's outputs; the back end that is running ignores them), then run this again (docs/cn/interfaces/deploy.md §8.12)"

# ── 3. lock drift ───────────────────────────────────────────────────────────────
log "3/14 local changes"
# `git status --porcelain` names paths from the repository root, whatever the directory
# it runs in — strip the Launchpad prefix before telling lock drift from a real edit.
DIRTY="$(as_owner git status --porcelain --untracked-files=no -- .)"
if [ -n "$DIRTY" ]; then
  OTHER=""
  while IFS= read -r entry; do
    path="${entry:3}"
    case "${path#"$PREFIX"}" in
      backend/uv.lock|infra/uv.lock) ;;
      *) OTHER+="$entry"$'\n' ;;
    esac
  done <<<"$DIRTY"
  if [ -n "$OTHER" ]; then
    printf '%s' "$OTHER" >&2
    die "local changes besides uv.lock drift — resolve them first (the update never discards real edits)"
  fi
  echo "  discarding uv.lock drift (the committed locks are the only locks a host may run)"
  run as_owner git checkout -- backend/uv.lock infra/uv.lock
else
  echo "  clean"
fi

# ── 4. fetch ────────────────────────────────────────────────────────────────────
# The bundle is the repository the fetch reads. A tag keeps the explicit, non-forced
# refspec: a tag the bundle has on another commit than this host knows it by is refused
# ("would clobber existing tag"), never silently followed. A branch lands where a remote
# would have left it, in origin/<branch>, for the fast-forward of step 5.
case "$REF_KIND" in
  tag) FETCH_WHAT="tag $REF"; FETCH_REFSPEC="refs/tags/$REF:refs/tags/$REF"; TARGET_REV="refs/tags/$REF^{commit}" ;;
  commit) FETCH_WHAT="commit $REF"; FETCH_REFSPEC="$REF"; TARGET_REV="$REF^{commit}" ;;
  *) FETCH_WHAT="branch $BRANCH"; FETCH_REFSPEC="+refs/heads/$BRANCH:refs/remotes/origin/$BRANCH"; TARGET_REV="" ;;
esac
log "4/14 fetch $FETCH_WHAT from $BUNDLE"
if [ "$DRY_RUN" = 1 ]; then
  echo "  (dry run: the bundle is not copied or checked)"
  run as_owner git fetch "$BUNDLE" "$FETCH_REFSPEC"
else
  BUNDLE_STAGE="$(mktemp -d)"   # removed on exit (report_stop)
  chmod 0755 "$BUNDLE_STAGE"    # the owner reads the bundle; root wrote it
  BUNDLE_FILE="$BUNDLE_STAGE/code.bundle"
  region="${LAUNCHPAD_REGION:-${AWS_REGION:-}}"
  if [[ "$BUNDLE" == s3://* ]]; then
    aws s3 cp ${region:+--region "$region"} --only-show-errors "$BUNDLE" "$BUNDLE_FILE" ||
      die "could not copy $BUNDLE (was it sent? platform/buildhost/buildhost.py send-bundle) — nothing was changed"
    aws s3 cp ${region:+--region "$region"} --only-show-errors "$BUNDLE.sha256" "$BUNDLE_FILE.sha256" ||
      die "could not copy $BUNDLE.sha256 — nothing was changed"
  else
    [ -f "$BUNDLE" ] || die "--bundle $BUNDLE is neither an s3:// URI nor a file on this host — nothing was changed"
    [ -f "$BUNDLE.sha256" ] || die "$BUNDLE.sha256 is missing: a bundle comes with its checksum — nothing was changed"
    cp "$BUNDLE" "$BUNDLE_FILE"
    cp "$BUNDLE.sha256" "$BUNDLE_FILE.sha256"
  fi
  expected="$(awk 'NR == 1 {print $1}' "$BUNDLE_FILE.sha256")"
  actual="$(sha256sum "$BUNDLE_FILE" | cut -d' ' -f1)"
  [ -n "$expected" ] || die "$BUNDLE.sha256 is empty — nothing was changed"
  [ "$actual" = "$expected" ] || die "the bundle has SHA-256 $actual, the checksum beside it says $expected — nothing was changed"
  as_owner git fetch "$BUNDLE_FILE" "$FETCH_REFSPEC" ||
    die "$BUNDLE does not carry $FETCH_WHAT (or git refused it, above) — nothing was changed"
fi

# ── 5. pull (fast-forward, or the pinned commit) ────────────────────────────────
OLD="$(as_owner git rev-parse HEAD)"
# The Launchpad subtree of a commit: the same tree id is the same code, byte for byte.
subtree_of() { as_owner git rev-parse --verify -q "$1:${PREFIX%/}" 2>/dev/null || true; }
LP_TREE_OLD="$(subtree_of "$OLD")"
# What the backend RUNS is not what this run moves. An update that moves the
# Launchpad code and ends without a restart (--no-restart, a job in flight — exit 3 —, a
# failure after this step) leaves the old process serving while $OLD already holds the new
# code; comparing this run's two commits then reads "nothing changed" and that process
# would be left serving for good. What the backend runs is on record instead:
# data/backend-tree is what $BACKEND_UNIT was last restarted ON: one line, the Launchpad
# subtree and a digest of what a backend reads when it starts (the files of
# `start_inputs`, below). Step 14 writes it once the restarted backend answered; it is
# removed BEFORE the checkout moves to other code, before every restart, and whenever it
# does not describe what is on disk — so it exists only while the code and the start-up
# configuration on disk are the ones that process was started on, and have been ever since
# (a process imports late, from whatever is on disk by then). No record, or one that
# cannot be read, is "not known" — and not known restarts.
BACKEND_TREE_FILE="data/backend-tree"
BACKEND_TREE=""        # the recorded tree, while the record stands
BACKEND_INPUTS=""      # the recorded digest of the start inputs, while the record stands
BACKEND_RECORDED=0     # 1 = there is a record file (a dry run removes nothing: this says so)
if [ -e "$BACKEND_TREE_FILE" ]; then
  BACKEND_RECORDED=1
  read -r BACKEND_TREE BACKEND_INPUTS _ < <(cat "$BACKEND_TREE_FILE" 2>/dev/null) || true
fi
# What a backend reads ONCE, when it starts — besides the code: its environment file, the
# config the bootstrap writes, and its unit with every drop-in (how it is started, and more
# environment). Steps 9–12c rewrite them "before the restart", and somebody may have edited
# one since the last update: the same code restarted on other values is not the backend
# that is running. (Not the entry CA: the backend builds its TLS context from that file at
# every call to the provider — a replaced CA needs no restart.) Paths as the unit names
# them; the config relative to the checkout, so the digest does not depend on how --root
# was spelled.
start_inputs() {   # one path per line
  local dropin LC_ALL=C   # the drop-ins in one order, whatever the caller's locale
  printf '%s\n' "$ENV_FILE" config/launchpad.yaml "$SYSTEMD_DIR/$BACKEND_UNIT.service"
  for dropin in "$SYSTEMD_DIR/$BACKEND_UNIT.service.d"/*.conf; do
    if [ -e "$dropin" ]; then printf '%s\n' "$dropin"; fi
  done
}
# One sha256 over all of them (path and content digest of each; a file that is absent counts
# as that). Never the content itself, and only the combined digest is kept or printed — the
# env file holds secrets. Empty = one of them cannot be read, which is "not known".
start_inputs_digest() {
  local path line listing=""
  while IFS= read -r path; do
    if [ -e "$path" ]; then
      line="$(sha256sum -- "$path" 2>/dev/null)" || return 0
    else
      line="absent  $path"
    fi
    listing+="$line"$'\n'
  done < <(start_inputs)
  printf '%s' "$listing" | sha256sum | cut -d' ' -f1
}
forget_backend_tree() {   # forget_backend_tree <why>
  [ "$BACKEND_RECORDED" = 1 ] || return 0
  echo "  $1 — $BACKEND_TREE_FILE (tree ${BACKEND_TREE:-unreadable}) is removed until a restart on the code on disk answers (step 14)"
  as_owner_env rm -f "$BACKEND_TREE_FILE" ||
    die "could not remove $BACKEND_TREE_FILE — left in place it could later pass for the code the backend runs; remove it by hand and run this again"
  BACKEND_RECORDED=0
  BACKEND_TREE=""
  BACKEND_INPUTS=""
}
# Twice: here, before this run rewrites anything — a backend started by the first boot of a
# new instance, by a reboot or by hand on values that steps 9–12c then happen to put back
# would otherwise pass — and again in step 13, for what this run changed itself.
keep_backend_tree_with_inputs() {   # keep_backend_tree_with_inputs <digest now> <changed when>
  if [ "$BACKEND_RECORDED" = 1 ] && { [ -z "$1" ] || [ "$BACKEND_INPUTS" != "$1" ]; }; then
    forget_backend_tree "what $BACKEND_UNIT reads when it starts is not what it was restarted with — $2 ($(start_inputs | tr '\n' ' '))"
  fi
}
check_backend_tree_as_found() {   # the record against the host as this run finds it
  if [ "$BACKEND_RECORDED" = 1 ] && { [ -z "$BACKEND_TREE" ] || [ -z "$BACKEND_INPUTS" ]; }; then
    forget_backend_tree "$BACKEND_TREE_FILE cannot be read as a record of a restart (a tree and a digest)"
  fi
  keep_backend_tree_with_inputs "$(start_inputs_digest)" "changed since that restart"
}
# keep_backend_tree_for <commit>, called with the commit this run lands on, before it moves
# there: the record stands only when the checkout holds the recorded tree now and <commit>
# holds it too
keep_backend_tree_for() {
  local tree
  tree="$(subtree_of "$1")"
  if [ -n "$tree" ] && [ "$tree" = "$LP_TREE_OLD" ] && [ "$BACKEND_TREE" = "$tree" ]; then
    return 0
  elif [ -n "$BACKEND_TREE" ] && [ "$BACKEND_TREE" = "$LP_TREE_OLD" ]; then
    forget_backend_tree "this update moves the Launchpad code (tree $LP_TREE_OLD -> ${tree:-unknown}, ${1:0:8})"
  else
    forget_backend_tree "$BACKEND_UNIT was last restarted on other code than the checkout holds (tree ${LP_TREE_OLD:-unknown})"
  fi
}
# ── the policy engine moves with the code (step 9a) ──────────────────────────────────────
# Decided here, before the checkout moves, so that a refusal leaves the host as it was:
# the interceptor step 10 publishes must not find an engine older than the one it was
# written for. engine_plan <commit> compares what the installed engine says it is with the
# version <commit> is written for and, when an artifact was named, fetches and checks it.
ENGINE_CARGO="policy-engine/crates/lp-policy-engine/Cargo.toml"
ENGINE_HAVE=""       # the version the installed engine reports ("" — none installed)
ENGINE_WANT=""       # the version the target commit is written for
ENGINE_TARBALL=""    # the checked artifact, when step 9a installs one
ENGINE_KEY_URI=""
ENGINE_STAGE=""
ENGINE_PLANNED=""    # the commit the engine was checked for
ENGINE_EARLIER=0     # 1 = the artifact is an EARLIER engine: installed after the bootstrap
ENGINE_UNPLANNED=0   # 1 = a dry run that could not know the target's engine
ENGINE_NOTE=""       # for the summary
engine_reports() {   # engine_reports <binary>: the version it says it is, or nothing
  "$1" version 2>/dev/null | sed -n 's/.*"engine" *: *"\([^"]*\)".*/\1/p' | head -n 1
}
engine_older() {     # engine_older <a> <b>: a is an earlier version than b
  [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | head -n 1)" = "$1" ]
}
engine_plan() {
  local commit="$1" name region
  if [ ! -e "$ENGINE_BIN" ]; then
    [ -z "$ENGINE_ARTIFACT" ] || die "--engine-artifact was given, but this host has no policy engine ($ENGINE_BIN) — the first install is scripts/install_policy_host.sh; nothing was changed"
    echo "  policy engine: none installed on this host ($ENGINE_BIN) — nothing to update"
    return 0
  fi
  ENGINE_HAVE="$(engine_reports "$ENGINE_BIN" || true)"
  [ -n "$ENGINE_HAVE" ] || die "the policy engine on this host ($ENGINE_BIN) does not say its version (\`$ENGINE_BIN version\`) — an update must know what it leaves the interceptor talking to; nothing was changed"
  ENGINE_WANT="$(as_owner git show "$commit:${PREFIX}$ENGINE_CARGO" 2>/dev/null | sed -n 's/^version *= *"\(.*\)"$/\1/p' | head -n 1 || true)"
  [ -n "$ENGINE_WANT" ] || die "cannot read the policy engine version ${commit:0:8} is written for (${PREFIX}$ENGINE_CARGO) — nothing was changed"
  # release numbers only: `0.2.0-rc1` sorts AFTER `0.2.0` and would pass for the newer one
  [[ "$ENGINE_HAVE" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "the policy engine on this host reports '$ENGINE_HAVE', which is not a release version (N.N.N) — nothing was changed"
  [[ "$ENGINE_WANT" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "${commit:0:8} is written for policy engine '$ENGINE_WANT', which is not a release version (N.N.N) — nothing was changed"
  ENGINE_PLANNED="$commit"
  if [ -z "$ENGINE_ARTIFACT" ]; then
    if [ "$ENGINE_HAVE" = "$ENGINE_WANT" ]; then
      echo "  policy engine: $ENGINE_HAVE on this host, and ${commit:0:8} is written for it — unchanged"
    elif engine_older "$ENGINE_HAVE" "$ENGINE_WANT"; then
      die "the policy engine on this host is $ENGINE_HAVE and ${commit:0:8} is written for $ENGINE_WANT: its interceptor (republished in step 10) must not run against the older engine. Pass --engine-artifact <s3-uri|file of launchpad-policy-engine-$ENGINE_WANT-aarch64.tar.gz> --engine-sha256 <its sha256> (build: make policy-engine-artifact; deploy.md §8.1). Nothing was changed"
    else
      echo "  policy engine: $ENGINE_HAVE stays — ${commit:0:8} is written for the earlier $ENGINE_WANT, whose interceptor and hub this engine serves (pass --engine-artifact to put $ENGINE_WANT back as well)"
    fi
    return 0
  fi
  name="launchpad-policy-engine-$ENGINE_WANT-aarch64.tar.gz"
  [ "${ENGINE_ARTIFACT##*/}" = "$name" ] || die "--engine-artifact ${ENGINE_ARTIFACT##*/} is not the artifact ${commit:0:8} is written for ($name) — nothing was changed"
  if engine_older "$ENGINE_WANT" "$ENGINE_HAVE"; then
    ENGINE_EARLIER=1
    echo "  policy engine: $ENGINE_HAVE on this host, ${commit:0:8} is written for the EARLIER $ENGINE_WANT — step 10a installs $name, after the bootstrap has published that release's interceptor"
  else
    echo "  policy engine: $ENGINE_HAVE on this host, ${commit:0:8} is written for $ENGINE_WANT — step 9a installs $name"
  fi
  if [ "$DRY_RUN" = 1 ]; then
    echo "  (dry run: the artifact is not fetched or checked)"
    return 0
  fi
  ENGINE_STAGE="$(mktemp -d)"   # removed on exit (report_stop)
  ENGINE_TARBALL="$ENGINE_STAGE/$name"
  region="${LAUNCHPAD_REGION:-${AWS_REGION:-}}"
  if [[ "$ENGINE_ARTIFACT" == s3://* ]]; then
    aws s3 cp ${region:+--region "$region"} --only-show-errors "$ENGINE_ARTIFACT" "$ENGINE_TARBALL" ||
      die "could not fetch $ENGINE_ARTIFACT — nothing was changed"
  else
    [ -f "$ENGINE_ARTIFACT" ] || die "--engine-artifact $ENGINE_ARTIFACT is neither an s3:// URI nor a file on this host — nothing was changed"
    cp "$ENGINE_ARTIFACT" "$ENGINE_TARBALL"
  fi
  [ -s "$ENGINE_TARBALL" ] || die "$ENGINE_ARTIFACT arrived empty — nothing was changed"
  echo "$ENGINE_SHA256  $ENGINE_TARBALL" | sha256sum --check --quiet >/dev/null 2>&1 ||
    die "the sha256 of $ENGINE_ARTIFACT is not --engine-sha256 $ENGINE_SHA256 — nothing was changed"
  # where the engine's key is kept: the bucket and the gateway of this environment, as the
  # hub's settings name them (what scripts/install_policy_host.sh asks at the first install)
  ENGINE_KEY_URI="$(cd backend && as_owner_env "$UV" run --frozen python -c \
    'from app.core.config import get_settings; s = get_settings(); print("s3://" + s.resources["artifacts_bucket"] + "/policy/gateway/" + s.resources["gateway_id"] + "/engine-key")' 2>/dev/null | tail -n 1 || true)"
  [[ "$ENGINE_KEY_URI" =~ ^s3://[^/]+/policy/gateway/[^/]+/engine-key$ ]] ||
    die "the hub's settings do not name the engine key (artifacts bucket and gateway id) — nothing was changed"
}

if [ -n "$REF" ]; then
  log "5/14 check out $REF_KIND $REF"
  check_backend_tree_as_found
  # After a real fetch the ref always resolves. A dry run fetched nothing: it plans against
  # the ref when the repository already has it and says so when it does not.
  NEW="$(as_owner git rev-parse --verify -q "$TARGET_REV" 2>/dev/null || true)"
  if [ -z "$NEW" ]; then
    [ "$DRY_RUN" = 1 ] || die "$REF_KIND $REF did not resolve to a commit after the fetch"
    echo "  (dry run: $REF_KIND $REF is not in this repository yet — the real run fetches it from the bundle; planning as if nothing changed)"
    NEW="$OLD"
    ENGINE_UNPLANNED=1
    echo "  policy engine: not planned — which engine $REF is written for is known once it is fetched (the real run checks it before the checkout moves)"
    keep_backend_tree_for "$NEW"
    run as_owner git -c advice.detachedHead=false checkout --detach "$REF"
  else
    engine_plan "$NEW"             # before the code moves: a refusal changes nothing
    keep_backend_tree_for "$NEW"   # before the code moves
    run as_owner git -c advice.detachedHead=false checkout --detach "$NEW"
  fi
  if [ "$NEW" = "$OLD" ]; then
    echo "  already at $NEW"
  elif as_owner git merge-base --is-ancestor "$OLD" "$NEW" 2>/dev/null; then
    echo "  forward: $REF is ahead of the commit this host was on"
  else
    # an ancestor of the old commit, or history this (shallow) repository cannot relate
    if as_owner git merge-base --is-ancestor "$NEW" "$OLD" 2>/dev/null; then
      echo "  ROLLBACK: $REF is BEHIND the commit this host was on"
    else
      echo "  SWITCH: $REF is not a descendant of the commit this host was on"
    fi
    echo "  what goes back: the code, its dependencies (step 6) and the console bundle (step 7)"
    echo "  what does NOT: data/launchpad.db keeps every row and schema change the newer version wrote"
    echo "    (there is no copy of it from before: nothing backs the ledger up — deploy.md §12.3),"
    echo "    and AWS resources the newer version created or changed stay as they are —"
    echo "    CDK-owned differences are listed below and applied only with --with-cdk"
  fi
else
  log "5/14 fast-forward"
  check_backend_tree_as_found
  # What `--ff-only` lands: the tip the fetch left in origin/<branch> when that tip is a
  # fast-forward of HEAD, otherwise nothing moves (HEAD -> HEAD). Known before the merge, so
  # the record of what the backend runs is settled before the code moves; a dry
  # run plans against the same commit, so its changed-file set (CDK-owned files included)
  # matches the real run.
  NEW="$(as_owner git rev-parse --verify -q "refs/remotes/origin/$BRANCH^{commit}" 2>/dev/null || true)"
  if [ -z "$NEW" ] || ! as_owner git merge-base --is-ancestor "$OLD" "$NEW" 2>/dev/null; then NEW="$OLD"; fi
  engine_plan "$NEW"             # before the code moves: a refusal changes nothing
  keep_backend_tree_for "$NEW"   # before the code moves
  run as_owner git merge --ff-only "origin/$BRANCH"
  if [ "$DRY_RUN" = 1 ]; then
    [ "$NEW" = "$OLD" ] || echo "  (dry run: planning against the fetched origin/$BRANCH tip)"
  else
    NEW="$(as_owner git rev-parse HEAD)"
    keep_backend_tree_for "$NEW"   # the planned commit, unless origin/<branch> moved under the merge
  fi
fi
# --relative: paths as seen from the Launchpad root, and only the ones under it — the
# checks below (`^frontend/package…`, CDK_PATHS) are written that way, and a change in
# coa/ is not a Launchpad change.
CHANGED="$(as_owner git diff --name-only --no-renames --relative "$OLD" "$NEW" 2>/dev/null || true)"
echo "  $OLD -> $NEW ($(printf '%s\n' "$CHANGED" | grep -c . || true) files)"
changed() { [ "$FULL" = 1 ] || printf '%s\n' "$CHANGED" | grep -qE "$1"; }
# The repository's commit id moves for COA-only changes too. Whether LAUNCHPAD changed is
# what its subtree says.
LP_TREE="$(subtree_of "$NEW")"
BACKEND_CURRENT=0   # 1 = no restart: this run moved no Launchpad code and the backend runs it
if [ "$OLD" != "$NEW" ] && [ -n "$LP_TREE" ] && [ "$LP_TREE" = "$LP_TREE_OLD" ] && [ "$FULL" != 1 ]; then
  if [ "$BACKEND_TREE" = "$LP_TREE" ]; then   # (LP_TREE is not empty here)
    BACKEND_CURRENT=1
    echo "  ${PREFIX:-the checkout} is identical in both commits (tree $LP_TREE) and is what $BACKEND_UNIT was last restarted on — only files outside it changed; no restart, unless what the backend reads when it starts has changed (step 13)"
  else
    echo "  ${PREFIX:-the checkout} is identical in both commits (tree $LP_TREE), but there is no record of the tree $BACKEND_UNIT was last restarted on ($BACKEND_TREE_FILE): it was removed above, an earlier update ended without a restart, or this script never restarted the backend on this host — step 13 restarts"
  fi
fi

# CDK-owned changes are applied by step 9 ONLY — say so now, loudly, when the
# flag is missing. Never an abort: code, deps, dist, bootstrap and the restart stay valid.
CDK_CHANGED="$(as_owner git diff --name-only --no-renames --relative "$OLD" "$NEW" -- "${CDK_PATHS[@]}" 2>/dev/null || true)"
CDK_N="$(printf '%s\n' "$CDK_CHANGED" | grep -c . || true)"
cdk_pending_warning() {   # stdout; the caller sends a second copy to stderr
  printf '  WARNING: CDK-owned files changed in %s..%s but --with-cdk was not given — these are NOT applied:\n' "$OLD" "$NEW"
  printf '%s\n' "$CDK_CHANGED" | sed 's/^/    /'
  printf '  re-run with --with-cdk (deploy.md §8.1 "CDK-owned paths and --with-cdk")\n'
}
if [ "$CDK_N" -gt 0 ]; then
  if [ "$WITH_CDK" = 1 ]; then
    echo "  cdk: $(plural "$CDK_N" "CDK-owned file") changed — step 9 deploys"
  else
    cdk_pending_warning
    cdk_pending_warning >&2
  fi
else
  echo "  cdk: no CDK-owned changes (${CDK_PATHS[*]})"
fi
# What an earlier PLAIN update skipped stays pending in data/cdk-pending (one
# "<old>..<new> <path>" line per file) until a --with-cdk run applies it — the <old>..<new>
# diff of a later plain update no longer contains those files, so it alone would forget them
# while the stacks still drift. Reported on every update; only a successful step 9 clears it.
CDK_PENDING_FILE="$ROOT/data/cdk-pending"
CARRIED="$(grep -v '^[[:space:]]*$' "$CDK_PENDING_FILE" 2>/dev/null || true)"
CARRIED_N="$(printf '%s\n' "$CARRIED" | grep -c . || true)"
carried_warning() {   # stdout; the caller sends a second copy to stderr
  printf '  WARNING: CDK-owned changes skipped by an earlier plain update are still NOT applied (data/cdk-pending):\n'
  printf '%s\n' "$CARRIED" | sed 's/^/    /'
  printf '  re-run with --with-cdk\n'
}
if [ "$CARRIED_N" -gt 0 ]; then
  if [ "$WITH_CDK" = 1 ]; then
    echo "  cdk: step 9 applies $(plural "$CARRIED_N" "carried CDK-owned file") from data/cdk-pending too"
  else
    carried_warning
    carried_warning >&2
  fi
fi
if [ "$CDK_N" -gt 0 ] && [ "$WITH_CDK" != 1 ]; then
  while IFS= read -r path; do
    [ -n "$path" ] || continue
    as_owner_env sh -c 'mkdir -p "$(dirname "$2")" && printf "%s\n" "$1" >> "$2"' _ "$OLD..$NEW $path" "$CDK_PENDING_FILE"
  done <<<"$CDK_CHANGED"
fi

# ── 6. dependencies ─────────────────────────────────────────────────────────────
log "6/14 dependencies (uv sync --frozen · npm ci on package-lock change; as $OWNER; $CACHE_NOTE)"
for project in backend infra; do
  # `--frozen` installs the lock without checking it, so a stale lock would
  # install the OLD set silently — check it against pyproject.toml first (read-only, no index)
  if [ -f scripts/uv_lock_fresh.py ]; then
    python3 -I scripts/uv_lock_fresh.py "$project" \
      || die "$project: the committed uv.lock is stale against pyproject.toml — run \`uv lock\` on a dev machine, commit, and update again (never \`uv lock\` on a host)"
  else
    echo "  $project: no scripts/uv_lock_fresh.py in this checkout — lock freshness not checked"
  fi
  if ! (cd "$project" && as_owner_env "$UV" sync --frozen); then
    die "$project: uv sync --frozen failed — see the uv error above; a lock change belongs on a dev machine (\`uv lock\`, commit, update again — never \`uv lock\` on a host)"
  fi
done
if changed '^frontend/package(-lock)?\.json$' || [ ! -d frontend/node_modules ]; then
  (cd frontend && as_owner_env npm ci --no-audit --no-fund)
else
  echo "  frontend deps unchanged"
fi

# ── 7. frontend build ───────────────────────────────────────────────────────────
# The decision is made from what dist/ was BUILT FROM (the stamp every
# build writes), never from this run's fast-forward range — a dist/ restored by hand from
# an older pin has an empty range and would otherwise survive the update.
log "7/14 frontend build (as $OWNER; $CACHE_NOTE)"
STAMP="frontend/dist/.launchpad-build"
REBUILD_REASON="" BUILT_FROM=""
decide_frontend_build() {   # sets REBUILD_REASON (empty = keep dist/) and BUILT_FROM
  if [ "$FULL" = 1 ]; then REBUILD_REASON="--full"; return; fi
  if [ ! -d frontend/dist ]; then REBUILD_REASON="no frontend/dist yet"; return; fi
  if [ ! -f "$STAMP" ]; then
    REBUILD_REASON="dist/ carries no .launchpad-build stamp (built by an older release or by hand)"; return
  fi
  BUILT_FROM="$(tr -d '[:space:]' <"$STAMP")"
  if ! as_owner git cat-file -e "${BUILT_FROM}^{commit}" 2>/dev/null; then
    REBUILD_REASON="dist/ was built from unknown commit '${BUILT_FROM}'"; return
  fi
  if [ "$BUILT_FROM" != "$NEW" ] && ! as_owner git diff --quiet --no-renames "$BUILT_FROM" "$NEW" -- frontend/; then
    REBUILD_REASON="dist/ was built from ${BUILT_FROM:0:8}; frontend/ changed since (HEAD ${NEW:0:8})"
  fi
}
decide_frontend_build
if [ -n "$REBUILD_REASON" ]; then
  echo "  rebuilding frontend/dist: $REBUILD_REASON"
  (cd frontend && as_owner_env npm run build)
  if [ "$DRY_RUN" = 1 ]; then
    printf '  + printf %s | as_owner_env tee %s\n' "$NEW" "$STAMP"
  else
    printf '%s\n' "$NEW" | as_owner_env tee "$STAMP" >/dev/null
  fi
  BUILT_FROM="$NEW"   # dist/ now matches HEAD (data/build-info.json below says so)
  restore_ownership   # safety net — nothing should be stray now that npm ran as $OWNER
else
  echo "  frontend/dist built from ${BUILT_FROM:0:8} (frontend/ unchanged since) — keeping dist/"
fi
# The commit of the checkout, for the backend to read when it starts — `GET
# /api/health` serves `build: {sha, built_at}` as the process read it then
# (services/build_info.py), so a demo video's `recorded_version` can be checked
# against the running console, and a backend this update does not restart never reports a
# commit it does not run. Written on EVERY update, as the owner (the backend, User=$OWNER,
# must be able to rewrite data/).
BUILD_INFO="data/build-info.json"
BUILD_INFO_JSON="$(printf '{"sha": "%s", "built_at": "%s", "branch": "%s", "ref": "%s", "tree": "%s", "dist_built_from": "%s"}' \
  "$NEW" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$BRANCH" "$REF" "$LP_TREE" "${BUILT_FROM:-$NEW}")"
if [ "$DRY_RUN" = 1 ]; then
  printf '  + printf %s | as_owner_env tee %s\n' "'$BUILD_INFO_JSON'" "$BUILD_INFO"
else
  printf '%s\n' "$BUILD_INFO_JSON" | as_owner_env tee "$BUILD_INFO" >/dev/null
fi

# ── 8. verify (opt-in) ──────────────────────────────────────────────────────────
log "8/14 verify"
if [ "$VERIFY" = 1 ]; then
  as_owner_env env -u AWS_REGION -u AWS_DEFAULT_REGION -u LAUNCHPAD_REGION make verify
else
  echo "  skipped (--verify to run make verify before restarting)"
fi

# ── 9. cdk (opt-in) ─────────────────────────────────────────────────────────────
cdk_context_args() {
  # Mirrors app.services.bootstrap.cdk_context_args: "k=v,k2=v2" → repeated --context,
  # plus env_name, which is ALWAYS passed (the CDK app refuses to synthesize without
  # it); a conflicting value is refused.
  local raw="${LAUNCHPAD_CDK_CONTEXT:-}" env_name="$LAUNCHPAD_ENV_NAME" have_env=0 pair
  local -a pairs=() args=()
  IFS=',' read -ra pairs <<<"$raw"
  for pair in "${pairs[@]}"; do
    pair="${pair// /}"
    [ -n "$pair" ] || continue
    case "$pair" in
      env_name=*)
        have_env=1
        [ "${pair#env_name=}" = "$env_name" ] || die "LAUNCHPAD_CDK_CONTEXT carries $pair but LAUNCHPAD_ENV_NAME is '${env_name}' — make the two agree (scripts/bootstrap.py refuses the same mismatch)"
        ;;
    esac
    args+=(--context "$pair")
  done
  if [ "$have_env" = 0 ]; then args+=(--context "env_name=$env_name"); fi
  printf '%s\n' "${args[@]}"
}
log "9/14 cdk"
if [ "$WITH_CDK" = 1 ]; then
  if [ "$CDK_N" -gt 0 ]; then
    echo "  cdk: $(plural "$CDK_N" "CDK-owned file") changed — deploying"
  else
    echo "  cdk: no CDK-owned changes — deploy is a no-op (still run: a drifted/missing stack is applied)"
  fi
  # captured first: a `die` inside a process substitution would only end that subshell
  CTX_RAW="$(cdk_context_args)" || exit 1
  CTX=()
  if [ -n "$CTX_RAW" ]; then mapfile -t CTX <<<"$CTX_RAW"; fi
  CDK_REGION="${LAUNCHPAD_REGION:-${AWS_REGION:-cn-northwest-1}}"
  # The CDK CLI pin and the account's shared bootstrap stack — infra/ec2/cdk-cli.sh, the
  # same file the first boot sources. The stack is only READ: this host never runs
  # `cdk bootstrap`, so a missing or too-old stack stops the update here with what the
  # operator has to do. The CLI is installed (as root, a global npm install) only when the
  # one on PATH is not the pinned version — a host that predates a pin change.
  CDK_LIB="$ROOT/infra/ec2/cdk-cli.sh"
  [ -f "$CDK_LIB" ] || die "no infra/ec2/cdk-cli.sh in this checkout — the CDK CLI pin and the bootstrap-stack check live there"
  # shellcheck source=/dev/null
  . "$CDK_LIB"
  echo "  cdk bootstrap stack + cli (infra/ec2/cdk-cli.sh; read-only — never \`cdk bootstrap\` from a host)"
  run require_cdk_toolkit "$CDK_REGION" \
    || die "the CDK bootstrap stack check failed for $CDK_REGION — nothing was deployed; see above"
  if ! require_cdk_cli 2>/dev/null; then
    echo "  cdk cli: $(cdk_cli_version | grep . || echo "not installed") -> $LAUNCHPAD_CDK_CLI_VERSION (the pin in infra/ec2/cdk-cli.sh)"
    install_cdk_cli run
    if [ "$DRY_RUN" != 1 ]; then
      require_cdk_cli || die "the cdk on PATH is still not $LAUNCHPAD_CDK_CLI_VERSION after the install — nothing was deployed"
    fi
  fi
  # Fail fast BEFORE the (~16 min) deploy when this host's ops role cannot
  # assume the memory admin role — the memory stage in step 10 could only degrade with
  # the same reason. The check prints its own `memory-admin precondition:` line.
  echo "  memory-admin precondition (scripts/bootstrap.py --check-memory-admin)"
  (cd backend && as_owner_env "$UV" run --frozen python ../scripts/bootstrap.py --check-memory-admin) \
    || die "memory-admin precondition failed — this host's ops role cannot assume launchpad-memory-admin-${CDK_REGION}-${LAUNCHPAD_ENV_NAME}; update the EC2 stack to the current template (MemoryAdminAssume; deploy.md §8.2/§8.3) and re-run --with-cdk"
  (cd infra && as_owner_env env CDK_DEFAULT_REGION="$CDK_REGION" "$UV" run --frozen cdk deploy --all --require-approval never "${CTX[@]}")
  # Everything pending is applied now (the deploy above ran every stack)
  as_owner_env rm -f "$CDK_PENDING_FILE"
elif [ "$CDK_N" -gt 0 ]; then
  echo "  skipped — $(plural "$CDK_N" "CDK-owned file") changed in $OLD..$NEW and NOT applied (WARNING in step 5); pass --with-cdk"
  if [ "$CARRIED_N" -gt 0 ]; then echo "  + $(plural "$CARRIED_N" "carried CDK-owned file") still NOT applied (data/cdk-pending)"; fi
elif [ "$CARRIED_N" -gt 0 ]; then
  echo "  skipped — $(plural "$CARRIED_N" "carried CDK-owned file") still NOT applied (data/cdk-pending); pass --with-cdk"
else
  echo "  skipped — no CDK-owned changes; infra/ changes are NOT applied by bootstrap; pass --with-cdk"
fi

# ── 9a. policy engine ───────────────────────────────────────────────
# Before the bootstrap: its policy-interceptor stage publishes this checkout's interceptor,
# and that one must find the engine it was written for. An EARLIER engine goes in after the
# bootstrap (10a), for the same reason the other way round.
engine_install() {
  local previous="$ENGINE_STAGE/engine-before" shards region now
  [ "$(as_owner git rev-parse HEAD)" = "$NEW" ] || die "the checkout is not at ${NEW:0:8} — the engine is not installed"
  cp -p "$ENGINE_BIN" "$previous" || die "could not keep a copy of the installed policy engine — nothing was installed"
  # The installer replaces the binary BEFORE it fetches the key and restarts the shards:
  # when it fails, the new file is on disk and old processes may still serve. The file is
  # what this script and the bootstrap ask next time, so it must never say more than the
  # shards were restarted on: the previous binary goes back.
  engine_put_back() {
    install -m 0755 "$previous" "$ENGINE_BIN.before" && mv -f "$ENGINE_BIN.before" "$ENGINE_BIN" &&
      echo "host-update: the previous policy engine binary ($ENGINE_HAVE) was put back on disk" >&2 ||
      echo "host-update: WARNING: the previous policy engine binary could NOT be put back — $ENGINE_BIN may report a version the shards do not run; reinstall the engine before any update or bootstrap" >&2
  }
  shards="$(sed -n 's/^LP_ENGINE_SHARDS=\([0-9][0-9]*\)$/\1/p' "$ENGINE_ENV" 2>/dev/null | tail -n 1 || true)"
  region="${LAUNCHPAD_REGION:-${AWS_REGION:-}}"
  echo "  installing $ENGINE_WANT over $ENGINE_HAVE (policy-engine/packaging/install.sh; rolling restart of ${shards:-the default number of} shards)"
  if ! bash "$ROOT/policy-engine/packaging/install.sh" --tarball "$ENGINE_TARBALL" --sha256 "$ENGINE_SHA256" \
    --key-s3-uri "$ENGINE_KEY_URI" ${shards:+--shards "$shards"} ${region:+--region "$region"}; then
    engine_put_back
    die "the policy engine did not install (the installer's message is above) — $1. Shards the installer already restarted run $ENGINE_WANT until they are restarted again; run this update again with the artifact"
  fi
  now="$(engine_reports "$ENGINE_BIN" || true)"
  if [ "$now" != "$ENGINE_WANT" ]; then
    # The installer finished: every shard was restarted on what the artifact held, and the
    # file says so. It stays — putting the previous binary back would make the file report
    # an engine the shards no longer run.
    die "the installed policy engine reports ${now:-no version}, not the $ENGINE_WANT ${NEW:0:8} is written for — $1. The shards now run what the artifact held; run this update again with the right artifact"
  fi
  ENGINE_NOTE=" · engine: $ENGINE_HAVE -> $now"
  echo "  policy engine: $now"
}
log "9a/14 policy engine"
if [ -n "$ENGINE_HAVE" ] && [ "$DRY_RUN" != 1 ] && [ "$NEW" != "$ENGINE_PLANNED" ]; then
  # (a fast-forward lands on whatever origin/<branch> is when the merge runs)
  die "the checkout landed on ${NEW:0:8}, not on ${ENGINE_PLANNED:0:8} the policy engine was checked for — the interceptor is NOT republished and the backend is NOT restarted; run this update again"
fi
if [ "$ENGINE_UNPLANNED" = 1 ]; then
  echo "  not planned (step 5)"
elif [ -z "$ENGINE_HAVE" ]; then
  echo "  skipped — no policy engine on this host"
elif [ -z "$ENGINE_ARTIFACT" ]; then
  echo "  skipped — $ENGINE_HAVE stays (step 5)"
elif [ "$ENGINE_EARLIER" = 1 ]; then
  echo "  the earlier engine $ENGINE_WANT is installed after the bootstrap (step 10a)"
elif [ "$DRY_RUN" = 1 ]; then
  run bash "$ROOT/policy-engine/packaging/install.sh" --tarball "<the fetched artifact>" --sha256 "$ENGINE_SHA256" --key-s3-uri "<the engine key of this gateway>"
else
  engine_install "the interceptor is NOT republished and the backend is NOT restarted: this host still runs the interceptor and the backend of ${OLD:0:8}"
fi

# ── 10. bootstrap ───────────────────────────────────────────────────────────────
log "10/14 bootstrap (--skip-cdk; idempotent; as $OWNER; $CACHE_NOTE)"
[ "$DRY_RUN" = 1 ] || LEDGER_OPENED=1   # from here on the ledger is the new code's (report_stop)
(cd backend && as_owner_env "$UV" run --frozen python ../scripts/bootstrap.py --skip-cdk)
restore_ownership       # safety net — the bootstrap ran as $OWNER too

# ── 10a. policy engine, when it is an EARLIER one ───────────────────────────────────────
# The interceptor of the earlier release is published now; only then may its engine follow.
if [ "$ENGINE_EARLIER" = 1 ]; then
  log "10a/14 policy engine (the earlier $ENGINE_WANT, after its interceptor)"
  if [ "$DRY_RUN" = 1 ]; then
    run bash "$ROOT/policy-engine/packaging/install.sh" --tarball "<the fetched artifact>" --sha256 "$ENGINE_SHA256" --key-s3-uri "<the engine key of this gateway>"
  else
    engine_install "the interceptor of ${NEW:0:8} is published and still talks to engine $ENGINE_HAVE, which serves it; the backend is NOT restarted"
  fi
fi

# ── 11. ownership check ─────────────────────────────────────────────────────────
log "11/14 ownership check ($OWNER on ${OWNED_PATHS[*]} (data incl. builds, .uv-cache, .npm-cache) ${OWNER_HOME_PATHS[*]})"
assert_ownership

# ── 12. nginx site ──────────────────────────────────────────────────────────────
# A site without the /assets/ rule serves index.html (200, text/html)
# for a content-hashed chunk that a rebuild removed, and an open tab then fails to load the
# page it navigates to. The whole refresh (render → compare → install → nginx -t → reload,
# with the .prev rollback and the never-abort semantics) is `refresh_nginx_site` in
# infra/ec2/nginx-site.sh — one source of truth with bootstrap-host.sh, and unit-tested
# with fake nginx/systemctl/install in infra/tests/test_nginx_site.py. `run` is the hook
# every root-run command goes through, so --dry-run prints the plan and writes nothing.
log "12/14 nginx site ($NGINX_SITE)"
NGINX_LIB="$ROOT/infra/ec2/nginx-site.sh"
[ -f "$NGINX_LIB" ] || die "no infra/ec2/nginx-site.sh in this checkout — the nginx site is rendered from it; the services were not restarted"
# shellcheck source=/dev/null
. "$NGINX_LIB"
# the data pages' runtime configuration and COA entry origin, before the site that
# forwards to it is rendered (infra/ec2/data-pages.sh; never aborts the update)
DATA_PAGES_LIB="$ROOT/infra/ec2/data-pages.sh"
if [ -f "$DATA_PAGES_LIB" ] && [ -f "$NGINX_SITE" ]; then
  # shellcheck source=/dev/null
  . "$DATA_PAGES_LIB"
  refresh_data_pages "$ENV_FILE" "$NGINX_DATA_PAGES_DIR" run
fi
refresh_nginx_site "$NGINX_SITE" "$ROOT/frontend/dist" run

# ── 12a. console certificate ────────────────────────────────────────────────────
# A unified sign-in host serves the certificate the entry CA issued for it; the identity
# stack renews it in Secrets Manager and this is where the host picks the renewal up
# (fetch → check the pair → replace → nginx -t → reload, only when it changed; never
# aborts the update): `refresh_entry_tls_cert` in infra/ec2/entry-tls-refresh.sh.
log "12a/14 console certificate ($ENV_FILE LAUNCHPAD_CONSOLE_TLS_SECRET → $TLS_DIR)"
TLS_LIB="$ROOT/infra/ec2/entry-tls-refresh.sh"
if [ ! -f "$TLS_LIB" ]; then
  echo "  skipped — no infra/ec2/entry-tls-refresh.sh in this checkout"
else
  # shellcheck source=/dev/null
  . "$TLS_LIB"
  refresh_entry_tls_cert "$ENV_FILE" "$TLS_DIR" run
  # … and the CA's own certificate, after the certificate it must have issued: a replaced
  # CA reaches the copy the backend and nginx trust (never aborts the update either)
  if declare -F refresh_entry_ca >/dev/null; then
    refresh_entry_ca "$ENV_FILE" "$ENTRY_CA_FILE" "$TLS_DIR" run
  fi
fi

# ── 12b. public origin ──────────────────────────────────────────────────────────
# Refreshed BEFORE the restart so the backend comes up with the right 3LO
# return URL. Numbered 12b to keep the 1..14 step labels stable for operators and tests.
log "12b/14 public origin ($ENV_FILE LAUNCHPAD_PUBLIC_BASE_URL ← IMDSv2 public-ipv4)"
refresh_public_base_url "$ENV_FILE"

# ── 12c. uv frozen ──────────────────────────────────────────────────────────────
# Before the restart, so the restarted service already runs frozen.
log "12c/14 uv frozen ($ENV_FILE UV_FROZEN=1 · $BACKEND_UNIT ExecStart \`uv run --frozen\`)"
ensure_uv_frozen_env "$ENV_FILE"
ensure_uv_frozen_unit "$BACKEND_UNIT"

# ── 13. restart ─────────────────────────────────────────────────────────────────
log "13/14 restart"
INPUTS_NOW="$(start_inputs_digest)"   # as the backend finds them, should it be restarted now
keep_backend_tree_with_inputs "$INPUTS_NOW" "changed by this update"
if [ -z "$BACKEND_TREE" ]; then BACKEND_CURRENT=0; fi   # no record left: nothing is known
RESTART_BLOCKED=0
if [ "$RESTART" = 1 ] && [ "$BACKEND_CURRENT" = 1 ]; then
  RESTART=0
  echo "  skipped — ${PREFIX:-the checkout} is identical in $OLD and $NEW (tree $LP_TREE) and $BACKEND_UNIT was last restarted on that tree, with what it reads when it starts unchanged since: the running backend already runs this code"
  if [ "$DRY_RUN" = 1 ]; then
    echo "  (dry run: nothing was changed, so this is the plan as the files stand — the real run restarts if steps 9–12c change the env file, the config or the unit)"
  fi
elif [ "$RESTART" = 1 ] && ! restart_is_clear; then
  # asked again: a deploy or repair may have started while the update ran
  RESTART=0
  RESTART_BLOCKED=1
  echo "  NOT restarted — $JOBS_WHY. The checkout is updated; $BACKEND_UNIT still runs the previous code." >&2
  echo "  When the job has finished, run this same command again (it restarts), or: systemctl restart $BACKEND_UNIT. --interrupt-jobs restarts regardless" >&2
elif [ "$RESTART" = 1 ]; then
  # from here until the new process answers (step 14) nothing is known about what runs
  forget_backend_tree "$BACKEND_UNIT is being restarted"
  # the unit and drop-ins as they are on disk — the ones just digested — not the copy systemd
  # loaded before somebody edited them
  run systemctl daemon-reload
  run systemctl restart "$BACKEND_UNIT"
  [ "$DRY_RUN" = 1 ] || BACKEND_RESTARTED=1
elif [ -n "$BACKEND_TREE" ] && [ "$BACKEND_TREE" = "$LP_TREE" ]; then
  echo "  skipped (--no-restart)"
else
  echo "  skipped (--no-restart) — nothing records that $BACKEND_UNIT was restarted on this code (tree ${LP_TREE:-unknown}) and the configuration now on disk: the next update without --no-restart restarts it, whatever that update changes"
fi

# ── 14. health ──────────────────────────────────────────────────────────────────
# The backend that answers here is the one step 13 started, on the code now on disk: that is
# what data/backend-tree records (step 5 reads it at the next update). Never written for a
# restart that was skipped, blocked, or did not come up — and step 13 removed the earlier
# record before restarting, so a backend that does not come up leaves none.
log "14/14 health"
if [ "$RESTART" = 0 ]; then
  echo "  skipped"
elif [ "$DRY_RUN" = 1 ]; then
  echo "  skipped"
  if [ -n "$LP_TREE" ] && [ -n "$INPUTS_NOW" ]; then printf '  + printf %s | as_owner_env tee %s\n' "$LP_TREE $INPUTS_NOW" "$BACKEND_TREE_FILE"; fi
else
  PORT=8000   # what the systemd unit binds (bootstrap-host.sh); nginx proxies to the same port
  deadline=$((SECONDS + HEALTH_TIMEOUT))
  until curl -fsS -o /dev/null "http://127.0.0.1:${PORT}/api/health"; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      journalctl -u "$BACKEND_UNIT" --since "3 min ago" -q --no-pager | tail -40 >&2
      die "backend not healthy after ${HEALTH_TIMEOUT}s"
    fi
    sleep 3
  done
  errs="$(journalctl -u "$BACKEND_UNIT" --since "3 min ago" -q --no-pager | grep -ciE 'error|traceback' || true)"
  echo "  /api/health OK · journal error/traceback lines since restart: ${errs} (want 0)"
  if [ -z "$LP_TREE" ] || [ -z "$INPUTS_NOW" ]; then
    echo "  WARNING: the code or the start-up configuration of $BACKEND_UNIT could not be read — nothing recorded; the next update restarts the backend whatever it changes" >&2
  else
    # Owner-only: the digest is taken over a file of secrets. A record that cannot be
    # written costs the next update a restart, never this one its result.
    (umask 077 && printf '%s\n' "$LP_TREE $INPUTS_NOW" | as_owner_env tee "$BACKEND_TREE_FILE" >/dev/null) ||
      echo "  WARNING: could not write $BACKEND_TREE_FILE — the next update restarts the backend whatever it changes" >&2
  fi
fi

# ── 14a. chat channel ───────────────────────────────────────────
# A host with a registered chat channel (docs/cn/interfaces/deploy.md §16) runs a second
# process from its own copy of channels/feishu under /opt: refresh that copy and restart it,
# after the back end. A host without one has nothing to do. A failure here is said and does
# not fail the update — the console is updated and healthy either way.
FEISHU_ETC="${LAUNCHPAD_FEISHU_ETC:-/etc/launchpad-feishu}"
log "14a/14 chat channel ($FEISHU_ETC/channel.env)"
if [ ! -e "$FEISHU_ETC/channel.env" ]; then
  echo "  skipped — no chat channel is registered on this host"
elif [ "$DRY_RUN" = 1 ]; then
  printf '  + bash %s --root %s\n' "$ROOT/scripts/install_feishu_channel.sh" "$ROOT"
elif ! bash "$ROOT/scripts/install_feishu_channel.sh" --root "$ROOT"; then
  echo "  WARNING: the chat channel's process was not refreshed — the console itself is updated. Run: sudo $ROOT/scripts/install_feishu_channel.sh --root $ROOT" >&2
fi

# The summary always carries a `cdk:` field — `pending` is the one that needs a
# second run with --with-cdk.
CARRIED_NOTE=""
if [ "$CARRIED_N" -gt 0 ]; then CARRIED_NOTE="$(plural "$CARRIED_N" "carried file")"; fi
if [ "$WITH_CDK" = 1 ]; then
  if [ "$CDK_N" -gt 0 ]; then CDK_SUMMARY="deployed ($(plural "$CDK_N" file)"; else CDK_SUMMARY="deployed (no CDK-owned changes"; fi
  if [ -n "$CARRIED_NOTE" ]; then CDK_SUMMARY="$CDK_SUMMARY; $CARRIED_NOTE applied"; fi
  CDK_SUMMARY="$CDK_SUMMARY)"
elif [ "$CDK_N" -gt 0 ] && [ -n "$CARRIED_NOTE" ]; then
  CDK_SUMMARY="pending ($(plural "$CDK_N" file) + $CARRIED_NOTE — re-run with --with-cdk)"
elif [ "$CDK_N" -gt 0 ]; then
  CDK_SUMMARY="pending ($(plural "$CDK_N" file) — re-run with --with-cdk)"
elif [ -n "$CARRIED_NOTE" ]; then
  CDK_SUMMARY="pending ($CARRIED_NOTE — re-run with --with-cdk)"
else
  CDK_SUMMARY="no changes"
fi
if [ -n "$REF" ]; then TARGET_SUMMARY="ref $REF"; else TARGET_SUMMARY="branch $BRANCH"; fi
if [ "$BACKEND_CURRENT" = 1 ]; then TARGET_SUMMARY="$TARGET_SUMMARY · launchpad unchanged, not restarted"; fi
if [ "$RESTART_BLOCKED" = 1 ]; then
  # not "done": the new code is on disk and the old backend is still the one running
  printf '\n══ host-update incomplete · %s -> %s · %s · cdk: %s%s · backend NOT restarted: %s ══\n' "$OLD" "$NEW" "$TARGET_SUMMARY" "$CDK_SUMMARY" "$ENGINE_NOTE" "$JOBS_BLOCK"
  exit 3
fi
printf '\n══ host-update done · %s -> %s · %s · cdk: %s%s ══\n' "$OLD" "$NEW" "$TARGET_SUMMARY" "$CDK_SUMMARY" "$ENGINE_NOTE"
