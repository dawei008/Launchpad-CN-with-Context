# COA unified entry. Build context: this directory.
#
#   docker build -t coa-entry entry/
#
# Same base as the other COA images: amazonlinux:2023-minimal pinned by digest (supply-chain integrity; patch
# currency comes from the dnf upgrade below), digest as used across the repository.
# BASE_IMAGE and PIP_INDEX_URL can point at mirrors reachable from the build host.
ARG BASE_IMAGE=public.ecr.aws/amazonlinux/amazonlinux:2023-minimal@sha256:fe18d1ee02440b6480eb4a045be052e9aeaf9bf5029368f09d3425ddab2bfa0a
FROM ${BASE_IMAGE}

# `--releasever=latest` makes the upgrade effective: AL2023 otherwise stays on the repository snapshot the base
# image was cut from.
RUN dnf upgrade -y --releasever=latest && \
    dnf install -y --releasever=latest python3.12 python3.12-pip && \
    dnf clean all && rm -rf /var/cache/dnf

# Exact versions with hashes, wheels only: nothing is resolved or compiled at build time.
ARG PIP_INDEX_URL=https://pypi.org/simple
COPY requirements.txt /tmp/requirements.txt
RUN python3.12 -m venv /opt/venv && \
    /opt/venv/bin/pip install --no-cache-dir --disable-pip-version-check --require-hashes --only-binary=:all: \
        --index-url "${PIP_INDEX_URL}" -r /tmp/requirements.txt && \
    rm /tmp/requirements.txt

# Prefer IPv4 unless built with PREFER_IPV4=false (same reason as the other images: in a dual-stack subnet without
# IPv6 egress, IPv6-first connects stall long enough to expire a SigV4 signature).
ARG PREFER_IPV4=true
RUN if [ "$PREFER_IPV4" = "true" ]; then echo "precedence ::ffff:0:0/96 100" >> /etc/gai.conf; fi

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PATH=/opt/venv/bin:$PATH PYTHONPATH=/app
COPY src/coa_entry /app/coa_entry

# The task's root file system is read-only; /tmp is its one writable place (the mirrored web app, temporary
# files), a task volume mounted there by the task definition. On Fargate such a volume is created owned by root
# with mode 0755 - not writable by this image's user - UNLESS the image declares the same path with VOLUME: then
# the ECS data plane gives the volume the ownership and mode the path has in the image ("Use bind mounts with
# Amazon ECS", considerations: "By default, the volume permissions are set to 0755 and the owner as root. You
# can customize these permissions in the Dockerfile"). So: own it, then declare it. The path must stay equal to
# the mount's containerPath in infra/lib/constructs/cn/entry/public-entry.ts (a test compares them).
RUN chown 10001:10001 /tmp && chmod 0700 /tmp
VOLUME ["/tmp"]

# Numeric UID, no useradd (as in the other images). The process needs no write access outside /tmp.
USER 10001
# Fail the build if the installed wheels cannot import what the service imports.
RUN python -c "import coa_entry.__main__"
EXPOSE 8443
ENTRYPOINT ["python", "-m", "coa_entry"]
