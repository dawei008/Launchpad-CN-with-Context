#!/usr/bin/env bash
# The entry CA's certificate on the console host, kept in step with the CA.
#
#   infra/ec2/entry-ca-cert.sh --parameter NAME --region REGION [--out FILE] [--served-cert FILE]
#
# The entry publishes its CA certificate (public) as the SSM parameter
# `/<prefix>/<env>/entry/ca-certificate`. The host keeps a copy (FILE, default
# /etc/ssl/launchpad-entry-ca.pem): the backend trusts it for its calls to the identity
# provider (`LAUNCHPAD_OIDC_CA_BUNDLE`) and nginx checks the COA entry's certificate against
# it before it forwards a data-pages request (infra/ec2/nginx-site.sh). First boot writes the
# copy (infra/ec2/unified-signin-env.sh); when the CA is replaced, this is what brings the
# copy along — without it every sign-in and every data page fails on a certificate the host
# no longer trusts.
#
# It reads the parameter with the instance role and replaces FILE only when all of this
# holds, so a half-finished change never leaves the host trusting nothing:
#   * the value is a PEM certificate, and a CA's (basicConstraints CA:TRUE);
#   * it differs from the copy (an unchanged CA touches nothing);
#   * with --served-cert: the certificate this console serves was issued by it — the
#     console's certificate comes from the same CA, so a CA that does not match it means
#     the certificate has not been re-issued yet (host-update fetches it just before).
# The file is replaced by a rename in its own directory (0644): a reader sees the old
# certificate or the new one, never a partial file.
#
# Callers: scripts/host-update.sh step 12a through infra/ec2/entry-tls-refresh.sh
# (`refresh_entry_ca`), or an operator on the host. Exit codes: 0 written or already
# current, 2 usage, 3 the parameter could not be read, 4 it is not a CA certificate,
# 5 the served certificate was not issued by it (FILE kept).
set -euo pipefail

OUT=/etc/ssl/launchpad-entry-ca.pem
PARAMETER=
REGION=
SERVED=

die() { echo "entry-ca-cert: $*" >&2; exit 2; }

while [ $# -gt 0 ]; do
  case "$1" in
    --parameter)   [ $# -ge 2 ] || die "--parameter needs a value"; PARAMETER="$2"; shift 2 ;;
    --region)      [ $# -ge 2 ] || die "--region needs a value"; REGION="$2"; shift 2 ;;
    --out)         [ $# -ge 2 ] || die "--out needs a value"; OUT="$2"; shift 2 ;;
    --served-cert) [ $# -ge 2 ] || die "--served-cert needs a value"; SERVED="$2"; shift 2 ;;
    -h|--help)     sed -n '2,29p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *)             die "unknown option: $1" ;;
  esac
done
[ -n "$PARAMETER" ] || die "--parameter is required"
[ -n "$REGION" ] || die "--region is required"

work="$(mktemp -d)"
cleanup() { rm -rf "$work"; }
trap cleanup EXIT

if ! aws ssm get-parameter --name "$PARAMETER" --query Parameter.Value --output text \
      --region "$REGION" >"$work/ca.pem" 2>"$work/aws.err"; then
  # the CLI's message names the parameter and the error code
  echo "entry-ca-cert: cannot read parameter $PARAMETER: $(tr '\n' ' ' <"$work/aws.err" | cut -c1-300)" >&2
  exit 3
fi

# (read into a variable: a pipe into `grep -q` could end openssl early under pipefail)
described="$(openssl x509 -in "$work/ca.pem" -noout -text 2>/dev/null || true)"
case "$described" in
  *"CA:TRUE"*) ;;
  *) echo "entry-ca-cert: parameter $PARAMETER is not a CA certificate" >&2; exit 4 ;;
esac

if [ -f "$OUT" ] && cmp -s "$work/ca.pem" "$OUT"; then
  echo "entry-ca-cert: $OUT is current"
  exit 0
fi

if [ -n "$SERVED" ] && ! openssl verify -CAfile "$work/ca.pem" "$SERVED" >/dev/null 2>&1; then
  echo "entry-ca-cert: the certificate this console serves ($SERVED) was not issued by the" \
    "CA in $PARAMETER; $OUT kept" >&2
  exit 5
fi

staged="$OUT.new.$$"
install -m 0644 "$work/ca.pem" "$staged"
mv -f "$staged" "$OUT"

echo "entry-ca-cert: wrote $OUT (0644) from parameter $PARAMETER"
echo "  subject   $(openssl x509 -in "$OUT" -noout -subject | sed 's/^subject=//')"
echo "  expires   $(openssl x509 -in "$OUT" -noout -enddate | sed 's/^notAfter=//')"
echo "  reload    nginx -t && systemctl reload nginx (nginx reads the file when it starts)"
