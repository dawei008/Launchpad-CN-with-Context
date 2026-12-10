# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

# Self-hosted OIDC identity provider for regions without Amazon Cognito.
#
# Keycloak (Apache-2.0) with the build-time options fixed, so the container starts with
# `start --optimized` and no augmentation step at boot:
#   db=postgres               the only storage the deployment uses (Amazon RDS)
#   http-relative-path=/idp   the entry service forwards /idp/... without rewriting
#   health-enabled=true       /idp/health/ready on the management port (9000)
#   cache=local               one task; no JGroups clustering ports, no peer discovery
#
# KEYCLOAK_IMAGE can point at a mirror of the same tag (for example a private ECR copy)
# when quay.io is not reachable from the build host.
# Pinned by tag and by digest (the multi-architecture index: amd64 and arm64).
ARG KEYCLOAK_IMAGE=quay.io/keycloak/keycloak:26.8.2@sha256:7e66a96e4739239070aeaf72e4c5decf0f7f682cfc725b9f7ea2b336eaba38b3

FROM ${KEYCLOAK_IMAGE} AS builder
ENV KC_DB=postgres \
    KC_CACHE=local \
    KC_HEALTH_ENABLED=true \
    KC_HTTP_RELATIVE_PATH=/idp
RUN /opt/keycloak/bin/kc.sh build

FROM ${KEYCLOAK_IMAGE}
COPY --from=builder /opt/keycloak/ /opt/keycloak/
# Repeated so that `start --optimized` sees the same values the build persisted.
ENV KC_DB=postgres \
    KC_CACHE=local \
    KC_HEALTH_ENABLED=true \
    KC_HTTP_RELATIVE_PATH=/idp
# The sign-in pages in the console's look: a login theme of style sheets and the sign-in page's introduction, on top
# of Keycloak's own (themes/platform/login/theme.properties). The realm names it (idp/init/idp_init.py, LOGIN_THEME);
# themes are read when the server runs, so this is no part of the build above.
COPY themes/platform /opt/keycloak/themes/platform
# Starts kc.sh after writing the deployment's trusted CA, if one is handed in, to a file (see the script).
COPY --chmod=0755 entrypoint.sh /opt/keycloak/bin/coa-entrypoint.sh
USER 1000
ENTRYPOINT ["/opt/keycloak/bin/coa-entrypoint.sh"]
CMD ["start", "--optimized"]
