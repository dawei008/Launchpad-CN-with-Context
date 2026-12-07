"""Host acceptance uses live process settings and fails closed without disclosing secrets."""
import json
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from tests.test_cn_distribution import REPO, module

ISSUER = "https://192.0.2.10:8443/idp/realms/platform"


@pytest.fixture
def verify():
    return module(REPO / "scripts/verify_deployment_host.py")


def settings(verify, **overrides):
    values = dict.fromkeys(verify.SETTING_KEYS, "")
    values.update(
        account_id="123456789012", region="cn-northwest-1", env_name="n42",
        public_base_url="https://192.0.2.43:8443",
        oidc_issuer=ISSUER, oidc_client_id="launchpad-web", oidc_ca_bundle=__file__,
    )
    return SimpleNamespace(**dict(values, **overrides))


def test_actual_uvicorn_environment_excludes_uv_wrapper(tmp_path, verify):
    for pid, children, args in (
        (11, "12", b"/usr/local/bin/uv\0run\0uvicorn\0app.main:app\0"),
        (12, "13", b"/venv/bin/python\0/venv/bin/uvicorn\0app.main:app\0"),
        (13, "", b"/bin/helper\0"),
    ):
        base = tmp_path / str(pid)
        (base / "task" / str(pid)).mkdir(parents=True)
        (base / "task" / str(pid) / "children").write_text(children)
        (base / "cmdline").write_bytes(args)
        (base / "environ").write_bytes(b"LAUNCHPAD_OIDC_CLIENT_ID=other-client\0")
    (tmp_path / "12" / "environ").write_bytes(
        b"LAUNCHPAD_OIDC_CLIENT_ID=launchpad-web\0LAUNCHPAD_AUTH_PASSWORD=private-test-secret\0",
    )
    pid = verify.backend_process(11, tmp_path)
    assert pid == 12
    assert verify.process_environment(pid, tmp_path)["LAUNCHPAD_OIDC_CLIENT_ID"] == "launchpad-web"


@pytest.mark.parametrize("code,message", [
    ("ValidationError", "Stack does not exist"), ("AccessDenied", "Stack does not exist"),
    ("ValidationError", "invalid name"),
])
def test_host_reads_only_its_own_domain_stack(verify, code, message):
    """One layout, no fallback: a missing `launchpad-memory-domain-<env>` is an error and
    neither the unsuffixed domain nor a memory stack is consulted."""
    calls = []

    def read(region, name):
        calls.append(name)
        raise ClientError({"Error": {"Code": code, "Message": message}}, "DescribeStacks")

    with pytest.raises(ClientError):
        verify.memory_domain_outputs(settings(verify), read)
    assert calls == ["launchpad-memory-domain-n42"]


def test_host_domain_outputs_come_from_the_suffixed_stack(verify):
    read = lambda region, name: {"MemoryDomainEndpoint": f"{region}:{name}"}  # noqa: E731
    assert verify.memory_domain_outputs(settings(verify), read) == {
        "MemoryDomainEndpoint": "cn-northwest-1:launchpad-memory-domain-n42",
    }


@pytest.mark.parametrize("overrides,reason", [
    ({"env_name": ""}, "env_name is empty"),
    ({"env_name": "default"}, "frozen environment"),
])
def test_host_without_a_named_environment_or_own_domain_is_not_acceptable(
    verify, overrides, reason,
):
    read = lambda *a: pytest.fail("looked up a stack for a refused host")  # noqa: E731
    with pytest.raises(verify.VerificationError, match=reason):
        verify.memory_domain_outputs(settings(verify, **overrides), read)


def test_network_error_is_not_swallowed(verify):
    calls = []

    def read(*args):
        calls.append(args)
        raise ConnectionError("network unavailable")

    with pytest.raises(ConnectionError):
        verify.memory_domain_outputs(settings(verify), read)
    assert len(calls) == 1


@pytest.mark.parametrize("key,value", [
    ("env_name", "old"),
    ("oidc_issuer", "https://192.0.2.99:8443/idp/realms/platform"),
    ("oidc_client_id", "another-client"),
    ("public_base_url", "https://192.0.2.99:8443"),
    ("oauth_return_url", "https://192.0.2.99:8443/auth/return"),
    ("policy_gateway_interceptor", True), ("policy_principal_kms_key_id", "expected-key"),
    ("policy_hub_role_arn", "expected-role"), ("policy_engine_endpoints", ["expected-endpoint"]),
])
def test_process_settings_mismatch_is_not_ready(verify, key, value):
    with pytest.raises(verify.VerificationError, match=key):
        verify.verify_settings(settings(verify), {key: value})


def test_nlb_marker_required_for_public_entry(verify, monkeypatch):
    monkeypatch.delenv("LAUNCHPAD_CONSOLE_ENTRY", raising=False)
    with pytest.raises(verify.VerificationError, match="marker"):
        verify.verify_settings(settings(verify), {"console_entry": "public_nlb"})
    monkeypatch.setenv("LAUNCHPAD_CONSOLE_ENTRY", "public_nlb")
    assert verify.verify_settings(settings(verify), {"console_entry": "public_nlb"})


def _console(*, healthy=True, auth_required=True, sso=True, start=302, location=None):
    """The running backend's three answers, as `verify_http` reads them."""
    target = f"{ISSUER}/protocol/openid-connect/auth?client_id=launchpad-web"

    def get(url):
        if url.endswith("/api/health"):
            return SimpleNamespace(
                status_code=200, json=lambda: {"status": "ok" if healthy else "error"})
        if url.endswith("/api/auth/status"):
            return SimpleNamespace(status_code=200, json=lambda: {
                "auth_required": auth_required,
                "sso_login_url": "/api/auth/oidc/login" if sso else None,
            })
        assert url.endswith("/api/auth/oidc/login"), url
        return SimpleNamespace(
            status_code=start, headers={"location": target if location is None else location})

    return SimpleNamespace(get=get), target


def _provider(status=200):
    seen = []
    return SimpleNamespace(
        get=lambda url: seen.append(url) or SimpleNamespace(status_code=status)), seen


def test_api_confirms_unified_sign_in_and_that_the_provider_accepts_this_console(verify):
    client, target = _console()
    provider, seen = _provider()
    assert verify.verify_http(settings(verify), client, provider) == {
        "issuer": ISSUER, "client_id": "launchpad-web", "provider": "accepts",
    }
    assert seen == [target]  # exactly the address the backend redirected to


@pytest.mark.parametrize("console,provider_status,overrides,reason", [
    (dict(healthy=False), 200, {}, "health"),
    (dict(auth_required=False), 200, {}, "authentication is disabled"),
    (dict(sso=False), 200, {}, "no unified sign-in"),
    ({}, 200, {"oidc_issuer": ""}, "no unified sign-in"),
    ({}, 200, {"oidc_issuer": "http://192.0.2.10/realms/x"}, "no unified sign-in"),
    ({}, 200, {"public_base_url": "http://192.0.2.43:8443"}, "not https"),
    ({}, 200, {"oidc_ca_bundle": ""}, "no CA bundle"),
    ({}, 200, {"oidc_ca_bundle": "/nonexistent/ca.pem"}, "no CA bundle"),
    # the backend could not reach the provider: it redirects back to its own sign-in page
    (dict(location="/?auth_error=auth.oidc_unavailable"), 200, {}, "cannot start a sign-in"),
    (dict(start=404), 200, {}, "cannot start a sign-in"),
    (dict(location="https://198.51.100.9/realms/platform/auth"), 200, {}, "cannot start"),
    # the provider does not know this client id / redirect address
    ({}, 400, {}, "refuses this console"),
    ({}, 502, {}, "refuses this console"),
])
def test_anything_short_of_a_working_sign_in_is_not_ready(
    verify, console, provider_status, overrides, reason,
):
    client, _ = _console(**console)
    provider, _ = _provider(provider_status)
    with pytest.raises(verify.VerificationError, match=reason):
        verify.verify_http(settings(verify, **overrides), client, provider)


def test_the_host_acceptance_names_no_password_policy(verify):
    assert not {"auth_password_policy", "auth_password_min_length"} & set(verify.SETTING_KEYS)
    assert {"oidc_issuer", "oidc_client_id"} <= set(verify.SETTING_KEYS)
    # the client secret is a credential: never an expectation, never evidence
    assert "oidc_client_secret" not in verify.SETTING_KEYS


@pytest.mark.parametrize("healthy,bad_shard", [(False, None), (True, 0), (True, 1), (True, None)])
def test_fresh_opensearch_and_every_policy_shard_are_checked(
    verify, monkeypatch, healthy, bad_shard,
):
    from app.policy import dogwood_compiler
    from app.services import aws_clients, bootstrap, memory_bootstrap, policy_engine_control

    configured = settings(verify)
    configured.resources = {
        "memory_os_endpoint": "new-domain", "memory_os_domain_arn": "new-domain-arn",
        "memory_admin_role_arn": "new-role",
    }
    monkeypatch.setattr(bootstrap, "get_stack_outputs", lambda *_: {
        "MemoryDomainEndpoint": "new-domain", "MemoryDomainArn": "new-domain-arn",
        "MemoryAdminRoleArn": "new-role",
    })
    seen = []
    monkeypatch.setattr(aws_clients, "opensearch_http",
                        lambda ctx, endpoint: seen.append((ctx.role_arn, endpoint)) or object())
    monkeypatch.setattr(memory_bootstrap, "probe_memory_substrate", lambda _: (healthy, "private"))
    monkeypatch.setattr(dogwood_compiler, "engine_bin", lambda: "engine")
    monkeypatch.setattr(policy_engine_control, "shard_count", lambda: 2)
    monkeypatch.setattr(policy_engine_control, "call",
                        lambda shard, _: seen.append(shard) or {"ok": shard != bad_shard})
    if not healthy or bad_shard is not None:
        with pytest.raises(verify.VerificationError):
            verify.verify_resources(configured)
    else:
        assert verify.verify_resources(configured) == {"opensearch": "healthy", "policy_shards": 2}
        assert seen == [("new-role", "new-domain"), 0, 1]


def test_unexpected_failure_never_prints_secret_payload(verify, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["verify", "--worker", "--expected", json.dumps({})])
    monkeypatch.setattr(
        verify, "verify_worker",
        lambda _: (_ for _ in ()).throw(ValueError("private-test-secret")),
    )
    assert verify.main() == 1
    output = capsys.readouterr()
    assert "private-test-secret" not in output.err + output.out
    assert "ValueError" in output.err


def test_root_passes_only_live_environment_to_service_user(verify, monkeypatch, capsys):
    monkeypatch.setattr(verify.os, "geteuid", lambda: 0)
    monkeypatch.setattr(verify, "service_pid", lambda: 11)
    monkeypatch.setattr(verify, "backend_process", lambda _: 12)
    live_env = {
        "LAUNCHPAD_AUTH_PASSWORD": "private-test-secret",
    }
    monkeypatch.setattr(verify, "process_environment", lambda _: live_env)
    original_resolve = verify.Path.resolve
    monkeypatch.setattr(
        verify.Path, "resolve",
        lambda path, *a, **kw: verify.REPO / "backend" if str(path) == "/proc/12/cwd"
        else original_resolve(path, *a, **kw),
    )
    commands = []

    def run(args, **kwargs):
        commands.append(args)
        if args[0] == "git":
            return SimpleNamespace(stdout="release\n")
        assert args[:5] == ["/usr/sbin/runuser", "-u", "ubuntu", "-m", "--"]
        assert "-B" in args
        assert kwargs["env"] == live_env
        assert "private-test-secret" not in " ".join(args)
        return SimpleNamespace(returncode=0, stdout='{"opensearch": "healthy"}', stderr="")

    monkeypatch.setattr(verify.subprocess, "run", run)
    verify.verify_host({"commit": "release"})
    output = capsys.readouterr()
    assert "private-test-secret" not in output.out + output.err
    assert json.loads(output.out)["backend_pid"] == 12
    assert len(commands) == 2


# ─── the data pages ─────────────────────────────────────────────────────────────

ENTRY = "https://203.0.113.10:8443"
RUNTIME_CONFIG = {"region": "cn-northwest-1", "apiEndpoint": "/api/coa/data",
                  "agentCoreEndpoint": "/api/coa/agentcore/serve/",
                  "entryCaCertificateUrl": "/downloads/coa-entry-ca.pem",
                  "mcpEndpoint": ENTRY + "/agentcore/mcp/",
                  "authority": ENTRY + "/idp/realms/platform", "clientId": "coa-web"}
SITE = """upstream coa_entry {
  zone coa_entry 64k;
  server 203.0.113.10:8443 max_conns=200;
  keepalive 16;
}
upstream coa_entry_static {
  zone coa_entry_static 64k;
  server 203.0.113.10:8443 max_conns=32;
}
limit_conn_zone $coa_user zone=coa_user_conns:10m;
server {
  listen 8443 ssl default_server;
  server_tokens off;
  location ^~ /api/coa/data/ {
    auth_request /_launchpad_coa_authorize;
    try_files /- @coa_forward_data;
  }
  location ^~ /api/coa/files/ {
    auth_request /_launchpad_coa_authorize;
    try_files /- @coa_forward_files;
  }
  location @coa_forward_data {
    limit_conn coa_user_conns 12;
    proxy_ssl_verify on;
    proxy_pass https://coa_entry$coa_entry_uri;
  }
  location @coa_forward_files {
    limit_conn coa_user_conns 12;
    proxy_ssl_verify on;
    proxy_pass https://coa_entry$coa_entry_uri;
  }
  location ^~ /questions/ {
    proxy_ssl_verify on;
    proxy_pass https://coa_entry_static$coa_static_uri;
  }
}
"""
UNASKED = SITE.replace("""  location ^~ /api/coa/files/ {
    auth_request /_launchpad_coa_authorize;""", """  location ^~ /api/coa/files/ {""")
# a location a browser can address that forwards with the credential itself
DIRECT = SITE.replace("""    auth_request /_launchpad_coa_authorize;
    try_files /- @coa_forward_files;""", """    proxy_pass https://coa_entry$coa_entry_uri;""")
# a site that asks the back end but counts connections by the cookie's text
PER_COOKIE = SITE.replace("limit_conn_zone $coa_user zone=coa_user_conns:10m;",
                          "limit_conn_zone $cookie_launchpad_session zone=coa_user_conns:10m;")
UNCOUNTED = SITE.replace("""  location @coa_forward_files {
    limit_conn coa_user_conns 12;""", """  location @coa_forward_files {""")


def _data_pages_host(tmp_path, *, origin=ENTRY, config=RUNTIME_CONFIG, site=SITE):
    directory = tmp_path / "pages"
    directory.mkdir()
    if origin is not None:
        (directory / "data-pages.env").write_text(f"COA_ENTRY_ORIGIN={origin}\n")
    if config is not None:
        (directory / "runtime-config.json").write_text(
            config if isinstance(config, str) else json.dumps(config))
    site_file = tmp_path / "launchpad"
    if site is not None:
        site_file.write_text(site)
    return {"directory": directory, "site": site_file}


def _no_session(url, headers):
    return SimpleNamespace(status_code=401)


def test_data_pages_are_accepted_when_the_host_forwards_and_the_entry_answers(verify, tmp_path):
    asked, questions = [], []

    def fetch(url):
        asked.append(url)
        return SimpleNamespace(status_code=200)

    def ask(url, headers):
        questions.append((url, headers))
        return SimpleNamespace(status_code=401)

    result = verify.verify_data_pages(ENTRY, fetch, ask=ask, **_data_pages_host(tmp_path))
    assert result == {"data_pages": "forwarded", "coa_entry": ENTRY, "client_id": "coa-web"}
    assert asked == [ENTRY + "/healthz"]  # the entry's own health endpoint, nothing with data
    # nginx's own question, as nginx marks it, without anybody's session
    assert questions == [("http://127.0.0.1:8000/api/coa/authorize",
                          {"X-Launchpad-Subrequest": "data-pages", "X-Original-Method": "GET"})]


@pytest.mark.parametrize(("host", "status", "message"), [
    ({"origin": None}, 200, "no data-pages settings"),
    ({"origin": "https://198.51.100.9:8443"}, 200, "no data-pages settings"),   # another entry
    ({"config": None}, 200, "no usable runtime configuration"),
    ({"config": "<html>"}, 200, "no usable runtime configuration"),
    ({"config": {**RUNTIME_CONFIG, "authority": ""}}, 200, "incomplete"),
    ({"config": {**RUNTIME_CONFIG, "clientId": ""}}, 200, "incomplete"),
    ({"config": {**RUNTIME_CONFIG, "apiEndpoint": ENTRY + "/api"}}, 200, "incomplete"),
    ({"config": {**RUNTIME_CONFIG, "apiEndpoint": "/coa/api"}}, 200, "incomplete"),  # relative
    ({"config": {**RUNTIME_CONFIG, "agentCoreEndpoint": ENTRY + "/agentcore/serve/"}}, 200,
     "incomplete"),
    ({"config": {**RUNTIME_CONFIG, "mcpEndpoint": "/coa/agentcore/mcp/"}}, 200, "incomplete"),
    ({"site": None}, 200, "does not forward"),
    ({"site": SITE.replace("203.0.113.10:8443", "198.51.100.9:8443")}, 200, "does not forward"),
    ({"site": SITE.replace("proxy_ssl_verify on;", "proxy_ssl_verify off;", 1)}, 200,
     "does not forward"),
    ({"site": SITE + "upstream other {\n  server 198.51.100.9:443;\n}\n"}, 200,
     "does not forward"),                                                       # a second target
    ({"site": UNASKED}, 200, "without asking the back end"),
    ({"site": SITE.replace("auth_request /_launchpad_coa_authorize;", "")}, 200,
     "without asking the back end"),
    ({"site": DIRECT}, 200, "without asking the back end"),
    ({"site": PER_COOKIE}, 200, "does not limit data-pages requests per account"),
    ({"site": UNCOUNTED}, 200, "does not limit data-pages requests per account"),
    ({}, 502, "does not answer"),
    ({}, 404, "does not answer"),
])
def test_data_pages_that_cannot_work_are_not_ready(verify, tmp_path, host, status, message):
    with pytest.raises(verify.VerificationError, match=message):
        verify.verify_data_pages(ENTRY, lambda url: SimpleNamespace(status_code=status),
                                 ask=_no_session, **_data_pages_host(tmp_path, **host))


def test_the_site_this_repository_renders_is_one_the_check_accepts(verify, tmp_path):
    """The check reads the text of the live site: it must follow the real rendering, not
    this file's shortened copy of it."""
    rendered = subprocess.run(
        ["bash", "-c", '. "$1" && render_nginx_site true 8443 /srv/dist 8000 "" "$2"', "_",
         str(Path(__file__).resolve().parents[2] / "infra" / "ec2" / "nginx-site.sh"), ENTRY],
        check=True, capture_output=True, text=True).stdout
    assert rendered.count("@coa_forward_") >= 6
    result = verify.verify_data_pages(
        ENTRY, lambda url: SimpleNamespace(status_code=200), ask=_no_session,
        **_data_pages_host(tmp_path, site=rendered))
    assert result["data_pages"] == "forwarded"


@pytest.mark.parametrize("status", [404, 204, 200, 403, 500, 503])
def test_a_back_end_that_does_not_answer_nginxs_question_is_not_ready(verify, tmp_path, status):
    """404: no data pages in the back end. 204 without a session would be worse."""
    entry = []
    with pytest.raises(verify.VerificationError, match="does not answer nginx's question"):
        verify.verify_data_pages(
            ENTRY, lambda url: entry.append(url) or SimpleNamespace(status_code=200),
            ask=lambda url, headers: SimpleNamespace(status_code=status),
            **_data_pages_host(tmp_path))
    assert entry == []


def test_the_entry_is_asked_over_tls_that_trusts_the_entry_ca_only(verify, tmp_path, monkeypatch):
    built = []

    class Client:
        def __init__(self, **kwargs):
            built.append(kwargs)
            self.local = "verify" not in kwargs

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, url, headers=None):
            assert url.startswith("http://127.0.0.1:8000/") == self.local
            return SimpleNamespace(status_code=401 if self.local else 200)

    monkeypatch.setattr(verify.httpx, "Client", Client)
    verify.verify_data_pages(ENTRY, **_data_pages_host(tmp_path))
    assert built == [{"timeout": 15, "trust_env": False},
                     {"timeout": 15, "trust_env": False, "verify": verify.ENTRY_CA}]


def test_the_host_calls_out_from_the_address_the_deployment_recorded(verify):
    assert verify.verify_host_address("192.0.2.77", lambda: "192.0.2.77") == {
        "host_address": "192.0.2.77"}
    for actual in ("192.0.2.78", ""):   # another address, or the metadata service is silent
        with pytest.raises(verify.VerificationError, match="not the stack's PublicIp"):
            verify.verify_host_address("192.0.2.77", lambda actual=actual: actual)


def test_the_hosts_address_is_read_from_the_metadata_service_with_a_session_token(
    verify, monkeypatch
):
    calls = []

    class Client:
        def __init__(self, **kwargs):
            calls.append(("client", kwargs))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def put(self, url, headers):
            calls.append(("put", url, headers))
            return SimpleNamespace(status_code=200, text="session-token")

        def get(self, url, headers):
            calls.append(("get", url, headers))
            return SimpleNamespace(status_code=200, text="192.0.2.77\n")

    monkeypatch.setattr(verify.httpx, "Client", Client)
    assert verify._imds_public_ipv4() == "192.0.2.77"
    assert calls == [
        ("client", {"timeout": 5, "trust_env": False}),
        ("put", "http://169.254.169.254/latest/api/token",
         {"X-aws-ec2-metadata-token-ttl-seconds": "60"}),
        ("get", "http://169.254.169.254/latest/meta-data/public-ipv4",
         {"X-aws-ec2-metadata-token": "session-token"}),
    ]


def test_the_deployment_tells_the_host_which_entry_to_expect(tmp_path):
    deploy = module(REPO / "scripts/deploy_cn.py")
    cfg = {"account_id": "123456789012", "region": "cn-northwest-1", "environment": "lab",
           "console_entry": "public_nlb", "parameters": {"CoaEntryOrigin": ENTRY}}
    outputs = {"ConsoleUrl": "https://192.0.2.10:8443", "PolicyPrincipalKeyArn": "k",
               "OpsRoleName": "r", "PrivateIp": "10.0.0.5",
               "PolicySubnetIds": "subnet-0aaaaaaaaaaaaaaaa,subnet-0bbbbbbbbbbbbbbbb",
               "PolicyInterceptorSecurityGroupId": "sg-0cccccccccccccccc"}
    script = deploy.verification_script(cfg, outputs, {"commit": "c" * 40})
    expected = json.loads(shlex.split(script.split("--expected ", 1)[1])[0])
    assert expected["coa_entry_origin"] == ENTRY
    # the running back end must hold the interceptor's network as the stack reports it
    assert expected["policy_interceptor_subnet_ids"] == [
        "subnet-0aaaaaaaaaaaaaaaa", "subnet-0bbbbbbbbbbbbbbbb"]
    assert expected["policy_interceptor_security_group_id"] == "sg-0cccccccccccccccc"
    assert {"policy_interceptor_subnet_ids", "policy_interceptor_security_group_id"} <= set(
        module(REPO / "scripts/verify_deployment_host.py").SETTING_KEYS)
    assert "host_address" not in expected          # a stack without the output
    outputs["PublicIp"] = "192.0.2.77"
    script = deploy.verification_script(cfg, outputs, {"commit": "c" * 40})
    expected = json.loads(shlex.split(script.split("--expected ", 1)[1])[0])
    assert expected["host_address"] == "192.0.2.77"


# ─── the ledger is on the data volume ──────────────────────────────────────────

VOLUME = "vol-0123456789abcdef0"


def _host_state(verify, tmp_path, **changed):
    mount = tmp_path / "state"
    data = tmp_path / "checkout" / "data"
    data.mkdir(parents=True)
    mount.mkdir()
    (mount / ".launchpad-host-state").write_text(f"env=v3\nvolume={VOLUME}\n")
    world = {
        "mounted": {mount, data}, "device": "/dev/nvme1n1", "serial": VOLUME.replace("-", ""),
        "marker_env": "v3", **changed,
    }
    if world["marker_env"] != "v3":
        (mount / ".launchpad-host-state").write_text(f"env={world['marker_env']}\n")

    def output(command):
        if command[0] == "findmnt":
            assert command[-1] == str(mount)
            return world["device"]
        # the device's serial and nothing else is asked: no backup timer, no bucket
        assert command[0] == "lsblk" and command[-1] == world["device"]
        return world["serial"]

    expected = {"data_volume_id": VOLUME, "env_name": "v3"}
    return verify.verify_host_state(
        expected, data_dir=data, mount=mount,
        ismount=lambda path: Path(path) in world["mounted"], output=output,
    )


def test_a_host_whose_ledger_is_on_its_data_volume_is_accepted(verify, tmp_path):
    assert _host_state(verify, tmp_path) == {"data_volume": VOLUME}


@pytest.mark.parametrize(("changed", "message"), [
    ({"mounted": set()}, "not on the data volume"),
    ({"serial": "vol0ffffffffffffffff"}, "is not the stack's DataVolumeId"),
    ({"device": ""}, "is not the stack's DataVolumeId"),
    ({"marker_env": "zz"}, "not marked as this environment's"),
])
def test_a_ledger_that_is_not_on_this_environments_data_volume_is_not_ready(
    verify, tmp_path, changed, message,
):
    with pytest.raises(verify.VerificationError, match=message):
        _host_state(verify, tmp_path, **changed)


def test_only_the_data_directory_itself_being_mounted_counts(verify, tmp_path):
    # the state mount is there but data/ is a plain directory on the root disk
    mount = tmp_path / "state"
    with pytest.raises(verify.VerificationError, match="not on the data volume"):
        _host_state(verify, tmp_path, mounted={mount})
