#!/usr/bin/env bash
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

# Starts Keycloak. Before that, puts the certificate authorities the deployment hands in
# as PEM text (KC_TRUSTED_CA_PEM) into a file and names it in KC_TRUSTSTORE_PATHS, in
# addition to whatever that variable already lists.
#
# Why: Keycloak calls applications of the environment over https (back-channel logout to
# the Launchpad console), and their certificates are signed by the entry's own authority.
# A container on Fargate gets that certificate as a value (an ECS secret read from the SSM
# parameter that holds it), not as a file. The certificate is public; nothing secret is
# written. Without the variable this script only starts Keycloak.
set -euo pipefail

if [ -n "${KC_TRUSTED_CA_PEM:-}" ]; then
  case "$KC_TRUSTED_CA_PEM" in
    *"-----BEGIN CERTIFICATE-----"*"-----END CERTIFICATE-----"*) ;;
    *)
      echo "KC_TRUSTED_CA_PEM holds no PEM certificate; refusing to start with a truststore nobody asked for" >&2
      exit 1
      ;;
  esac
  ca_file="${TMPDIR:-/tmp}/kc-trusted-ca.pem"
  printf '%s\n' "$KC_TRUSTED_CA_PEM" >"$ca_file"
  export KC_TRUSTSTORE_PATHS="${KC_TRUSTSTORE_PATHS:+$KC_TRUSTSTORE_PATHS,}$ca_file"
  unset KC_TRUSTED_CA_PEM
fi

exec /opt/keycloak/bin/kc.sh "$@"
