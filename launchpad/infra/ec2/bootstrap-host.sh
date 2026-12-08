#!/bin/bash
# Launchpad-CN control-plane host bootstrap — the BODY of the EC2 first boot.
#
# EC2 caps instance user data at 16384 bytes, and `aws cloudformation deploy`
# refuses an Instance whose UserData is longer before anything runs. So the
# template's UserData is a
# small stub (infra/ec2/launchpad-cn-ec2.yaml, `Instance.Properties.UserData`) that
# installs the AWS CLI, takes the code bundle from the environment's artifact bucket,
# checks it out and then `exec`s THIS file from the fresh checkout:
#
#   /home/ubuntu/launchpad/infra/ec2/bootstrap-host.sh   (run as root by cloud-init)
#
# The repository is launchpad-coa-cn, where Launchpad is the `launchpad/` subdirectory:
# the stub checks out that subdirectory only (sparse) into /home/ubuntu/launchpad-coa-cn
# and makes /home/ubuntu/launchpad a symlink to it, so every path below — and in the
# systemd unit, the nginx site and the operator scripts — is the Launchpad root.
#
# Everything the body needs from the CloudFormation parameters / pseudo parameters
# arrives through /etc/launchpad/bootstrap.env (root:root 0600, one KEY=value line
# per LAUNCHPAD_BOOT_* key, written by the stub from `Fn::Sub`). That file carries
# NO secrets: the console password stays in SSM and is read here with the instance
# role.
# The contract between stub and body is enforced by
# infra/tests/test_ec2_template.py (every key written == every key required here).
#
# A change to this file is a CODE change: it is picked up by the next cold start /
# instance replacement (the checkout happens before it runs). It is NOT re-run by
# scripts/host-update.sh, which updates a live host in place (deploy.md §8).
#
# No `set -x` anywhere in this file: the console admin password is read into a shell
# variable and only ever written to /etc/launchpad/env (0600) — it must never reach
# stdout/stderr, which this script tees to a log file.
set -Eeuo pipefail

# The stub already redirected its own stdout/stderr into the bootstrap log and
# `exec`ed us with those descriptors inherited; only a by-hand run of this file
# (diagnosis after a failed boot) needs to attach the log itself.
if [ -z "${LAUNCHPAD_BOOTSTRAP_LOG_ATTACHED:-}" ]; then
  exec > >(tee -a /var/log/launchpad-bootstrap.log | logger -t launchpad-bootstrap -s 2>/dev/console) 2>&1
  export LAUNCHPAD_BOOTSTRAP_LOG_ATTACHED=1
fi

BOOTSTRAP_ENV=/etc/launchpad/bootstrap.env
[ -r "$BOOTSTRAP_ENV" ] || { echo "$BOOTSTRAP_ENV missing — the UserData stub writes it" >&2; exit 1; }
# shellcheck source=/dev/null
. "$BOOTSTRAP_ENV"

# The stub ↔ body contract: every key the body reads is declared here (and the
# template test asserts the stub writes exactly this set — no missing, no unused).
: "${LAUNCHPAD_BOOT_REGION:?}"                              # <- AWS::Region
: "${LAUNCHPAD_BOOT_STACK_NAME:?}"                          # <- AWS::StackName
: "${LAUNCHPAD_BOOT_SIGNAL_RESOURCE:?}"                     # the Instance logical id
: "${LAUNCHPAD_BOOT_ENV_NAME?}"                             # <- EnvName (checked below: no default)
: "${LAUNCHPAD_BOOT_TLS:?}"                                 # <- UseTlsCookieFlag: true|false
: "${LAUNCHPAD_BOOT_CONSOLE_TLS_SECRET?}"                   # <- ConsoleTlsSecretName (may be empty)
: "${LAUNCHPAD_BOOT_UNIFIED_SIGNIN_SECRET?}"                # <- UnifiedSignInSecretName (may be empty)
: "${LAUNCHPAD_BOOT_ENTRY_CA_PARAMETER?}"                   # <- EntryCaCertificateParameter (may be empty)
: "${LAUNCHPAD_BOOT_IDP_DIRECTORY_FUNCTION?}"               # <- IdentityDirectoryFunctionName (may be empty)
: "${LAUNCHPAD_BOOT_CONSOLE_PORT:?}"                        # <- ConsolePort
: "${LAUNCHPAD_BOOT_PIP_INDEX_URL:?}"                       # <- PipIndexUrl (the host mirror)
: "${LAUNCHPAD_BOOT_PIP_EXTRA_INDEX_URL?}"                  # <- PipExtraIndexUrl (may be empty)
: "${LAUNCHPAD_BOOT_CODEBUILD_PIP_INDEX_URL:?}"             # <- CodeBuildPipIndexUrl
: "${LAUNCHPAD_BOOT_CODEBUILD_PIP_FALLBACK_INDEX_URL:?}"    # <- CodeBuildPipFallbackIndexUrl
: "${LAUNCHPAD_BOOT_NPM_REGISTRY:?}"                        # <- NpmRegistry
: "${LAUNCHPAD_BOOT_CONSOLE_PASSWORD_PARAMETER:?}"          # <- ConsolePasswordParameter (an SSM name, not the password)

export DEBIAN_FRONTEND=noninteractive
# System preset deployment can take minutes; flush Python stage messages into
# cloud-init/SSM logs so first-boot progress remains visible while AWS converges.
export PYTHONUNBUFFERED=1
# The pip-installed AWS CLI is v1, which does NOT read
# the region from IMDS the way v2 does — export it before any `aws ` call;
# `runuser -m` below preserves it for the ubuntu subshell too.
export AWS_DEFAULT_REGION="$LAUNCHPAD_BOOT_REGION"
export AWS_REGION="$LAUNCHPAD_BOOT_REGION"
# The stub installed the CLI (pip, PipIndexUrl mirror) before it could clone us.
command -v aws >/dev/null || { echo "aws cli missing" >&2; exit 1; }

# The rest of the host toolchain: the stub only installed what the clone needed.
apt-get update
apt-get install -y ca-certificates curl unzip nginx git build-essential \
  python3 python3-dev python3-pip libssl-dev jq openssl

# By default Ubuntu's unattended-upgrades reboots the host after a kernel update at an hour
# of its own choosing — 02:04Z is 10:04 Beijing, working hours. Keep the automatic security
# upgrades, but pin the reboot to 20:00 UTC = 04:00 Beijing and never while someone is logged
# in. A drop-in sorted after 50unattended-upgrades wins; `cat >` is idempotent (same content
# on every run). A running host gets the same file by hand (deploy.md §8.9).
cat >/etc/apt/apt.conf.d/51-launchpad-upgrades <<'APT'
// Launchpad-CN: reboot for unattended upgrades only in the maintenance window.
Unattended-Upgrade::Automatic-Reboot "true";
Unattended-Upgrade::Automatic-Reboot-Time "20:00";
Unattended-Upgrade::Automatic-Reboot-WithUsers "false";
APT
chmod 0644 /etc/apt/apt.conf.d/51-launchpad-upgrades

IMDS_TOKEN="$(curl --fail --silent --show-error --retry 10 \
  --request PUT --header 'X-aws-ec2-metadata-token-ttl-seconds: 21600' \
  http://169.254.169.254/latest/api/token)"
INSTANCE_ID="$(curl --fail --silent --show-error --retry 10 \
  --header "X-aws-ec2-metadata-token: ${IMDS_TOKEN}" \
  http://169.254.169.254/latest/meta-data/instance-id)"
# The console's public origin, for LAUNCHPAD_PUBLIC_BASE_URL below —
# same IMDSv2 token, same public IPv4 the ConsoleUrl output shows (the template
# always associates one; see the NIC). IMDS answers 404 for public-ipv4 on an
# instance without one, which `--fail` + `set -e` would turn into a boot failure
# — fall back to the private IPv4 so a private-only variant still comes up.
PUBLIC_IP="$(curl --fail --silent --show-error --retry 10 \
  --header "X-aws-ec2-metadata-token: ${IMDS_TOKEN}" \
  http://169.254.169.254/latest/meta-data/public-ipv4 \
  || curl --fail --silent --show-error --retry 10 \
  --header "X-aws-ec2-metadata-token: ${IMDS_TOKEN}" \
  http://169.254.169.254/latest/meta-data/local-ipv4)"
if [ "$LAUNCHPAD_BOOT_TLS" = "true" ]; then
  CONSOLE_SCHEME=https
else
  CONSOLE_SCHEME=http
fi

signal_stack() {
  aws cloudformation signal-resource --stack-name "$LAUNCHPAD_BOOT_STACK_NAME" \
    --logical-resource-id "$LAUNCHPAD_BOOT_SIGNAL_RESOURCE" --unique-id "$INSTANCE_ID" \
    --status "$1" --region "$LAUNCHPAD_BOOT_REGION"
}
trap 'signal_stack FAILURE || true' ERR

# >>> environment guard
# The environment this host belongs to — no default. An empty EnvName is the frozen
# default environment: `cdk deploy` and `make bootstrap` below would deploy and update its
# unsuffixed stacks (launchpad-base, launchpad-memory, launchpad-memory-domain). Refused here,
# after the failure signal is armed (the stack fails at once instead of timing out) and
# before the first credential read or deploy. scripts/env_guard.py holds the same lists
# (scripts/tests/test_env_guard.py fails when a copy drifts).
FROZEN_ENV_NAMES="default"
RESERVED_ENV_NAMES="kb"
refuse_boot() {
  echo "bootstrap refused: $*" >&2
  signal_stack FAILURE || true
  exit 1
}
if [ -z "$LAUNCHPAD_BOOT_ENV_NAME" ]; then
  refuse_boot "EnvName is empty: every resource name ends in -<EnvName>, so an empty name is refused. Create the stack with an explicit EnvName; there is no default"
fi
for word in $FROZEN_ENV_NAMES; do
  [ "$LAUNCHPAD_BOOT_ENV_NAME" != "$word" ] || refuse_boot "EnvName '$LAUNCHPAD_BOOT_ENV_NAME' is a frozen environment"
done
[[ "$LAUNCHPAD_BOOT_ENV_NAME" =~ ^[a-z][a-z0-9]{0,2}$ ]] ||
  refuse_boot "EnvName '$LAUNCHPAD_BOOT_ENV_NAME' is not an environment name (1-3 lowercase letters/digits, the first a letter)"
for word in $RESERVED_ENV_NAMES; do
  [ "$LAUNCHPAD_BOOT_ENV_NAME" != "$word" ] || refuse_boot "EnvName '$LAUNCHPAD_BOOT_ENV_NAME' is a reserved environment name"
done
unset word
# <<< environment guard

# The data volume (infra/ec2/data-volume.sh, next to this file): the checkout's data/
# directory — the SQLite ledger — and the media directory live on a volume of their own,
# which belongs to the host state stack and outlives this instance. Mounted HERE, before
# anything is installed or written: a host whose volume is missing, foreign or unreadable
# stops in its first minutes and never starts an empty ledger on the root disk. A volume
# that already carries data (a host created again on the same DataVolumeId) is used as
# it is.
# shellcheck source=/dev/null
. "$(dirname "${BASH_SOURCE[0]}")/data-volume.sh"
mount_host_state "$LAUNCHPAD_BOOT_STACK_NAME" "$LAUNCHPAD_BOOT_REGION" \
  "$LAUNCHPAD_BOOT_ENV_NAME" /home/ubuntu/launchpad ubuntu

# The CDK CLI pin and the read-only check of the account's shared CDK bootstrap stack
# (infra/ec2/cdk-cli.sh, next to this file). Checked HERE, before the toolchain installs:
# a region that was never bootstrapped — or one whose stack is too old — fails the boot in
# seconds with what the operator has to do, instead of 20 minutes later inside
# `cdk deploy`. This host never runs `cdk bootstrap`, on any path.
# shellcheck source=/dev/null
. "$(dirname "${BASH_SOURCE[0]}")/cdk-cli.sh"
require_cdk_toolkit "$LAUNCHPAD_BOOT_REGION"

curl --fail --location --silent --show-error \
  https://deb.nodesource.com/setup_22.x --output /tmp/nodesource-setup.sh
bash /tmp/nodesource-setup.sh
apt-get install -y nodejs

# uv from the PyPI mirror, like everything else Python on this host (the stub installed the
# AWS CLI the same way). Not astral.sh's installer script: it takes the binary from GitHub's
# release files, and a host in this region takes nothing from GitHub.
python3 -m pip install --break-system-packages --no-cache-dir \
  --index-url "$LAUNCHPAD_BOOT_PIP_INDEX_URL" uv
[ -x /usr/local/bin/uv ] || { echo "uv was not installed to /usr/local/bin (the backend's unit starts it from there)" >&2; exit 1; }
npm config set registry "$LAUNCHPAD_BOOT_NPM_REGISTRY"
# exactly the pinned CLI — never "the latest one npm has today"
install_cdk_cli
require_cdk_cli

# The checkout belongs to `ubuntu`; root reads its commit too (scripts/install_policy_host.sh,
# scripts/verify_deployment_host.py). git refuses a repository owned by someone else unless
# its TOP LEVEL is listed as safe, and /home/ubuntu/launchpad is a subdirectory of the
# repository, not its top level — so name the top level once, system-wide. Root already
# runs this very file from that checkout; nothing new is trusted.
git config --system --get-all safe.directory 2>/dev/null | grep -qxF /home/ubuntu/launchpad-coa-cn \
  || git config --system --add safe.directory /home/ubuntu/launchpad-coa-cn

# root:root 0700 — nothing but root (and systemd's own EnvironmentFile= read,
# which always runs as root/PID 1 regardless of a unit's User=) may ever open
# this file. The bootstrap subshell below reads it by having *root* source it
# and then handing the already-populated environment down via `runuser -m`
# (see below) — never by widening this file's access to the `ubuntu` group,
# which would let every other process running as `ubuntu` (npm/uv installs,
# cloned code) read the raw secrets for the file's entire lifetime.
# (The stub already created the directory for bootstrap.env; idempotent.)
install -d -m 0700 -o root -g root /etc/launchpad
CONSOLE_PASSWORD="$(aws ssm get-parameter --name "$LAUNCHPAD_BOOT_CONSOLE_PASSWORD_PARAMETER" \
  --with-decryption --query Parameter.Value --output text)"
# The built-in administrator's sign-in is on the internet. The backend refuses to start
# in production with a password that is not a generated secret (the full rule is
# app/core/config.py admin_password_problem); the length is checked here so the boot
# stops now, with the reason, instead of at the service's first start. Never echo it.
if [ "${#CONSOLE_PASSWORD}" -lt 20 ]; then
  # generate one (e.g. `openssl rand -base64 30`), store it in the parameter, re-create
  printf 'the console password in %s has fewer than 20 characters\n' "$LAUNCHPAD_BOOT_CONSOLE_PASSWORD_PARAMETER" >&2
  exit 1
fi
umask 077
{
  printf 'LAUNCHPAD_RUN_MODE=prod\n'
  printf 'LAUNCHPAD_REGION=%s\n' "$LAUNCHPAD_BOOT_REGION"
  printf 'AWS_REGION=%s\n' "$LAUNCHPAD_BOOT_REGION"
  printf 'AWS_DEFAULT_REGION=%s\n' "$LAUNCHPAD_BOOT_REGION"
  # `env_name=<EnvName>` is passed to `cdk deploy` through
  # LAUNCHPAD_CDK_CONTEXT (scripts/bootstrap.py::cdk_context_args() turns it
  # into repeated `--context k=v` flags) so the CDK stacks this host deploys get
  # the same suffix as its own ops role; LAUNCHPAD_ENV_NAME is what the backend
  # and scripts/{bootstrap,teardown}.py read (Settings.env_name) to name/look up
  # launchpad-*-<EnvName> resources. EnvName is never empty here (environment
  # guard above). The domain's FGAC master is the stack-owned
  # launchpad-memory-admin-<region>-<EnvName> role this host assumes (Sid
  # MemoryAdminAssume in the template). Not a secret, but written to
  # /etc/launchpad/env so both this boot's `make bootstrap` and any later manual
  # one inherit it.
  # The build mirrors ride the same variable so the hub CodeBuild
  # project this host deploys (`cdk deploy launchpad-base`) gets the mirrors of
  # CodeBuildPipIndexUrl / CodeBuildPipFallbackIndexUrl — one parameter pair
  # governs the hub project and the spoke projects (the LAUNCHPAD_CODEBUILD_*
  # lines).
  printf 'LAUNCHPAD_CDK_CONTEXT=env_name=%s,codebuild_pip_index_url=%s,codebuild_pip_fallback_index_url=%s\n' "$LAUNCHPAD_BOOT_ENV_NAME" "$LAUNCHPAD_BOOT_CODEBUILD_PIP_INDEX_URL" "$LAUNCHPAD_BOOT_CODEBUILD_PIP_FALLBACK_INDEX_URL"
  printf 'LAUNCHPAD_ENV_NAME=%s\n' "$LAUNCHPAD_BOOT_ENV_NAME"
  # The HOST mirror (tuna): this host's own uv sync / pip and the zip resolve.
  # CodeBuild never sees it (below).
  printf 'PIP_INDEX_URL=%s\n' "$LAUNCHPAD_BOOT_PIP_INDEX_URL"
  printf 'UV_INDEX_URL=%s\n' "$LAUNCHPAD_BOOT_PIP_INDEX_URL"
  printf 'UV_DEFAULT_INDEX=%s\n' "$LAUNCHPAD_BOOT_PIP_INDEX_URL"
  # The BUILD mirrors — Settings.codebuild_pip_index_url /
  # codebuild_pip_fallback_index_url: the spoke CodeBuild project env the
  # backend creates.
  printf 'LAUNCHPAD_CODEBUILD_PIP_INDEX_URL=%s\n' "$LAUNCHPAD_BOOT_CODEBUILD_PIP_INDEX_URL"
  printf 'LAUNCHPAD_CODEBUILD_PIP_FALLBACK_INDEX_URL=%s\n' "$LAUNCHPAD_BOOT_CODEBUILD_PIP_FALLBACK_INDEX_URL"
  # An optional secondary index — pip's extra index, uv's UV_INDEX
  # (additional indexes), and the backend setting that forwards it to
  # CodeBuild / the zip resolve.
  if [ -n "$LAUNCHPAD_BOOT_PIP_EXTRA_INDEX_URL" ]; then
    printf 'PIP_EXTRA_INDEX_URL=%s\n' "$LAUNCHPAD_BOOT_PIP_EXTRA_INDEX_URL"
    printf 'UV_INDEX=%s\n' "$LAUNCHPAD_BOOT_PIP_EXTRA_INDEX_URL"
    printf 'LAUNCHPAD_PIP_EXTRA_INDEX_URL=%s\n' "$LAUNCHPAD_BOOT_PIP_EXTRA_INDEX_URL"
  fi
  printf 'NPM_CONFIG_REGISTRY=%s\n' "$LAUNCHPAD_BOOT_NPM_REGISTRY"
  # uv/npm caches live UNDER the ubuntu-owned checkout (data/ is gitignored
  # and part of host-update.sh's ownership check), never in ~/.cache or ~/.npm — the
  # owner-run block below inherits these through `set -a` + `runuser -m`, the backend
  # service through EnvironmentFile=, and host-update.sh exports the same two values.
  printf 'UV_CACHE_DIR=%s\n' /home/ubuntu/launchpad/data/.uv-cache
  printf 'npm_config_cache=%s\n' /home/ubuntu/launchpad/data/.npm-cache
  # The built-in (break-glass) administrator's name — backend/app/core/config.py
  # BUILTIN_ADMIN_USERNAME, the only one a production backend starts with. Not `admin`:
  # that is the identity provider's first administrator, a person, who gets the console
  # account `admin` through unified sign-in.
  printf 'LAUNCHPAD_AUTH_USERNAME=local-admin\n'
  printf 'LAUNCHPAD_AUTH_PASSWORD=%s\n' "$CONSOLE_PASSWORD"
  # The backend derives the Identity 3LO (as-user OAuth) return URL
  # as {public_base_url}/auth/return; without this it stays
  # http://localhost:5173 and run_mode=prod warns at start-up. Scheme follows
  # TlsMode, port is ConsolePort, host is this instance's public IPv4 — i.e.
  # exactly the ConsoleUrl output. An operator fronting the console with a
  # hostname (DNS / reverse proxy) must override this line
  # (docs/cn/interfaces/deploy.md §3).
  printf 'LAUNCHPAD_PUBLIC_BASE_URL=%s://%s:%s\n' "$CONSOLE_SCHEME" "$PUBLIC_IP" "$LAUNCHPAD_BOOT_CONSOLE_PORT"
  if [ -n "$LAUNCHPAD_BOOT_CONSOLE_TLS_SECRET" ]; then
    # The NAME of the secret nginx's certificate came from (not a secret itself): where
    # scripts/host-update.sh looks for a renewed certificate (its step 12a).
    printf 'LAUNCHPAD_CONSOLE_TLS_SECRET=%s\n' "$LAUNCHPAD_BOOT_CONSOLE_TLS_SECRET"
  fi
  if [ -n "$LAUNCHPAD_BOOT_UNIFIED_SIGNIN_SECRET" ]; then
    # Unified sign-in: issuer, client id and client secret from the document the identity
    # stack's initializer wrote for the `launchpad-web` login client, plus the entry's CA
    # certificate for the backend's calls to the provider. The helper's stdout IS the env
    # lines (it carries the client secret, so it goes nowhere but this file); its last line
    # replaces LAUNCHPAD_PUBLIC_BASE_URL above with the origin of the registered redirect
    # URI — the provider compares that URI character for character, and the address the
    # instance sees for itself at boot may not be the one users reach it by. A failure
    # stops the boot: a console nobody can sign in to must not report itself ready.
    bash "$(dirname "${BASH_SOURCE[0]}")/unified-signin-env.sh" \
      --secret "$LAUNCHPAD_BOOT_UNIFIED_SIGNIN_SECRET" \
      --ca-parameter "$LAUNCHPAD_BOOT_ENTRY_CA_PARAMETER" \
      --region "$LAUNCHPAD_BOOT_REGION" --ca-out /etc/ssl/launchpad-entry-ca.pem --attempts 12
    # The NAME of the parameter that CA certificate came from (not a secret): where
    # scripts/host-update.sh looks when the CA is replaced (its step 12a).
    printf 'LAUNCHPAD_ENTRY_CA_PARAMETER=%s\n' "$LAUNCHPAD_BOOT_ENTRY_CA_PARAMETER"
  fi
  if [ -n "$LAUNCHPAD_BOOT_IDP_DIRECTORY_FUNCTION" ]; then
    # The identity stack's read-only function (a name, not a secret): the backend
    # asks it whether a person may still sign in at the provider, and stops the console
    # account and /v1 access credentials of someone disabled there (app/services/idp_directory.py).
    printf 'LAUNCHPAD_OIDC_DIRECTORY_FUNCTION=%s\n' "$LAUNCHPAD_BOOT_IDP_DIRECTORY_FUNCTION"
  fi
} > /etc/launchpad/env
chmod 0600 /etc/launchpad/env
chown root:root /etc/launchpad/env
unset CONSOLE_PASSWORD

# `umask 077` (set above for the secrets — every secret file was
# created at its own explicit, tighter mode regardless) must not leak into the
# rest of boot. nginx runs as www-data and serves
# /home/ubuntu/launchpad/frontend/dist, so every directory/file `npm run build`
# creates from here on needs to be at least world-readable+traversable, not the
# secrets' own 0600/0700 — reset to a normal 022 now that every secret write
# above is done. (The stub performed the checkout itself under umask 022.)
umask 022
# Ubuntu 24.04's default /home/ubuntu is 0750 (group/other cannot even traverse
# it), which would 403 nginx regardless of how permissive the files underneath
# are. 0711 (execute-only, no listing) is the minimum traversal grant — it does
# not expose a directory listing of /home/ubuntu itself.
chmod 0711 /home/ubuntu
# The demo-video library's self-hosted media directory — nginx serves it as
# /media/ (infra/ec2/nginx-site.sh). It lives OUTSIDE the checkout so neither a fast-forward
# nor host-update.sh's ownership check / rebuilds ever touch it; files are staged by hand
# (deploy.md §8.8) as ubuntu (0644 under umask 022) and read by www-data through the 0711
# home above. Idempotent: an existing directory keeps its contents.
install -d -m 0755 -o ubuntu -g ubuntu /home/ubuntu/launchpad-media

# `make bootstrap` needs the environment file. Source it *here*, as root, then
# hand the resulting environment down to the `ubuntu` subshell via `runuser -m`
# (--preserve-environment) — never as `env VAR=value`/`-- VAR=value` on the
# command line, which `ps`/`/proc/<pid>/cmdline` would expose to every user on
# the host, and never by widening the env file's own access instead (see the
# `install -d`/`chown` comments above). `-m` means `runuser` does NOT reset
# HOME/PATH/etc. to the target user's defaults, so both are exported explicitly
# first. The whole thing runs in a `( ... )` subshell so HOME/PATH and every var
# sourced from the env file are scoped to this one
# call and gone the moment it returns — they do not leak into the rest of this
# script (systemd/nginx setup, the health-check loop, signal_stack).
# `set -Eeuo pipefail` is already active in the parent, so a non-zero exit from
# the subshell still aborts the script and fires the ERR trap exactly as a
# non-subshelled failure would.
# Everything that writes under the checkout (uv sync, npm install,
# make bootstrap, npm run build) runs as `ubuntu` here, never as
# root — the backend unit runs as `ubuntu` and rewrites data/ and config/ on
# every repair/redeploy; scripts/host-update.sh keeps the same rule.
# The build is stamped with the commit it was built from
# (frontend/dist/.launchpad-build, the sha + newline host-update.sh writes and
# reads with `tr -d '[:space:]'`), so the first host-update keeps dist/ instead
# of rebuilding it for "no .launchpad-build stamp".
(
  export HOME=/home/ubuntu
  export PATH=/usr/local/bin:/usr/bin:/usr/sbin:/bin:/sbin
  set -a
  # shellcheck source=/dev/null
  . /etc/launchpad/env
  set +a
  # shellcheck disable=SC2016  # the single-quoted script is expanded by the ubuntu bash, not here
  runuser -u ubuntu -m -- bash -c '
      set -Eeuo pipefail
      cd /home/ubuntu/launchpad
      (cd backend && uv sync)
      (cd frontend && npm install)
      (cd infra && uv sync)
      make bootstrap
      cd frontend && npm run build
      git -C /home/ubuntu/launchpad rev-parse HEAD > /home/ubuntu/launchpad/frontend/dist/.launchpad-build
    '
)

# The backend must never run on a data/ that is not the data volume: without the mount it
# would create an empty ledger on the root disk and serve it. RequiresMountsFor orders it
# after the fstab mounts infra/ec2/data-volume.sh wrote; AssertPathIsMountPoint makes a
# start without the mount FAIL, loudly, instead. The physical path: /home/ubuntu/launchpad
# is a symlink into the checkout.
LEDGER_DIR="$(readlink -f /home/ubuntu/launchpad)/data"
# This instance starts a backend process of its own, on this checkout. The data volume may
# have served an earlier instance (host_rebuild), and what that one wrote down about ITS
# process says nothing about this one: the commit it ran (data/build-info.json — /api/health
# would report it ahead of the stamp written above) and what its backend was last restarted
# on (data/backend-tree — scripts/host-update.sh skips a restart by it).
rm -f "$LEDGER_DIR/build-info.json" "$LEDGER_DIR/backend-tree"
cat >/etc/systemd/system/launchpad-backend.service <<UNIT
[Unit]
After=network-online.target
RequiresMountsFor=$LEDGER_DIR
AssertPathIsMountPoint=$LEDGER_DIR
[Service]
User=ubuntu
WorkingDirectory=/home/ubuntu/launchpad/backend
EnvironmentFile=/etc/launchpad/env
ExecStart=/usr/local/bin/uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips=127.0.0.1
Restart=on-failure
RestartSec=5
[Install]
WantedBy=multi-user.target
UNIT

if [ "$LAUNCHPAD_BOOT_TLS" = "true" ]; then
  # The self-signed cert is generated by infra/ec2/tls-cert.sh (next to this
  # file) with a SAN — DNS:launchpad.internal plus this host's IPv4 from IMDS. The EIP is associated
  # by a separate CloudFormation resource and the console NLB's address is never known at boot, so
  # an operator re-runs it with the deploy-time addresses and reloads nginx (deploy.md §11):
  #   sudo infra/ec2/tls-cert.sh --force --san IP:<eip>,IP:<nlb-ip> && sudo nginx -t && sudo systemctl reload nginx
  if [ -n "$LAUNCHPAD_BOOT_CONSOLE_TLS_SECRET" ]; then
    # The certificate the identity stack issued for the console's address with the entry's
    # CA: one CA for the console and the identity provider, so a user who imported it
    # is not stopped by a second certificate warning in the middle of unified sign-in. Read
    # with the instance role (ReadConsoleTlsCertificate); a failure stops the boot — a console
    # on a certificate nobody trusts would look up and be unusable. After a renewal:
    #   sudo infra/ec2/entry-tls-cert.sh --secret <name> --region <region> && sudo nginx -t && sudo systemctl reload nginx
    # The read permission is its own stack resource (ConsoleTlsCertificateRead) and IAM is
    # eventually consistent, so an early refusal is retried; any other failure is final.
    tls_rc=1
    for _ in $(seq 1 12); do
      tls_rc=0
      bash "$(dirname "${BASH_SOURCE[0]}")/entry-tls-cert.sh" --out-dir /etc/nginx/launchpad-tls \
        --secret "$LAUNCHPAD_BOOT_CONSOLE_TLS_SECRET" --region "$LAUNCHPAD_BOOT_REGION" || tls_rc=$?
      [ "$tls_rc" -eq 3 ] || break   # 3 = the secret could not be read (yet)
      sleep 15
    done
    [ "$tls_rc" -eq 0 ] || { echo "console TLS certificate not installed (exit $tls_rc)" >&2; exit 1; }
  else
    bash "$(dirname "${BASH_SOURCE[0]}")/tls-cert.sh" --out-dir /etc/nginx/launchpad-tls \
      --san "IP:${PUBLIC_IP}"
  fi
fi

# The site is rendered by infra/ec2/nginx-site.sh (next to this file in the
# checkout the stub cloned) — the SAME function scripts/host-update.sh re-renders on every
# update and installs + reloads only when it differs, so a rule change there reaches running
# hosts without a rebuild. Never inline nginx config here.
# shellcheck source=/dev/null
. "$(dirname "${BASH_SOURCE[0]}")/nginx-site.sh"
# The data pages: infra/ec2/data-pages.sh reads the stack's /launchpad/<EnvName>/data-pages
# parameter (CoaEntryOrigin, DataPagesClientId) and writes /runtime-config.json and the COA
# entry origin the site forwards to; an environment without the parameter has neither.
# shellcheck source=/dev/null
. "$(dirname "${BASH_SOURCE[0]}")/data-pages.sh"
refresh_data_pages /etc/launchpad/env "$NGINX_DATA_PAGES_DIR" _data_pages_exec 12
COA_ENTRY_ORIGIN=""
if [ -r "$NGINX_DATA_PAGES_DIR/data-pages.env" ]; then
  COA_ENTRY_ORIGIN="$(grep -m1 -E '^COA_ENTRY_ORIGIN=' "$NGINX_DATA_PAGES_DIR/data-pages.env" | cut -d= -f2-)"
fi
render_nginx_site "$LAUNCHPAD_BOOT_TLS" "$LAUNCHPAD_BOOT_CONSOLE_PORT" \
  /home/ubuntu/launchpad/frontend/dist 8000 "" "$COA_ENTRY_ORIGIN" \
  >/etc/nginx/sites-available/launchpad
rm -f /etc/nginx/sites-enabled/default
ln -sf /etc/nginx/sites-available/launchpad /etc/nginx/sites-enabled/launchpad
nginx -t
systemctl daemon-reload
systemctl enable --now launchpad-backend
systemctl restart nginx

UP=no
for _ in $(seq 1 60); do
  if curl -fsS http://127.0.0.1:8000/api/health >/dev/null 2>&1; then UP=yes; break; fi
  sleep 5
done
if [ "$UP" != yes ]; then
  journalctl -u launchpad-backend --no-pager -n 60 >&2 || true
  trap - ERR
  signal_stack FAILURE
  exit 1
fi

trap - ERR
signal_stack SUCCESS
