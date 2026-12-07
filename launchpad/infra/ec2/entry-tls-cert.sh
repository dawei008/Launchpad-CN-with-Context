#!/usr/bin/env bash
# The console's TLS certificate, issued by the CA the console shares with the identity
# provider's entry.
#
#   infra/ec2/entry-tls-cert.sh --secret NAME --region REGION [--out-dir DIR]
#
# The identity stack signs a server certificate for the console's address with the entry's
# certificate authority and stores it in Secrets Manager as `{"certificate": <PEM>,
# "privateKey": <PEM>}` (secret `<prefix>-<env>-entry/launchpad-tls`). This reads that secret
# with the instance role and writes <DIR>/key.pem (0600) and <DIR>/cert.pem (0644) — the paths
# the nginx site renders (infra/ec2/nginx-site.sh). A user who imported the CA once then
# trusts both addresses, and unified sign-in does not stop at a second certificate warning on
# the way to the provider and back.
#
# Callers:
#   infra/ec2/bootstrap-host.sh   first boot, when the template's ConsoleTlsSecretName is set
#   an operator on the host       after the certificate was renewed (it is valid 397 days):
#                                   sudo infra/ec2/entry-tls-cert.sh --secret NAME --region REGION
#                                   sudo nginx -t && sudo systemctl reload nginx
#
# The pair is checked before anything is replaced (both PEM blocks present, the key belongs to
# the certificate) and the two files are moved into place only then, so a bad secret never
# leaves nginx with half a pair. Nothing of the secret is printed. Exit codes: 0 ok, 2 usage,
# 3 the secret could not be read, 4 the secret is not a usable certificate + key.
set -euo pipefail

OUT_DIR=/etc/nginx/launchpad-tls
SECRET=
REGION=

die() { echo "entry-tls-cert: $*" >&2; exit 2; }

while [ $# -gt 0 ]; do
  case "$1" in
    --secret)  [ $# -ge 2 ] || die "--secret needs a value"; SECRET="$2"; shift 2 ;;
    --region)  [ $# -ge 2 ] || die "--region needs a value"; REGION="$2"; shift 2 ;;
    --out-dir) [ $# -ge 2 ] || die "--out-dir needs a value"; OUT_DIR="$2"; shift 2 ;;
    -h|--help) sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *)         die "unknown option: $1" ;;
  esac
done
[ -n "$SECRET" ] || die "--secret is required"
[ -n "$REGION" ] || die "--region is required"

umask 077
install -d -m 0700 "$OUT_DIR"
work="$(mktemp -d "$OUT_DIR/.entry-tls.XXXXXX")"
cleanup() { rm -rf "$work"; }
trap cleanup EXIT

if ! aws secretsmanager get-secret-value --secret-id "$SECRET" --region "$REGION" \
      --query SecretString --output text >"$work/secret.json" 2>"$work/aws.err"; then
  # the CLI's message names the secret and the error code, never the value
  echo "entry-tls-cert: cannot read secret $SECRET: $(tr '\n' ' ' <"$work/aws.err" | cut -c1-300)" >&2
  exit 3
fi

if ! python3 - "$work/secret.json" "$work/cert.pem" "$work/key.pem" <<'PY'
import json
import sys

source, cert_path, key_path = sys.argv[1:4]
try:
    with open(source, encoding="utf-8") as handle:
        value = json.load(handle)
    certificate, private_key = value["certificate"], value["privateKey"]
except (ValueError, KeyError, TypeError):
    sys.exit(1)
if not (isinstance(certificate, str) and "-----BEGIN CERTIFICATE-----" in certificate):
    sys.exit(1)
if not (isinstance(private_key, str) and "PRIVATE KEY-----" in private_key):
    sys.exit(1)
for path, text in ((cert_path, certificate), (key_path, private_key)):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text if text.endswith("\n") else text + "\n")
PY
then
  echo "entry-tls-cert: secret $SECRET is not {\"certificate\": PEM, \"privateKey\": PEM}" >&2
  exit 4
fi
rm -f "$work/secret.json" "$work/aws.err"

# the key must be the certificate's: compare the public keys (EC and RSA alike)
fingerprint() { openssl pkey -pubin -outform DER 2>/dev/null | sha256sum | cut -d' ' -f1; }
empty="$(printf '' | sha256sum | cut -d' ' -f1)"
cert_pub="$(openssl x509 -in "$work/cert.pem" -noout -pubkey 2>/dev/null | fingerprint)"
key_pub="$(openssl pkey -in "$work/key.pem" -pubout 2>/dev/null | fingerprint)"
if [ "$cert_pub" = "$empty" ] || [ "$cert_pub" != "$key_pub" ]; then
  echo "entry-tls-cert: the private key in $SECRET does not belong to its certificate" >&2
  exit 4
fi

chmod 0600 "$work/key.pem"
chmod 0644 "$work/cert.pem"
mv -f "$work/key.pem" "$OUT_DIR/key.pem"
mv -f "$work/cert.pem" "$OUT_DIR/cert.pem"

echo "entry-tls-cert: wrote $OUT_DIR/key.pem (0600) and $OUT_DIR/cert.pem from secret $SECRET"
echo "  subject   $(openssl x509 -in "$OUT_DIR/cert.pem" -noout -subject | sed 's/^subject=//')"
echo "  issuer    $(openssl x509 -in "$OUT_DIR/cert.pem" -noout -issuer | sed 's/^issuer=//')"
echo "  expires   $(openssl x509 -in "$OUT_DIR/cert.pem" -noout -enddate | sed 's/^notAfter=//')"
echo "  reload    nginx -t && systemctl reload nginx (if nginx is already running)"
