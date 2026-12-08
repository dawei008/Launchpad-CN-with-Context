#!/usr/bin/env bash
# Root-only second stage, after the host stack has created its KMS key and network.
# No credentials in arguments: artifact URI, checksum, commit, region, nonsecret settings.
set -Eeuo pipefail
export PYTHONUNBUFFERED=1
[[ ( $# = 5 || $# = 6 ) && $EUID = 0 ]] || {
  echo "usage: $0 s3-uri sha256 commit region settings-json [direct-ipv4] (root)" >&2; exit 2;
}
ARTIFACT_URI=$1
EXPECTED_SHA=$2
EXPECTED_COMMIT=$3
DEPLOY_REGION=$4
POLICY_SETTINGS=$5
DIRECT_IP=${6:-}
[[ -z "$DIRECT_IP" || "$DIRECT_IP" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || {
  echo "Expected an IPv4 address for the direct console certificate SAN" >&2; exit 2;
}
# >>> environment guard
# This host's environment — no default. Without a name the bootstrap below would ensure
# the frozen default environment's gateway and stacks. scripts/env_guard.py holds the same
# lists (scripts/tests/test_env_guard.py fails when a copy drifts).
FROZEN_ENV_NAMES="default"
RESERVED_ENV_NAMES="kb"
HOST_ENV_FILE="${LAUNCHPAD_ENV_FILE:-/etc/launchpad/env}"
HOST_ENV_NAME="$(sed -n 's/^LAUNCHPAD_ENV_NAME=//p' "$HOST_ENV_FILE" 2>/dev/null | tail -n 1 || true)"
if [ -z "$HOST_ENV_NAME" ]; then
  echo "install refused: LAUNCHPAD_ENV_NAME is empty in $HOST_ENV_FILE: every resource name ends in -<name>, so an empty name is refused; there is no default" >&2
  exit 2
fi
for word in $FROZEN_ENV_NAMES $RESERVED_ENV_NAMES; do
  if [ "$HOST_ENV_NAME" = "$word" ]; then
    echo "install refused: LAUNCHPAD_ENV_NAME '$HOST_ENV_NAME' is a frozen or reserved environment" >&2
    exit 2
  fi
done
[[ "$HOST_ENV_NAME" =~ ^[a-z][a-z0-9]{0,2}$ ]] || {
  echo "install refused: LAUNCHPAD_ENV_NAME '$HOST_ENV_NAME' is not an environment name (1-3 lowercase letters/digits, the first a letter)" >&2
  exit 2
}
unset word
# <<< environment guard
REPO=/home/ubuntu/launchpad
[[ "$(git -c safe.directory="$REPO" -C "$REPO" rev-parse HEAD)" = "$EXPECTED_COMMIT" ]] || {
  echo "Host checkout differs from planned release" >&2; exit 1;
}
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
aws s3 cp --region "$DEPLOY_REGION" --only-show-errors "$ARTIFACT_URI" "$STAGE/engine.tar.gz"
echo "$EXPECTED_SHA  $STAGE/engine.tar.gz" | sha256sum --check --quiet
# Only nonsecret settings enter the checkout. Bootstrap runs as the service user.
printf '%s' "$POLICY_SETTINGS" > "$STAGE/settings.json"
chmod 0755 "$STAGE"
chmod 0644 "$STAGE/settings.json"
# The EIP is associated AFTER the instance's first-boot success signal. Its cached
# origin/certificate may still name the temporary address. Reconcile before login.
# An operator invoking this helper for an upgrade can omit public_base_url.
PUBLIC_ORIGIN=$(jq -r '.public_base_url // empty' "$STAGE/settings.json")
if [[ -n "$DIRECT_IP" ]]; then
  # The optional sixth argument denotes the separate direct entry behind a public
  # NLB. host-update must retain this origin instead of replacing it from IMDS.
  sed -i '/^LAUNCHPAD_CONSOLE_ENTRY=/d' /etc/launchpad/env
  printf 'LAUNCHPAD_CONSOLE_ENTRY=public_nlb\n' >> /etc/launchpad/env
fi
if [[ -n "$PUBLIC_ORIGIN" ]]; then
  [[ "$PUBLIC_ORIGIN" =~ ^https://([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+):[0-9]+$ ]] || {
    echo "Expected the CloudFormation HTTPS IPv4 console URL" >&2; exit 2;
  }
  CONSOLE_IP=${BASH_REMATCH[1]}
  sed -i "s|^LAUNCHPAD_PUBLIC_BASE_URL=.*|LAUNCHPAD_PUBLIC_BASE_URL=$PUBLIC_ORIGIN|" /etc/launchpad/env
  ENTRY_CA=/etc/ssl/launchpad-entry-ca.pem
  if [[ -s "$ENTRY_CA" ]]; then
    # Unified sign-in host: nginx serves the certificate the entry CA issued for the
    # console's PUBLIC address (infra/ec2/entry-tls-cert.sh). It is checked against that
    # CA and never replaced by a self-signed one — that would put a second
    # certificate warning in the middle of every sign-in. The direct address behind a
    # public NLB is not named by it.
    openssl verify -CAfile "$ENTRY_CA" -verify_ip "$CONSOLE_IP" \
      /etc/nginx/launchpad-tls/cert.pem >/dev/null 2>&1 || {
      echo "Console certificate is not the entry CA's for $CONSOLE_IP: the identity stack" \
        "must be deployed with this console's origin" >&2; exit 2;
    }
  else
  # x509 -checkip only prints a mismatch; its exit status can still be zero.
  # verify returns failure for a wrong IP or expired self-signed certificate.
  CERT_VALID=true
  CERT_SANS="IP:$CONSOLE_IP"
  [[ -z "$DIRECT_IP" || "$DIRECT_IP" = "$CONSOLE_IP" ]] || CERT_SANS+=",IP:$DIRECT_IP"
  for CERT_IP in "$CONSOLE_IP" ${DIRECT_IP:+"$DIRECT_IP"}; do
    openssl verify -CAfile /etc/nginx/launchpad-tls/cert.pem \
      -verify_ip "$CERT_IP" /etc/nginx/launchpad-tls/cert.pem >/dev/null 2>&1 || CERT_VALID=false
  done
  if [[ "$CERT_VALID" = false ]]; then
    bash "$REPO/infra/ec2/tls-cert.sh" --force --san "$CERT_SANS"
    nginx -t
    systemctl reload nginx
  fi
  fi
fi
set -a
# shellcheck source=/dev/null
. /etc/launchpad/env
set +a
export PATH=/usr/local/bin:/usr/bin:/usr/sbin:/bin:/sbin
(
  runuser -u ubuntu -m -- bash -s -- "$STAGE/settings.json" <<'OWNER'
set -Eeuo pipefail
cd /home/ubuntu/launchpad/backend
uv run python - "$1" <<'PY'
import json, sys
from app.services.bootstrap import write_config
write_config(json.load(open(sys.argv[1])))
PY
uv run python ../scripts/bootstrap.py --skip-cdk
OWNER
)
KEY_URI=$(cd "$REPO/backend" && runuser -u ubuntu -m -- /usr/local/bin/uv run python -c \
  'from app.core.config import get_settings; s=get_settings(); print("s3://"+s.resources["artifacts_bucket"]+"/policy/gateway/"+s.resources["gateway_id"]+"/engine-key")')
bash "$REPO/policy-engine/packaging/install.sh" \
  --tarball "$STAGE/engine.tar.gz" --sha256 "$EXPECTED_SHA" \
  --key-s3-uri "$KEY_URI" --region "$DEPLOY_REGION"
ENGINE_BIN=/opt/launchpad-policy-engine/bin/launchpad-policy-engine
# >>> engine check
# The engine just installed is the one this release is written for. The bootstrap above
# published this release's interceptor, which must not be left talking to the engine of an
# earlier release (an artifact of one, still in the bucket, installs just as well): the
# deployment stops here, not ready, until the right artifact is given.
ENGINE_WANT="$(sed -n 's/^version *= *"\(.*\)"$/\1/p' "$REPO/policy-engine/crates/lp-policy-engine/Cargo.toml" | head -n 1 || true)"
ENGINE_NOW="$("$ENGINE_BIN" version 2>/dev/null | sed -n 's/.*"engine" *: *"\([^"]*\)".*/\1/p' | head -n 1 || true)"
if [ -z "$ENGINE_WANT" ] || [ "$ENGINE_NOW" != "$ENGINE_WANT" ]; then
  echo "The installed policy engine reports ${ENGINE_NOW:-no version}; this release is written for ${ENGINE_WANT:-a version that cannot be read}. Build this release's artifact (make policy-engine-artifact) and deploy with it" >&2
  exit 1
fi
# <<< engine check
systemctl restart launchpad-backend
for _ in $(seq 1 60); do
  curl -fsS http://127.0.0.1:8000/api/health >/dev/null && break
  sleep 2
done
curl -fsS http://127.0.0.1:8000/api/health
# A successful systemd start alone is not sufficient. The same read-only checker
# also runs in a fresh SSM command on every deployment resume.
cd "$REPO/backend"
VERIFICATION_SETTINGS=$(jq --arg commit "$EXPECTED_COMMIT" '. + {commit: $commit}' "$STAGE/settings.json")
"$REPO/backend/.venv/bin/python" -B ../scripts/verify_deployment_host.py \
  --expected "$VERIFICATION_SETTINGS"
