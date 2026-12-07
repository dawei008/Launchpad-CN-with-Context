#!/usr/bin/env bash
# Pick up a renewed console certificate — sourced (never executed) by scripts/host-update.sh.
#
#   refresh_entry_tls_cert <env-file> <tls-dir> [run-hook]
#
# The certificate nginx serves on a unified sign-in host is issued by the entry CA and kept
# in Secrets Manager by the identity stack, which renews it there (it is valid 397 days).
# The host only reads it. This fetches the current one through infra/ec2/entry-tls-cert.sh
# (which replaces the pair only after checking it) and, when the certificate changed, runs
# `nginx -t` and reloads nginx. An unchanged certificate never touches nginx.
#
#   <env-file>  /etc/launchpad/env: LAUNCHPAD_CONSOLE_TLS_SECRET (the template's
#               ConsoleTlsSecretName — a name, not a secret; infra/ec2/bootstrap-host.sh
#               writes it at first boot) and LAUNCHPAD_REGION
#   <tls-dir>   /etc/nginx/launchpad-tls
#   [run-hook]  the caller's command wrapper (host-update's `run`: --dry-run prints the
#               command instead of running it)
#
# (`refresh_entry_ca` below does the same for the CA's own certificate.)
#
# Never aborts the update: a host without the file, a host that serves its own self-signed
# certificate, a secret that cannot be read, a pair that does not check out — each is a
# line (a WARNING where an operator has something to do) and the previous pair stays.
# Always returns 0.

refresh_entry_tls_cert() {
  local env_file="$1" tls_dir="$2" hook="${3:-}"
  local here secret region before after rc
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [ ! -r "$env_file" ]; then
    echo "  skipped — no readable $env_file"
    return 0
  fi
  secret="$(grep -E '^LAUNCHPAD_CONSOLE_TLS_SECRET=' "$env_file" | tail -1 | cut -d= -f2- || true)"
  region="$(grep -E '^LAUNCHPAD_REGION=' "$env_file" | tail -1 | cut -d= -f2- || true)"
  if [ -z "$secret" ]; then
    echo "  skipped — this host serves its own self-signed certificate" \
      "($env_file has no LAUNCHPAD_CONSOLE_TLS_SECRET)"
    return 0
  fi
  if [ -z "$region" ]; then
    echo "  WARNING: $env_file names a certificate secret but no LAUNCHPAD_REGION;" \
      "certificate not refreshed"
    return 0
  fi
  before="$(_entry_tls_fingerprint "$tls_dir/cert.pem")"
  rc=0
  $hook bash "$here/entry-tls-cert.sh" --secret "$secret" --region "$region" \
    --out-dir "$tls_dir" || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "  WARNING: the console certificate could not be refreshed from $secret (exit $rc);" \
      "nginx keeps the previous one — re-run infra/ec2/entry-tls-cert.sh before it expires"
    return 0
  fi
  after="$(_entry_tls_fingerprint "$tls_dir/cert.pem")"
  if [ "$before" = "$after" ]; then
    echo "  certificate unchanged — nginx not reloaded"
    return 0
  fi
  echo "  certificate renewed — reloading nginx"
  if ! $hook nginx -t >/dev/null 2>&1; then
    echo "  WARNING: nginx -t fails with the renewed certificate; nginx not reloaded"
    return 0
  fi
  $hook systemctl reload nginx \
    || echo "  WARNING: nginx reload failed; it still serves the previous certificate"
  return 0
}

# Follow a replaced entry CA — sourced with the function above, called right after it.
#
#   refresh_entry_ca <env-file> <ca-file> <tls-dir> [run-hook]
#
# The host keeps a copy of the entry CA's certificate (<ca-file>,
# /etc/ssl/launchpad-entry-ca.pem): the backend trusts it for its calls to the identity
# provider and nginx checks the COA entry's certificate against it. First boot writes it;
# without this a replaced CA would leave the host trusting the old one. This fetches the
# current certificate through infra/ec2/entry-ca-cert.sh (which replaces the copy only
# after checking it — on a host that serves the entry's certificate, also that the
# certificate just refreshed above was issued by it) and, when the copy changed, runs
# `nginx -t` and reloads nginx: nginx reads the file when it loads its configuration. The
# backend reads it at every call to the provider and needs nothing.
#
#   <env-file>  /etc/launchpad/env: LAUNCHPAD_ENTRY_CA_PARAMETER (the template's
#               EntryCaCertificateParameter — a name; infra/ec2/bootstrap-host.sh writes it
#               at first boot) and LAUNCHPAD_REGION
#
# Never aborts the update, like the function above: every outcome is a line, a WARNING
# where an operator has something to do, and the previous copy stays. Always returns 0.
refresh_entry_ca() {
  local env_file="$1" ca_file="$2" tls_dir="$3" hook="${4:-}"
  local here parameter region before after rc
  local -a served=()
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [ ! -r "$env_file" ]; then
    echo "  skipped — no readable $env_file"
    return 0
  fi
  parameter="$(grep -E '^LAUNCHPAD_ENTRY_CA_PARAMETER=' "$env_file" | tail -1 | cut -d= -f2- || true)"
  region="$(grep -E '^LAUNCHPAD_REGION=' "$env_file" | tail -1 | cut -d= -f2- || true)"
  if [ -z "$parameter" ]; then
    echo "  entry CA: skipped — this host does not use the entry CA" \
      "($env_file has no LAUNCHPAD_ENTRY_CA_PARAMETER)"
    return 0
  fi
  if [ -z "$region" ]; then
    echo "  WARNING: $env_file names the entry CA's parameter but no LAUNCHPAD_REGION;" \
      "entry CA not refreshed"
    return 0
  fi
  # a host that serves the entry's certificate: the CA must be the one that issued it
  if grep -qE '^LAUNCHPAD_CONSOLE_TLS_SECRET=.' "$env_file"; then
    served=(--served-cert "$tls_dir/cert.pem")
  fi
  before="$(_entry_tls_fingerprint "$ca_file")"
  rc=0
  $hook bash "$here/entry-ca-cert.sh" --parameter "$parameter" --region "$region" \
    --out "$ca_file" "${served[@]}" || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "  WARNING: the entry CA could not be refreshed from $parameter (exit $rc);" \
      "$ca_file keeps the previous certificate — if the CA was replaced, sign-in and the" \
      "data pages fail until infra/ec2/entry-ca-cert.sh succeeds"
    return 0
  fi
  after="$(_entry_tls_fingerprint "$ca_file")"
  if [ "$before" = "$after" ]; then
    echo "  entry CA unchanged — nginx not reloaded"
    return 0
  fi
  echo "  entry CA replaced — reloading nginx"
  if ! $hook nginx -t >/dev/null 2>&1; then
    echo "  WARNING: nginx -t fails with the new entry CA; nginx not reloaded"
    return 0
  fi
  $hook systemctl reload nginx \
    || echo "  WARNING: nginx reload failed; it still checks the entry against the previous CA"
  return 0
}

# SHA-256 of the certificate file, or `none` when there is none yet
_entry_tls_fingerprint() {
  if [ -r "$1" ]; then sha256sum "$1" | cut -d' ' -f1; else echo none; fi
}
