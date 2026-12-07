"""Read-only host acceptance, using the running service's environment and identity.

Run as root from the backend uv environment. Secrets read from /proc stay in memory
and are passed only as the child process environment, never arguments or evidence.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from botocore.exceptions import ClientError

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "backend"))
sys.path.insert(0, str(REPO))

from scripts.env_guard import FrozenEnvironmentError, require_env_name  # noqa: E402

# Only these nonsecret deployment settings may appear in an expectation or evidence.
SETTING_KEYS = (
    "account_id", "region", "env_name", "public_base_url", "oauth_return_url",
    "oidc_issuer", "oidc_client_id", "policy_gateway_interceptor",
    "policy_principal_kms_key_id", "policy_hub_role_arn", "policy_engine_endpoints",
    "policy_interceptor_subnet_ids", "policy_interceptor_security_group_id",
)
# Compared like the others when the deployment names one, and reported only then: the
# evidence of a deployment that names none holds the other keys only.
OPTIONAL_SETTING_KEYS = ("model_key_parameter",)


SSO_LOGIN_PATH = "/api/auth/oidc/login"
# Written at first boot by infra/ec2/unified-signin-env.sh; the console's certificate
# (infra/ec2/entry-tls-cert.sh) chains to it.
ENTRY_CA = "/etc/ssl/launchpad-entry-ca.pem"


# The data pages: what infra/ec2/data-pages.sh wrote and infra/ec2/nginx-site.sh rendered.
DATA_PAGES_DIR = Path("/etc/nginx/launchpad-data-pages")
NGINX_SITE = Path("/etc/nginx/sites-available/launchpad")


# The data volume: where infra/ec2/data-volume.sh mounted it, and the marker it wrote.
STATE_MOUNT = Path("/var/lib/launchpad-state")
STATE_MARKER = ".launchpad-host-state"


class VerificationError(RuntimeError):
    """A safe, deliberately nonsecret diagnostic."""


def service_pid() -> int:
    result = subprocess.run(
        ["systemctl", "show", "launchpad-backend", "-p", "MainPID", "-p", "ActiveState",
         "-p", "SubState"],
        check=True, capture_output=True, text=True, timeout=15,
    )
    fields = dict(row.split("=", 1) for row in result.stdout.splitlines() if "=" in row)
    if fields.get("ActiveState") != "active" or fields.get("SubState") != "running":
        raise VerificationError("Backend systemd service is not running")
    pid = int(fields.get("MainPID", "0"))
    if pid <= 0:
        raise VerificationError("Backend systemd service has no live MainPID")
    return pid


def backend_process(main_pid: int, proc: Path = Path("/proc")) -> int:
    """uv may remain MainPID; select its actual single uvicorn descendant."""
    candidates = []

    def visit(pid: int, depth: int = 0) -> None:
        args = (proc / str(pid) / "cmdline").read_bytes().split(b"\0")
        children = (proc / str(pid) / "task" / str(pid) / "children").read_text().split()
        for child in children:
            visit(int(child), depth + 1)
        if b"app.main:app" in args and any(b"uvicorn" in arg for arg in args):
            candidates.append((depth, pid))

    visit(main_pid)
    deepest = max((depth for depth, _ in candidates), default=-1)
    workers = [pid for depth, pid in candidates if depth == deepest]
    if len(workers) != 1:
        raise VerificationError("Expected one running uvicorn backend in the systemd process tree")
    return workers[0]


def process_environment(pid: int, proc: Path = Path("/proc")) -> dict[str, str]:
    # Do not log this mapping: it includes the configured admin/model credentials.
    rows = (proc / str(pid) / "environ").read_bytes().split(b"\0")
    return dict(os.fsdecode(row).split("=", 1) for row in rows if b"=" in row)


def memory_domain_outputs(settings, read_outputs) -> dict:
    """Outputs of the environment's own domain stack, `launchpad-memory-domain-<env>`.
    A backend without a named environment would be reading the frozen default
    environment's domain: not acceptable, and never looked up."""
    try:
        env_name = require_env_name(settings.env_name, source="Running backend env_name")
    except FrozenEnvironmentError as exc:
        raise VerificationError(str(exc)) from None
    return read_outputs(settings.region, f"launchpad-memory-domain-{env_name}")


def verify_settings(settings, expected: dict) -> dict:
    for key in (*SETTING_KEYS, *OPTIONAL_SETTING_KEYS):
        if key in expected and getattr(settings, key) != expected[key]:
            raise VerificationError(f"Running backend setting {key} differs from deployment")
    if expected.get("console_entry") == "public_nlb":
        if os.environ.get("LAUNCHPAD_CONSOLE_ENTRY") != "public_nlb":
            raise VerificationError("Running backend is missing its public_nlb entry marker")
    reported = (*SETTING_KEYS, *(key for key in OPTIONAL_SETTING_KEYS if key in expected))
    return {key: getattr(settings, key) for key in reported}


def verify_http(settings, client, provider=None) -> dict:
    """The console is gated and signs users in at the identity provider it was given.

    Three facts, none of them a secret: the gate is on; the backend advertises the
    provider sign-in; and starting a sign-in reaches the provider and is ACCEPTED by it —
    the backend's own 302 is followed once to the provider's authorization endpoint, which
    answers its sign-in page only for a client id and a redirect URI it has registered
    (a console address that is not the registered one is a 400 there, and would be a
    dead end for every user). `provider` is the client for that one call; it trusts the
    CA bundle the backend itself uses and nothing else.
    """
    health = client.get("http://127.0.0.1:8000/api/health")
    if health.status_code != 200 or health.json().get("status") != "ok":
        raise VerificationError("Running backend health is not ok")
    response = client.get("http://127.0.0.1:8000/api/auth/status")
    if response.status_code != 200:
        raise VerificationError("Running backend auth status is unavailable")
    auth = response.json()
    if auth.get("auth_required") is not True:
        raise VerificationError("Running backend authentication is disabled")
    issuer = settings.oidc_issuer
    if not issuer.startswith("https://") or auth.get("sso_login_url") != SSO_LOGIN_PATH:
        raise VerificationError("Running backend has no unified sign-in configured")
    if not settings.public_base_url.startswith("https://"):
        raise VerificationError("Running backend's public address is not https")
    if not (settings.oidc_ca_bundle and Path(settings.oidc_ca_bundle).is_file()):
        raise VerificationError("Running backend has no CA bundle for the identity provider")
    start = client.get(f"http://127.0.0.1:8000{SSO_LOGIN_PATH}")
    target = start.headers.get("location", "")
    if start.status_code != 302 or not target.startswith(f"{issuer}/"):
        # the backend redirects to /?auth_error=<code> when it cannot reach the provider
        raise VerificationError("Running backend cannot start a sign-in at the identity provider")
    if provider is None:
        with httpx.Client(timeout=15, trust_env=False, verify=settings.oidc_ca_bundle) as owned:
            answer = owned.get(target)
    else:
        answer = provider.get(target)
    if answer.status_code != 200:
        raise VerificationError(
            "The identity provider refuses this console's client or redirect address"
        )
    return {"issuer": issuer, "client_id": settings.oidc_client_id, "provider": "accepts"}


IMDS = "http://169.254.169.254/latest"


def _imds_public_ipv4() -> str:
    """The instance's public IPv4 as the metadata service reports it (IMDSv2): the
    Elastic IP once one is associated — the address its outbound calls come from."""
    with httpx.Client(timeout=5, trust_env=False) as client:
        token = client.put(f"{IMDS}/api/token",
                           headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"})
        if token.status_code != 200:
            return ""
        answer = client.get(f"{IMDS}/meta-data/public-ipv4",
                            headers={"X-aws-ec2-metadata-token": token.text})
        return answer.text.strip() if answer.status_code == 200 else ""


def verify_host_address(planned: str, probe=_imds_public_ipv4) -> dict:
    """The address the host calls out from is the one the deployment recorded for it.

    COA's entry limits connections per source address and treats ONE address —
    SCL_LAUNCHPAD_HOST_ADDRESS: the Elastic IP the addresses stack holds for this host,
    which the host stack associates and reports as its `PublicIp` output — as "every user
    of the console", and accepts the console's tokens from it alone. If the host's real
    address differs (the Elastic IP was not associated, the instance was replaced), the
    entry would refuse the data pages and count the console as an ordinary source,
    without any error anywhere on the host.
    """
    actual = probe()
    if not actual or actual != planned:
        raise VerificationError(
            "The host's public address is not the stack's PublicIp: COA's entry would not "
            "recognise the console host"
        )
    return {"host_address": actual}


# nginx's question to the back end before it forwards a data-pages request
# (infra/ec2/nginx-site.sh, backend services/data_pages.py)
AUTHORIZE_URL = "http://127.0.0.1:8000/api/coa/authorize"
AUTHORIZE_MARK = {"X-Launchpad-Subrequest": "data-pages", "X-Original-Method": "GET"}


def verify_data_pages(origin: str, fetch=None, *, directory: Path = DATA_PAGES_DIR,
                      site: Path = NGINX_SITE, ask=None) -> dict:
    """The console's data pages can work: the host forwards to the planned COA entry, only
    after the back end allowed it, and that entry answers the host.

    Five facts, none of them a secret: the host recorded the planned origin; the runtime
    configuration the pages fetch names the two same-origin paths their requests go to
    (and, for the MCP page to show, the entry's own MCP address, the issuer and a client);
    the live nginx site forwards to that origin and no other, verifies its certificate,
    asks the back end first and counts what is in flight per account; the back end
    answers that question — 401 for a request
    without a session (a 404 would mean it has no data pages: no unified sign-in, or the
    scope switched off); and the entry's health endpoint answers from this host over TLS
    that verifies against the entry CA — the same CA file nginx checks the entry with, so
    a wrong CA, a wrong address or a closed path fails here rather than as a 503 on every
    data page.
    """
    recorded = directory / "data-pages.env"
    if not recorded.is_file() or recorded.read_text().strip() != f"COA_ENTRY_ORIGIN={origin}":
        raise VerificationError("Host has no data-pages settings for the planned COA entry")
    try:
        config = json.loads((directory / "runtime-config.json").read_text())
    except (OSError, ValueError):
        raise VerificationError("Host has no usable runtime configuration for the data pages") \
            from None
    if (not str(config.get("authority", "")).startswith("https://") or not config.get("clientId")
            or config.get("apiEndpoint") != "/api/coa/data"
            or config.get("agentCoreEndpoint") != "/api/coa/agentcore/serve/"
            or config.get("mcpEndpoint") != f"{origin}/agentcore/mcp/"):
        raise VerificationError("Runtime configuration of the data pages is incomplete")
    target = urlsplit(origin)
    upstream = f"{target.hostname}:{target.port or 443}"
    rendered = site.read_text() if site.is_file() else ""
    servers = {line.split()[1].rstrip(";") for line in rendered.splitlines()
               if line.strip().startswith("server ") and line.strip().endswith(";")}
    if servers != {upstream} or "proxy_ssl_verify on;" not in rendered \
            or "proxy_ssl_verify off" in rendered:
        raise VerificationError("The nginx site does not forward the data pages to the COA entry")
    # A request is forwarded with a credential from internal locations only
    # (`@coa_forward_…`), and every location that sends a request there asked the back end
    # first.
    blocks = rendered.split("\n  location ")
    forwarding = [block for block in blocks
                  if "proxy_pass https://coa_entry$coa_entry_uri;" in block]
    gates = [block for block in blocks
             if "@coa_forward_" in block and not block.startswith("@coa_forward_")]
    if (not forwarding or not gates
            or not all(block.startswith("@coa_forward_") for block in forwarding)
            or not all("auth_request /_launchpad_coa_authorize;" in block for block in gates)):
        raise VerificationError(
            "The nginx site forwards data-pages requests without asking the back end")
    # … where what is in flight is counted by the account the back end named (counting by
    # the cookie's text would count one person once per cookie)
    if ("limit_conn_zone $coa_user " not in rendered
            or not all("limit_conn coa_user_conns " in block for block in forwarding)):
        raise VerificationError(
            "The nginx site does not limit data-pages requests per account")
    if ask is None:
        with httpx.Client(timeout=15, trust_env=False) as local:
            allowed = local.get(AUTHORIZE_URL, headers=AUTHORIZE_MARK)
    else:
        allowed = ask(AUTHORIZE_URL, AUTHORIZE_MARK)
    if allowed.status_code != 401:
        raise VerificationError(
            "The back end does not answer nginx's question for the data pages "
            f"(HTTP {allowed.status_code}; 401 expected without a session)")
    if fetch is None:
        with httpx.Client(timeout=15, trust_env=False, verify=ENTRY_CA) as owned:
            answer = owned.get(f"{origin}/healthz")
    else:
        answer = fetch(f"{origin}/healthz")
    if answer.status_code != 200:
        raise VerificationError("The COA entry does not answer this host")
    return {"data_pages": "forwarded", "coa_entry": origin, "client_id": config["clientId"]}


def _output(command: list[str]) -> str:
    done = subprocess.run(command, capture_output=True, text=True, timeout=15)
    return done.stdout.strip() if done.returncode == 0 else ""


def verify_host_state(expected: dict, *, data_dir: Path | None = None,
                      mount: Path = STATE_MOUNT, ismount=os.path.ismount,
                      output=_output) -> dict:
    """The ledger is on the stack's data volume — not on the root disk that goes with the
    instance."""
    volume = expected["data_volume_id"]
    ledger_dir = (data_dir or REPO / "data").resolve()
    if not ismount(mount) or not ismount(ledger_dir):
        raise VerificationError("The ledger directory is not on the data volume (not mounted)")
    device = output(["findmnt", "-n", "-o", "SOURCE", str(mount)])
    serial = output(["lsblk", "-dn", "-o", "SERIAL", device]) if device else ""
    if serial != volume.replace("-", ""):
        raise VerificationError("The mounted data volume is not the stack's DataVolumeId")
    try:
        marker = (mount / STATE_MARKER).read_text(encoding="utf-8").splitlines()
    except OSError:
        marker = []
    if f"env={expected.get('env_name')}" not in marker:
        raise VerificationError("The data volume is not marked as this environment's")
    return {"data_volume": volume}


def verify_resources(settings) -> dict:
    from app.policy.dogwood_compiler import engine_bin
    from app.services import aws_clients, bootstrap, memory_bootstrap
    from app.services import policy_engine_control as control
    from app.services.workspace import WorkspaceContext

    outputs = memory_domain_outputs(settings, bootstrap.get_stack_outputs)
    resources = settings.resources
    for key, output in (
        ("memory_os_endpoint", "MemoryDomainEndpoint"), ("memory_os_domain_arn", "MemoryDomainArn"),
    ):
        if resources.get(key) != outputs[output]:
            raise VerificationError(f"Configured {key} differs from the selected domain stack")
    if outputs.get("MemoryAdminRoleArn"):
        if resources.get("memory_admin_role_arn") != outputs["MemoryAdminRoleArn"]:
            raise VerificationError("Configured memory admin role differs from the selected stack")
    if resources.get("memory_unavailable_reason"):
        raise VerificationError("Memory bootstrap is degraded")
    ctx = WorkspaceContext(
        account_id=settings.account_id, region=settings.region,
        role_arn=resources.get("memory_admin_role_arn") or None,
    )
    healthy, _ = memory_bootstrap.probe_memory_substrate(
        aws_clients.opensearch_http(ctx, resources["memory_os_endpoint"]),
    )
    if not healthy:
        raise VerificationError("Selected OpenSearch substrate is not healthy")
    engine_bin()
    for shard in range(control.shard_count()):
        if control.call(shard, {"op": "status"}).get("ok") is not True:
            raise VerificationError(f"Policy shard {shard} refused its status check")
    return {"opensearch": "healthy", "policy_shards": control.shard_count()}


def verify_worker(expected: dict) -> dict:
    from app.core.config import get_settings

    settings = get_settings()
    actual = verify_settings(settings, expected)
    with httpx.Client(timeout=15, trust_env=False) as client:
        sign_in = verify_http(settings, client)
    return {
        "settings": actual, "sign_in": sign_in, **verify_resources(settings),
    }


def verify_host(expected: dict) -> None:
    if os.geteuid() != 0:
        raise VerificationError("Host verification must run as root to inspect the service")
    main_pid = service_pid()
    pid = backend_process(main_pid)
    if Path(f"/proc/{pid}/cwd").resolve() != REPO / "backend":
        raise VerificationError("Backend process is running from another checkout")
    commit = subprocess.run(
        ["git", "-c", f"safe.directory={REPO}", "-C", str(REPO), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True, timeout=15,
    ).stdout.strip()
    if expected.get("commit") and commit != expected["commit"]:
        raise VerificationError("Host checkout differs from the deployment release")
    environment = process_environment(pid)
    # runuser supplies the same supplementary groups as the systemd User=ubuntu
    # service. The OpenSearch and socket probes must not use root's privileges.
    result = subprocess.run(
        ["/usr/sbin/runuser", "-u", "ubuntu", "-m", "--", sys.executable, "-B", str(Path(__file__)),
         "--worker", "--expected", json.dumps(expected)],
        env=environment, cwd=REPO / "backend", capture_output=True, text=True, timeout=300,
    )
    if result.returncode:
        # The worker only emits safe diagnostics; unexpected exception text is suppressed.
        print(result.stderr.strip(), file=sys.stderr)
        raise VerificationError("Running backend acceptance failed")
    if service_pid() != main_pid or backend_process(main_pid) != pid:
        raise VerificationError("Backend restarted during verification; retry acceptance")
    # The console serves the certificate the entry CA issued for its PUBLIC address, so
    # that is the address checked, against that CA. The separate direct address behind a
    # public NLB is an operator's way in and is not named by that certificate.
    origin = expected.get("public_base_url")
    if origin and urlsplit(origin).scheme == "https":
        result_tls = subprocess.run(
            ["openssl", "verify", "-CAfile", ENTRY_CA, "-verify_ip", urlsplit(origin).hostname,
             "/etc/nginx/launchpad-tls/cert.pem"],
            capture_output=True, timeout=15,
        )
        if result_tls.returncode:
            raise VerificationError(
                "Console TLS certificate is not the entry CA's for the planned address"
            )
    pages = verify_data_pages(expected["coa_entry_origin"]) if expected.get("coa_entry_origin") \
        else {}
    address = verify_host_address(expected["host_address"]) if expected.get("host_address") \
        else {}
    host_state = verify_host_state(expected) if expected.get("data_volume_id") \
        else {}
    print(json.dumps({"backend_pid": pid, "commit": commit, **json.loads(result.stdout), **pages,
                      **address, **host_state}))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected", default="{}", help="nonsecret deployment settings JSON")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        expected = json.loads(args.expected)
        if args.worker:
            print(json.dumps(verify_worker(expected)))
        else:
            verify_host(expected)
    except VerificationError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        # Settings/AWS/HTTP exception strings can contain credentials or response data.
        code = exc.response["Error"]["Code"] if isinstance(exc, ClientError) else type(exc).__name__
        print(f"Host verification failed ({code}); inspect the service privately", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
