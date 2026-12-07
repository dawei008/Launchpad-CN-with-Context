# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

# JWKS-only listener for the self-hosted identity provider.
#
# Runs as a second container in the identity provider's task. Token verifiers inside
# the VPC (API authorizer, MCP server, serve runtime, entry service) are admitted to
# this port only. It answers GET on the realm's key document and 404 on everything
# else, so a verifier can read the signing keys and cannot reach the admin API, the
# master realm or the login endpoints on Keycloak's own port.
#
# nginx (BSD-2-Clause), unprivileged variant: runs as uid 101, listens above 1024.
# NGINX_IMAGE can point at a mirror of the same tag.
ARG NGINX_IMAGE=nginxinc/nginx-unprivileged:1.28-alpine@sha256:7377697a821c131a924a7105fafbe7414db4e9fcc77a6f08f776f33f141ec3f8
FROM ${NGINX_IMAGE}

# Rendered to /etc/nginx/conf.d/default.conf by the image's entrypoint (envsubst).
COPY default.conf.template /etc/nginx/templates/default.conf.template

# Port to listen on and Keycloak's address inside the task. The realm whose keys are served is
# fixed in the template (`platform`, the one realm of the environment).
ENV JWKS_LISTEN_PORT=8081 \
    JWKS_UPSTREAM=127.0.0.1:8080
