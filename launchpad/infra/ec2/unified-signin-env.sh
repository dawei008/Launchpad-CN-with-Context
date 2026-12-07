#!/usr/bin/env bash
# The backend's unified sign-in settings, from what the identity stack published.
#
#   infra/ec2/unified-signin-env.sh --secret NAME --ca-parameter NAME --region REGION
#                                   --ca-out FILE [--attempts N]
#
# The identity stack's initializer creates the console's login client (`launchpad-web`) and
# stores what the console needs to sign users in as one Secrets Manager document,
# `<prefix>-<env>-idp/login/launchpad-web`:
#   {"clientId", "clientSecret", "issuer", "redirectUris": ["<console origin>/api/auth/oidc/callback"], ...}
# and the entry publishes its CA certificate (public) as the SSM parameter
# `/<prefix>/<env>/entry/ca-certificate`. This reads both with the instance role and
#
#   * writes the CA certificate to FILE (0644) — the backend trusts it for its calls to the
#     identity provider and for nothing else (`oidc_ca_bundle`);
#   * prints, on stdout, the lines for /etc/launchpad/env:
#       LAUNCHPAD_OIDC_ISSUER, LAUNCHPAD_OIDC_CLIENT_ID, LAUNCHPAD_OIDC_CLIENT_SECRET,
#       LAUNCHPAD_OIDC_CA_BUNDLE, LAUNCHPAD_PUBLIC_BASE_URL
#     LAUNCHPAD_PUBLIC_BASE_URL is the origin of the REGISTERED redirect URI: the provider
#     compares the redirect URI character for character, so the console must call itself by
#     the address the identity stack was given — not by whatever address the instance
#     happens to see for itself at boot.
#
# STDOUT CARRIES THE CLIENT SECRET: the only caller redirects it into /etc/launchpad/env
# (0600, root). Nothing secret goes to stderr. Every value is checked against a
# conservative character set first, because that file is read by systemd AND sourced by
# bash. Exit codes: 0 ok, 2 usage, 3 the secret or the parameter could not be read (after
# every attempt — the read permission is its own stack resource and IAM is eventually
# consistent), 4 the document or the certificate is not usable.
set -euo pipefail

SECRET=
CA_PARAMETER=
REGION=
CA_OUT=
ATTEMPTS=1

die() { echo "unified-signin-env: $*" >&2; exit 2; }

while [ $# -gt 0 ]; do
  case "$1" in
    --secret)       [ $# -ge 2 ] || die "--secret needs a value"; SECRET="$2"; shift 2 ;;
    --ca-parameter) [ $# -ge 2 ] || die "--ca-parameter needs a value"; CA_PARAMETER="$2"; shift 2 ;;
    --region)       [ $# -ge 2 ] || die "--region needs a value"; REGION="$2"; shift 2 ;;
    --ca-out)       [ $# -ge 2 ] || die "--ca-out needs a value"; CA_OUT="$2"; shift 2 ;;
    --attempts)     [ $# -ge 2 ] || die "--attempts needs a value"
                    [[ "$2" =~ ^[0-9]+$ ]] && [ "$2" -ge 1 ] || die "--attempts wants a positive integer"
                    ATTEMPTS="$2"; shift 2 ;;
    -h|--help)      sed -n '2,31p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *)              die "unknown option: $1" ;;
  esac
done
[ -n "$SECRET" ] || die "--secret is required"
[ -n "$CA_PARAMETER" ] || die "--ca-parameter is required"
[ -n "$REGION" ] || die "--region is required"
[ -n "$CA_OUT" ] || die "--ca-out is required"

umask 077
work="$(mktemp -d)"
cleanup() { rm -rf "$work"; }
trap cleanup EXIT

# read <what> <output file> <aws arguments...>: retried, because the permission may not have
# propagated yet; the CLI's message names the resource and the error code, never a value
read_with_retry() {
  local what="$1" out="$2" attempt
  shift 2
  for attempt in $(seq 1 "$ATTEMPTS"); do
    if aws "$@" --region "$REGION" --output text >"$out" 2>"$work/aws.err"; then
      return 0
    fi
    [ "$attempt" -lt "$ATTEMPTS" ] && sleep "${UNIFIED_SIGNIN_RETRY_SECONDS:-15}"
  done
  echo "unified-signin-env: cannot read $what: $(tr '\n' ' ' <"$work/aws.err" | cut -c1-300)" >&2
  exit 3
}

read_with_retry "secret $SECRET" "$work/credentials.json" \
  secretsmanager get-secret-value --secret-id "$SECRET" --query SecretString
read_with_retry "parameter $CA_PARAMETER" "$work/ca.pem" \
  ssm get-parameter --name "$CA_PARAMETER" --query Parameter.Value

if ! openssl x509 -in "$work/ca.pem" -noout 2>/dev/null; then
  echo "unified-signin-env: parameter $CA_PARAMETER is not a PEM certificate" >&2
  exit 4
fi

if ! python3 - "$work/credentials.json" "$CA_OUT" >"$work/env" <<'PY'
import json
import re
import sys

source, ca_out = sys.argv[1:3]
CALLBACK = "/api/auth/oidc/callback"
ORIGIN = r"https://[A-Za-z0-9.\-\[\]:]+"


def fail(reason: str) -> None:
    print(f"unified-signin-env: the credentials document is not usable: {reason}", file=sys.stderr)
    sys.exit(1)


try:
    with open(source, encoding="utf-8") as handle:
        document = json.load(handle)
except ValueError:
    fail("not JSON")
if not isinstance(document, dict):
    fail("not an object")
issuer, client_id, secret = (document.get(k) for k in ("issuer", "clientId", "clientSecret"))
if not (isinstance(issuer, str) and re.fullmatch(ORIGIN + r"(/[A-Za-z0-9._~\-]+)*", issuer)):
    fail("issuer is not an https URL without a trailing slash")
if not (isinstance(client_id, str) and re.fullmatch(r"[A-Za-z0-9._\-]{1,128}", client_id)):
    fail("clientId")
if not (isinstance(secret, str) and re.fullmatch(r"[A-Za-z0-9._~+/=\-]{16,512}", secret)):
    fail("clientSecret is missing or has characters outside [A-Za-z0-9._~+/=-]")
redirects = document.get("redirectUris")
if not (isinstance(redirects, list) and len(redirects) == 1 and isinstance(redirects[0], str)):
    fail("redirectUris must name exactly one redirect URI")
match = re.fullmatch(f"({ORIGIN}){re.escape(CALLBACK)}", redirects[0])
if match is None:
    fail(f"the redirect URI is not <https origin>{CALLBACK}")
for name, value in (
    ("LAUNCHPAD_OIDC_ISSUER", issuer),
    ("LAUNCHPAD_OIDC_CLIENT_ID", client_id),
    ("LAUNCHPAD_OIDC_CLIENT_SECRET", secret),
    ("LAUNCHPAD_OIDC_CA_BUNDLE", ca_out),
    ("LAUNCHPAD_PUBLIC_BASE_URL", match.group(1)),
):
    print(f"{name}={value}")
PY
then
  exit 4
fi

install -m 0644 "$work/ca.pem" "$CA_OUT"
cat "$work/env"
