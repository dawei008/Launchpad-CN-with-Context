import json
import logging

import pytest
from coa_entry import FORWARDED_TOKEN_HEADER
from coa_entry.accesslog import JsonFormatter
from coa_entry.config import ConfigError, load_config

from .conftest import World
from .fakes import SigningKey, make_token

BASE = {"ENTRY_PUBLIC_ORIGIN": "https://203.0.113.10:8443", "AWS_REGION": "cn-northwest-1"}


@pytest.fixture
def records(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.INFO)
    return caplog


def rendered(caplog: pytest.LogCaptureFixture) -> str:
    # Only the entry's own loggers: the test servers (the fakes, and the entry under aiohttp's TestServer) also
    # write aiohttp's access log, which the real process turns off (see test_e2e.py for its actual output).
    formatter = JsonFormatter()
    return "\n".join(formatter.format(record) for record in caplog.records if record.name.startswith("coa_entry"))


async def test_access_log_has_route_status_user_and_no_secret(
    world: World, signing_key: SigningKey, records: pytest.LogCaptureFixture
) -> None:
    token = make_token(signing_key)
    await world.client.post(
        "/agentcore/serve/", json={"query": "secret question"}, headers={"Authorization": f"Bearer {token}"}
    )
    await world.client.get("/authenticate/?code=AUTHCODE123&state=STATE456")
    await world.client.get(
        "/api/x?token=QUERYSECRET", headers={"Authorization": f"Bearer {token}", "Cookie": "sid=COOKIESECRET"}
    )
    await world.client.post("/agentcore/serve/", json={}, headers={"Authorization": "Bearer garbage.token.value"})
    await world.client.get("/healthz")

    output = rendered(records)
    lines = [json.loads(line) for line in output.splitlines() if '"logger": "coa_entry.access"' in line]
    assert [line["path"] for line in lines] == ["/agentcore/serve/", "/authenticate/", "/api/x", "/agentcore/serve/"]
    first = lines[0]
    assert first["route"] == "agentcore-serve" and first["status"] == 200 and first["user"] == "5f0c0f6e-user"
    assert first["upstream_status"] == 200 and first["upstream_request_id"].startswith("aws-req-")
    assert len(first["request_id"]) == 32 and first["client_ip"] == "127.0.0.1"
    assert lines[3]["status"] == 401 and lines[3]["auth_failure"] == "token is not a JWT"

    for secret in (
        token,
        token.split(".")[2],
        "AUTHCODE123",
        "STATE456",
        "QUERYSECRET",
        "COOKIESECRET",
        "garbage.token",
        "secret question",
    ):
        assert secret not in output
    assert FORWARDED_TOKEN_HEADER not in output


async def test_refused_requests_are_logged_with_the_reason(world: World, records: pytest.LogCaptureFixture) -> None:
    from .rawhttp import get, raw_request

    await raw_request(world.port, get("/idp/realms/platform/../../admin/"))
    line = json.loads([entry for entry in rendered(records).splitlines() if "bad-request" in entry][0])
    assert line["status"] == 400 and line["refused"] == "dot segment"


def test_minimal_configuration_needs_tls_material() -> None:
    with pytest.raises(ConfigError, match="No TLS material"):
        load_config(BASE)
    config = load_config(
        {**BASE, "ENTRY_TLS_SECRET_ARN": "arn:aws-cn:secretsmanager:cn-northwest-1:111122223333:secret:x"}
    )
    assert config.listen_port == 8443 and config.public_host == "203.0.113.10:8443" and config.public_port == 8443
    assert config.oidc_issuer is None and config.ssm_prefix is None


@pytest.mark.parametrize(
    "change",
    [
        {"ENTRY_PUBLIC_ORIGIN": "http://203.0.113.10:8443"},
        {"ENTRY_PUBLIC_ORIGIN": "https://203.0.113.10:8443/path"},
        {"AWS_REGION": ""},
        {"ENTRY_SSM_PREFIX": "coa/dev/entry"},
        {"ENTRY_SSM_PREFIX": "/coa/dev/entry/"},
        {"ENTRY_OIDC_ISSUER": "https://203.0.113.10:8443/idp/realms/platform"},  # without audiences and JWKS
        {
            "ENTRY_OIDC_ISSUER": "https://203.0.113.10:8443/idp/realms/platform/",
            "ENTRY_OIDC_MCP_AUDIENCES": "coa-mcp-cli",
            "ENTRY_OIDC_JWKS_URI": "http://idp.internal:8081/certs",
        },
        {"ENTRY_TLS_CERT_FILE": "/tmp/cert.pem"},
        {"ENTRY_AGENTCORE_ENDPOINT": "http://plain.example"},
        {"ENTRY_LISTEN_PORT": "eight"},
        {"ENTRY_SITE_BUCKET": "b", "ENTRY_SITE_LOCAL_DIR": "/srv/site"},
    ],
)
def test_unusable_configuration_is_refused_at_start(change: dict) -> None:
    with pytest.raises(ConfigError):
        load_config({**BASE, "ENTRY_ALLOW_PLAINTEXT": "true", **change})


@pytest.mark.parametrize("realm", ["lab", "master", "coa", "  ", "platform/x"])
def test_the_forwarded_realm_is_not_a_setting(realm: str) -> None:
    """ENTRY_IDP_REALM is not read: the configuration is the same with it and without."""
    plain = {**BASE, "ENTRY_ALLOW_PLAINTEXT": "true"}
    assert load_config({**plain, "ENTRY_IDP_REALM": realm}) == load_config(plain)
    assert not hasattr(load_config(plain), "idp_realm")


def test_the_content_security_policy_of_a_web_application_is_not_a_setting() -> None:
    """The entry serves no web application: a variable that lists where pages may connect is not read."""
    plain = {**BASE, "ENTRY_ALLOW_PLAINTEXT": "true"}
    with_it = {**plain, "ENTRY_CSP_CONNECT_SRC": "https://ok.example; script-src *"}
    assert load_config(with_it) == load_config(plain)
    assert not hasattr(load_config(plain), "csp_connect_src")


def test_tls_context_from_pem_leaves_no_key_file_behind(tmp_path, monkeypatch) -> None:
    import ssl
    import tempfile

    from coa_entry.tls import context_from_pem

    from .certs import make_ca_and_leaf

    _, leaf, key = make_ca_and_leaf()
    created: list[str] = []
    real_mkstemp = tempfile.mkstemp

    def recording_mkstemp(dir=None):  # noqa: A002 - mirrors tempfile's parameter name
        if dir == "/dev/shm":
            raise PermissionError("read-only")  # as on a host without a writable /dev/shm
        descriptor, name = real_mkstemp(dir=str(tmp_path))
        created.append(name)
        return descriptor, name

    monkeypatch.setattr(tempfile, "mkstemp", recording_mkstemp)
    context = context_from_pem(leaf, key)
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    assert len(created) == 1 and list(tmp_path.iterdir()) == []
    with pytest.raises(ssl.SSLError):
        context_from_pem(leaf, make_ca_and_leaf()[2])  # a key that does not belong to the certificate
    assert list(tmp_path.iterdir()) == []


def test_header_name_is_the_one_the_shared_module_defines() -> None:
    """The entry image does not ship ``coa_common``, so it carries the literal; this keeps the two equal."""
    from coa_common.agentcore_inbound import AGENTCORE_SIGNING_NAME as shared_signing_name
    from coa_common.agentcore_inbound import FORWARDED_TOKEN_HEADER as shared
    from coa_entry.sigv4 import AGENTCORE_SIGNING_NAME

    assert shared == FORWARDED_TOKEN_HEADER
    assert shared_signing_name == AGENTCORE_SIGNING_NAME


def test_the_image_installs_exactly_the_versions_these_tests_run_with() -> None:
    """``requirements.txt`` (what the image installs) pins the versions of the environment the suite runs in.

    If this fails after the repository's lock file moved, regenerate the pins (entry/README.md) so that what is
    deployed is what was tested.
    """
    import re
    from importlib.metadata import version
    from pathlib import Path

    pins = dict(
        re.findall(
            r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", (Path(__file__).parents[1] / "requirements.txt").read_text(), re.M
        )
    )
    assert {"aiohttp", "multidict", "yarl", "botocore", "boto3", "pyjwt", "cryptography"} <= set(pins)
    differing = {name: (pin, version(name)) for name, pin in pins.items() if version(name) != pin}
    assert differing == {}, f"pinned for the image vs installed for the tests: {differing}"


@pytest.mark.parametrize(
    ("uri", "domains", "accepted"),
    [
        ("https://203.0.113.10:8443/idp/realms/platform/protocol/openid-connect/certs", "", True),
        ("http://idp.coa-dev.local:8081/certs", "coa-dev.local", True),
        ("http://idp.coa-dev.local:8081/certs", "other.local, coa-dev.local", True),
        ("http://10.0.3.7:8081/certs", "", True),
        ("http://127.0.0.1:8081/certs", "", True),
        ("http://localhost:8081/certs", "", True),
        ("http://LOCALHOST:8081/certs", "", True),
        ("http://localhost.evil.example/certs", "", False),  # only the bare name is the loopback host
        ("http://notlocalhost/certs", "", False),
        ("http://evil-localhost:8081/certs", "", False),
        ("http://idp.coa-dev.local:8081/certs", "", False),  # the namespace was not declared internal
        ("http://idp.coa-dev.local.evil.example/certs", "coa-dev.local", False),
        ("http://evilcoa-dev.local/certs", "coa-dev.local", False),
        ("http://203.0.113.10:8081/certs", "coa-dev.local", False),  # a public address, in clear text
        ("http://idp.example.com/certs", "coa-dev.local", False),
        ("ftp://idp.coa-dev.local/certs", "coa-dev.local", False),
    ],
)
def test_signing_keys_are_fetched_in_clear_text_only_from_an_internal_host(uri: str, domains: str, accepted: bool):
    env = {
        **BASE,
        "ENTRY_ALLOW_PLAINTEXT": "true",
        "ENTRY_OIDC_ISSUER": "https://203.0.113.10:8443/idp/realms/platform",
        "ENTRY_OIDC_MCP_AUDIENCES": "coa-mcp-cli",
        "ENTRY_OIDC_JWKS_URI": uri,
        "ENTRY_OIDC_INTERNAL_JWKS_DOMAINS": domains,
    }
    if accepted:
        assert load_config(env).oidc_jwks_uri == uri
    else:
        with pytest.raises(ConfigError, match="ENTRY_OIDC_JWKS_URI"):
            load_config(env)


def test_connection_caps_have_defaults_that_need_many_addresses_and_reject_settings_that_do_not() -> None:
    env = {**BASE, "ENTRY_ALLOW_PLAINTEXT": "true"}
    limits = load_config(env).limits
    assert (limits.max_connections, limits.max_connections_per_address, limits.reserved_for_internal) == (2000, 50, 16)
    with pytest.raises(ConfigError, match="ENTRY_MAX_CONNECTIONS_PER_ADDRESS"):
        load_config({**env, "ENTRY_MAX_CONNECTIONS": "100", "ENTRY_MAX_CONNECTIONS_PER_ADDRESS": "11"})
    assert load_config({**env, "ENTRY_MAX_CONNECTIONS": "100", "ENTRY_MAX_CONNECTIONS_PER_ADDRESS": "10"})
    with pytest.raises(ConfigError, match="ENTRY_RESERVED_INTERNAL_CONNECTIONS"):
        load_config({**env, "ENTRY_RESERVED_INTERNAL_CONNECTIONS": "1001"})
