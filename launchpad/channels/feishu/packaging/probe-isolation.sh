#!/usr/bin/env bash
# What the channel process can and cannot reach, tried for real on the console host.
#
#   sudo channels/feishu/packaging/probe-isolation.sh [--unit /etc/systemd/system/launchpad-feishu.service]
#
# Starts a short-lived unit with the SAME [Service] restrictions as the installed
# launchpad-feishu.service (its user, its network rules, its view of the file system) and
# tries, from inside: the instance metadata service, the console's settings, /home, the data
# volume, root's copy of the application secret, the system bus, listening on a port — all
# of which must fail — and the back end's loopback port, name resolution and an event
# loop, which must work. One PASS / FAIL line each;
# exit 1 when anything is not as it must be. Reads no secret and changes nothing.
set -euo pipefail
UNIT="/etc/systemd/system/launchpad-feishu.service"
[ "${1:-}" != "--unit" ] || { UNIT="$2"; shift 2; }
[ "$(id -u)" = 0 ] || { echo "probe-isolation: run as root" >&2; exit 2; }
[ -r "$UNIT" ] || { echo "probe-isolation: $UNIT is not installed" >&2; exit 2; }
PYTHON="${LAUNCHPAD_FEISHU_PREFIX:-/opt/launchpad-feishu}/venv/bin/python"
BACKEND="$(sed -n 's/^LAUNCHPAD_URL=//p' /etc/launchpad-feishu/channel.env 2>/dev/null | head -n 1 || true)"
BACKEND="${BACKEND:-http://127.0.0.1:8000}"
props=()
while IFS= read -r line; do
  case "$line" in
    User=*|Group=*|UMask=*|IPAddress*=*|RestrictAddressFamilies=*|SocketBindDeny=*|Protect*=*|\
    InaccessiblePaths=*|Private*=*|ProcSubset=*|NoNewPrivileges=*|CapabilityBoundingSet=*|\
    AmbientCapabilities=*|Restrict*=*|LockPersonality=*|SystemCall*=*)
      props+=(-p "$line") ;;
  esac
done < <(sed -n '/^\[Service\]/,/^\[/p' "$UNIT")
[ "${#props[@]}" -gt 10 ] || { echo "probe-isolation: $UNIT carries no restrictions to try" >&2; exit 2; }
systemd-run --wait --pipe --quiet --collect "${props[@]}" \
  --setenv=PROBE_BACKEND="$BACKEND" "$PYTHON" - <<'PY'
import asyncio, os, pwd, socket, sys, urllib.request

failed = 0
def line(ok, what, seen=""):
    global failed
    failed += 0 if ok else 1
    print(("PASS  " if ok else "FAIL  ") + what + (f"   ({seen})" if seen and not ok else ""), flush=True)

def cannot_connect(host, family):
    s = socket.socket(family, socket.SOCK_STREAM)
    s.settimeout(3)
    try:
        s.connect((host, 80))
    except OSError as error:
        return True, type(error).__name__
    finally:
        s.close()
    return False, "connected"

def cannot_read(path):
    try:
        if os.path.isdir(path):
            return (not os.listdir(path)), "listed entries"
        with open(path, "rb") as handle:
            handle.read(1)
    except OSError as error:
        return True, type(error).__name__
    return False, "read it"

user = pwd.getpwuid(os.getuid()).pw_name
line(user == "launchpad-feishu" and os.getuid() != 0, "runs as its own user, not root", user)
ok, seen = cannot_connect("169.254.169.254", socket.AF_INET)
line(ok, "cannot reach the instance metadata service (IPv4)", seen)
ok, seen = cannot_connect("fd00:ec2::254", socket.AF_INET6)
line(ok, "cannot reach the instance metadata service (IPv6)", seen)
for path, what in (("/etc/launchpad/env", "the console's settings"), ("/home", "/home (the checkout, the ledger, the session secret)"),
                   ("/var/lib/launchpad-state", "the data volume"), ("/run/launchpad-feishu-secret/app-secret", "root's copy of the application secret")):
    ok, seen = cannot_read(path)
    line(ok, f"cannot read {what}", seen)
for path in ("/run/dbus/system_bus_socket", "/run/snapd.socket"):
    if not os.path.exists(path):
        line(True, f"{path} is not there")
        continue
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(path)
        line(False, f"cannot connect to {path}", "connected")
    except OSError as error:
        line(True, f"cannot connect to {path}", type(error).__name__)
    finally:
        s.close()
# SocketBindDeny=any: a systemd before 250, or one built without the BPF framework (Ubuntu
# 24.04's 255 is: `systemctl --version` shows -BPF_FRAMEWORK), accepts the line and does
# not enforce it. This line is then FAIL on such a host, and that FAIL alone is expected
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    line(False, "cannot listen on a port", "listening on 127.0.0.1:%d — SocketBindDeny is not enforced by this systemd" % s.getsockname()[1])
except OSError as error:
    line(True, "cannot listen on a port", type(error).__name__)
finally:
    s.close()
try:
    asyncio.new_event_loop().close()   # the SDK's loop needs its own socket pair (AF_UNIX)
    line(True, "can start an event loop")
except OSError as error:
    line(False, "can start an event loop", type(error).__name__)
for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_CONTAINER_CREDENTIALS_FULL_URI"):
    line(name not in os.environ, f"has no {name}")
try:
    with urllib.request.urlopen(os.environ["PROBE_BACKEND"] + "/api/health", timeout=5) as answer:
        line(answer.status == 200, "reaches the back end on loopback", str(answer.status))
except OSError as error:
    line(False, "reaches the back end on loopback", type(error).__name__)
try:
    socket.getaddrinfo("open.feishu.cn", 443)
    line(True, "resolves the chat platform's name")
except OSError as error:
    line(False, "resolves the chat platform's name", type(error).__name__)
sys.exit(1 if failed else 0)
PY
