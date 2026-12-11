#!/usr/bin/env bash
# Install or refresh the Feishu channel process on the console host (as root).
#
#   sudo scripts/install_feishu_channel.sh [--root <launchpad dir>] [--dry-run]
#
# It is run by scripts/feishu-channel.sh when a channel is registered, and by
# scripts/host-update.sh on a host that has one, so an upgrade refreshes the code and
# restarts the process after the back end. On a host without a registered channel it
# installs the files and starts nothing.
#
# What it makes (docs/cn/interfaces/deploy.md §16):
#   the system user launchpad-feishu      no login, no home, no group but its own
#   /opt/launchpad-feishu/app              the package (root's, read-only to the process)
#   /opt/launchpad-feishu/venv             its dependencies from channels/feishu/uv.lock, with
#                                          hashes, on the SYSTEM python (the process cannot
#                                          see /home, where uv keeps its own interpreters)
#   /opt/launchpad-feishu/bin/fetch-app-secret   root's step that reads the application secret
#   /etc/systemd/system/launchpad-feishu{,-secret}.service
# The process's own state is /var/lib/launchpad-feishu (systemd's StateDirectory).
set -euo pipefail
die() { echo "install-feishu-channel: $*" >&2; exit 1; }
ROOT_RAW="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DRY_RUN=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --root) [ "$#" -ge 2 ] || die "--root needs a directory"; ROOT_RAW="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done
SOURCE="$ROOT_RAW/channels/feishu"
[ -d "$SOURCE/feishu_channel" ] || die "$ROOT_RAW has no channels/feishu — give the Launchpad directory with --root"
PREFIX="${LAUNCHPAD_FEISHU_PREFIX:-/opt/launchpad-feishu}"
ETC="${LAUNCHPAD_FEISHU_ETC:-/etc/launchpad-feishu}"
SYSTEMD_DIR="${LAUNCHPAD_SYSTEMD_DIR:-/etc/systemd/system}"
SERVICE_USER="launchpad-feishu"
SYSTEM_PYTHON="${LAUNCHPAD_FEISHU_PYTHON:-/usr/bin/python3}"
run() { if [ "$DRY_RUN" = 1 ]; then printf '  + %s\n' "$*"; else "$@"; fi; }
[ "$DRY_RUN" = 1 ] || [ "$(id -u)" = 0 ] || die "run as root on the console host (or --dry-run)"
UV="${UV:-}"
if [ -z "$UV" ]; then
  for cand in "$(command -v uv || true)" /usr/local/bin/uv; do
    if [ -n "$cand" ] && [ -x "$cand" ]; then UV="$cand"; break; fi
  done
fi
[ -n "$UV" ] || die "uv not found (PATH, /usr/local/bin/uv) — set UV=/path/to/uv"
[ -x "$SYSTEM_PYTHON" ] || die "$SYSTEM_PYTHON is missing: the process runs on the system's python"

echo "install-feishu-channel: user $SERVICE_USER, files under $PREFIX"
if ! getent passwd "$SERVICE_USER" >/dev/null; then
  run useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin \
    --user-group "$SERVICE_USER"
fi
run install -d -m 0755 -o root -g root "$PREFIX" "$PREFIX/bin"
run install -d -m 0755 -o root -g root "$ETC"
# the package: replaced whole, root's, readable
run rm -rf "$PREFIX/app.new"
run install -d -m 0755 -o root -g root "$PREFIX/app.new/feishu_channel"
for f in "$SOURCE"/feishu_channel/*.py; do
  run install -m 0644 -o root -g root "$f" "$PREFIX/app.new/feishu_channel/"
done
run install -m 0644 -o root -g root "$SOURCE/README.md" "$PREFIX/README.md"
run install -m 0755 -o root -g root "$SOURCE/packaging/fetch-app-secret" "$PREFIX/bin/fetch-app-secret"
# the dependencies: exactly the locked ones, each checked against its hash
REQ="$PREFIX/requirements.txt"
if [ "$DRY_RUN" = 1 ]; then
  printf '  + %s export --frozen --no-dev --no-emit-project (from %s) > %s\n' "$UV" "$SOURCE" "$REQ"
else
  (cd "$SOURCE" && "$UV" export --frozen --no-dev --no-emit-project --format requirements-txt \
    --output-file "$REQ" >/dev/null)
  chmod 0644 "$REQ"
fi
if [ ! -x "$PREFIX/venv/bin/python" ]; then
  run "$UV" venv --python "$SYSTEM_PYTHON" "$PREFIX/venv"
fi
run "$UV" pip sync --python "$PREFIX/venv/bin/python" --require-hashes "$REQ"
run rm -rf "$PREFIX/app.old"
if [ -d "$PREFIX/app" ]; then run mv "$PREFIX/app" "$PREFIX/app.old"; fi
run mv "$PREFIX/app.new" "$PREFIX/app"
run rm -rf "$PREFIX/app.old"
for unit in launchpad-feishu.service launchpad-feishu-secret.service; do
  run install -m 0644 -o root -g root "$SOURCE/packaging/$unit" "$SYSTEMD_DIR/$unit"
done
run systemctl daemon-reload

if [ -r "$ETC/channel.env" ] && [ -r "$ETC/channel-key" ]; then
  echo "install-feishu-channel: a channel is registered on this host — (re)starting the process"
  run systemctl enable launchpad-feishu-secret.service launchpad-feishu.service
  # the secret's unit first: it restarts the process with it (PartOf)
  run systemctl restart launchpad-feishu-secret.service
  run systemctl restart launchpad-feishu.service
  if [ "$DRY_RUN" != 1 ]; then
    sleep 3
    systemctl is-active --quiet launchpad-feishu.service \
      || die "launchpad-feishu.service did not stay up — journalctl -u launchpad-feishu -u launchpad-feishu-secret"
  fi
  echo "install-feishu-channel: launchpad-feishu.service is running"
else
  echo "install-feishu-channel: no channel is registered on this host ($ETC/channel.env): nothing is started"
fi
