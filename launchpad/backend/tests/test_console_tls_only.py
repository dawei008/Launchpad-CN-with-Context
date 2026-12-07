"""The console has one transport: TLS. No setting, request header or deployment
config offers a plaintext entry."""
import re
import subprocess

import pytest
from fastapi.testclient import TestClient

from app.core.config import BUILTIN_ADMIN_USERNAME, Settings, get_settings
from app.main import create_app
from app.routers import auth
from tests.accounts import PROD_ADMIN_PASSWORD
from tests.test_cn_distribution import INTERCEPTOR_OUTPUTS, REPO, config, module


@pytest.fixture
def prod(monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_RUN_MODE", "prod")
    monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", BUILTIN_ADMIN_USERNAME)  # prod accepts no other
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", PROD_ADMIN_PASSWORD)
    get_settings.cache_clear()
    with TestClient(create_app()) as client:
        yield client
    get_settings.cache_clear()


def test_production_session_is_secure_whatever_the_settings_say():
    # `auth_cookie_secure` can only force Secure ON (dev); nothing turns it off in prod.
    assert auth.cookie_secure(Settings(run_mode="prod", auth_cookie_secure=False))
    assert auth.cookie_secure(Settings(run_mode="dev", auth_cookie_secure=True))
    assert not auth.cookie_secure(Settings(run_mode="dev"))


def test_forwarded_plain_scheme_does_not_weaken_the_production_session(prod):
    response = prod.post(
        "/api/auth/login",
        json={"username": BUILTIN_ADMIN_USERNAME, "password": PROD_ADMIN_PASSWORD},
        headers={"X-Forwarded-Proto": "http"},
    )
    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{auth.COOKIE_NAME}=")
    assert "Secure" in cookie and "HttpOnly" in cookie
    # exactly one session cookie name: a second request under plain http reads the same one
    assert list(response.cookies) == [auth.COOKIE_NAME]
    assert response.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"


def test_production_pins_https_on_every_response(prod):
    for path in ("/api/health", "/api/auth/status"):
        response = prod.get(path)
        assert "strict-transport-security" in response.headers, path


def test_deployment_passes_no_transport_setting_to_the_host(tmp_path):
    path, _ = config(tmp_path)
    deploy = module(REPO / "scripts/deploy_cn.py")
    read = deploy.read_config(path)
    outputs = {
        "ConsoleUrl": "https://192.0.2.11:8443", "DirectConsoleUrl": "https://192.0.2.10:8443",
        "PolicyPrincipalKeyArn": "key", "OpsRoleName": "ops", "PrivateIp": "10.0.0.1",
        **INTERCEPTOR_OUTPUTS,
    }
    settings = deploy.policy_settings(read, outputs)
    assert set(settings) == {
        "public_base_url", "policy_gateway_interceptor",
        "policy_principal_kms_key_id", "policy_hub_role_arn", "policy_engine_endpoints",
        # where the interceptor is attached: the host stack's two outputs
        "policy_interceptor_subnet_ids", "policy_interceptor_security_group_id",
    }
    assert settings["public_base_url"] == outputs["ConsoleUrl"]
    command = deploy.verification_script(read, outputs, {"commit": "a" * 40})
    assert '"public_base_url": "https://192.0.2.11:8443"' in command
    assert "http://" not in command


def test_fresh_verifier_reports_only_the_checked_settings():
    verify = module(REPO / "scripts/verify_deployment_host.py")
    values = {key: f"value-{key}" for key in verify.SETTING_KEYS}
    running = type("Running", (), values)()
    assert verify.verify_settings(running, {}) == values


def test_host_installer_accepts_only_an_https_console_origin():
    script = (REPO / "scripts/install_policy_host.sh").read_text()
    [pattern] = re.findall(r'"\$PUBLIC_ORIGIN" =~ (\S+) \]\]', script)
    assert pattern.startswith("^https://") and "http|" not in pattern and "|http" not in pattern
    # the script's own pattern, evaluated by bash: a plaintext origin is refused
    probe = f'[[ "$1" =~ {pattern} ]]'
    assert subprocess.run(["bash", "-c", probe, "_", "https://192.0.2.11:8443"]).returncode == 0
    assert subprocess.run(["bash", "-c", probe, "_", "http://192.0.2.11:8443"]).returncode == 1


def test_console_entry_helper_parses():
    subprocess.run(["bash", "-n", str(REPO / "scripts/install_policy_host.sh")], check=True)
