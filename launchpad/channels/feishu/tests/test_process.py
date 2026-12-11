"""What the process is built from: where it may connect, what it is given, what it keeps
on disk, and what it does not carry at all."""

from __future__ import annotations

import http.server
import pathlib
import re
import stat
import threading
import tomllib

import pytest

from feishu_channel import config
from feishu_channel.launchpad import Launchpad, loopback_origin
from feishu_channel.store import SEEN_SECONDS, Store

from .conftest import KEY

ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("url", ["http://127.0.0.1:8000", "http://127.0.0.1:8000/",
                                 "http://[::1]:8000"])
def test_launchpad_is_reached_on_loopback(url):
    assert loopback_origin(url).startswith("http://")


@pytest.mark.parametrize("url", [
    "https://127.0.0.1:8443", "http://10.0.0.5:8000", "http://console.example:8000",
    "http://169.254.169.254:80", "http://127.0.0.1", "http://127.0.0.1:8000/v1",
    "http://user@127.0.0.1:8000", "http://localhost:8000", "",
])
def test_launchpad_is_reached_nowhere_else(url):
    with pytest.raises(ValueError):
        loopback_origin(url)
    with pytest.raises(ValueError):
        Launchpad(url, KEY)


def environment(tmp_path, **over):
    credentials = tmp_path / "credentials"
    credentials.mkdir(exist_ok=True)
    (credentials / "app-secret").write_text("the-app-secret\n")
    (credentials / "channel-key").write_text(KEY + "\n")
    env = {"FEISHU_APP_ID": "cli_x", "FEISHU_TENANT_KEY": "t1", "LAUNCHPAD_AGENT_ID": "a1",
           "LAUNCHPAD_URL": "http://127.0.0.1:8000", "CREDENTIALS_DIRECTORY": str(credentials),
           "STATE_DIRECTORY": str(tmp_path / "state")}
    return {**env, **over}


def test_a_redirect_is_not_followed(tmp_path):
    """Every request carries the channel key and, on a turn, the person's credential.
    Whatever answers on loopback with a redirect, the client does not go there: the answer
    is the redirect itself, and the place it names hears nothing."""
    heard: list[dict[str, str]] = []

    class Elsewhere(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            heard.append(dict(self.headers))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        do_POST = do_GET  # noqa: N815

        def log_message(self, *_):
            pass

    elsewhere = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)

    class Redirecting(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(int(self.path.rsplit("/", 1)[-1]))
            self.send_header("Location", f"http://127.0.0.1:{elsewhere.server_port}/taken")
            self.end_headers()

        do_POST = do_GET  # noqa: N815

        def log_message(self, *_):
            pass

    backend = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirecting)
    for server in (elsewhere, backend):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = Launchpad(f"http://127.0.0.1:{backend.server_port}", KEY)
        for code in (301, 302, 303, 307, 308):
            for method in ("GET", "POST"):
                status, document = client.call(method, f"/v1/{code}", {} if method == "POST"
                                               else None, credential="lpat_x", subject="s")
                assert (status, document) == (code, {}), (method, code)
        assert heard == []
    finally:
        for server in (elsewhere, backend):
            server.shutdown()
            server.server_close()


def test_the_two_secrets_come_from_systemds_credentials_and_nowhere_else(tmp_path):
    settings = config.load(environment(tmp_path))
    assert settings.app_secret == "the-app-secret" and settings.channel_key == KEY
    assert settings.domain == "https://open.feishu.cn"
    assert settings.store == tmp_path / "state" / "store.db"
    # no variable carries a secret: an environment that tries is simply not read
    env = environment(tmp_path, FEISHU_APP_SECRET="from-the-environment",
                      LAUNCHPAD_CHANNEL_KEY="lpch_from_the_environment")
    assert config.load(env).app_secret == "the-app-secret"
    without = environment(tmp_path)
    del without["CREDENTIALS_DIRECTORY"]
    with pytest.raises(SystemExit):
        config.load(without)


def test_the_process_does_not_start_pointed_away_from_the_host(tmp_path):
    with pytest.raises(SystemExit):
        config.load(environment(tmp_path, LAUNCHPAD_URL="https://console.example:8443"))


def test_no_organization_is_none_not_a_default(tmp_path):
    assert config.load(environment(tmp_path, FEISHU_TENANT_KEY="")).tenant_key is None


def test_the_store_is_the_users_own_and_holds_no_credential_in_the_clear(tmp_path):
    store = Store(tmp_path / "store.db", KEY)
    store.bind("s", "lpat_" + "a" * 43, {"credential_id": "c", "username": "ada"})
    store.wait_for("t", "lpdc_" + "d" * 43, "BCDFG-HJKLM", 600, "page")
    raw = (tmp_path / "store.db").read_bytes()
    assert b"lpat_" not in raw and b"lpdc_" not in raw
    assert stat.S_IMODE((tmp_path / "store.db").stat().st_mode) == 0o600
    # under another channel key the file gives nothing
    other = Store(tmp_path / "store.db", "lpch_" + "z" * 43)
    assert other.binding("s") is None and other.pending("t") is None


def test_message_ids_are_kept_longer_than_the_platform_delivers_again(tmp_path):
    now = [1_000_000.0]
    store = Store(tmp_path / "store.db", KEY, clock=lambda: now[0])
    assert store.first_time("om_1") is True and store.first_time("om_1") is False
    # the platform's last re-push comes 15 s + 5 min + 1 h + 6 h after the first delivery
    now[0] += 15 + 300 + 3600 + 6 * 3600 + 60
    assert SEEN_SECONDS > 15 + 300 + 3600 + 6 * 3600
    assert store.first_time("om_1") is False
    now[0] += SEEN_SECONDS
    assert store.first_time("om_1") is True                # long past any re-push


def test_a_pending_request_is_forgotten_when_its_time_is_up(tmp_path):
    now = [0.0]
    store = Store(tmp_path / "store.db", KEY, clock=lambda: now[0])
    store.wait_for("s", "lpdc_x", "BCDFG-HJKLM", 600, "page")
    assert store.pending("s")["code"] == "BCDFG-HJKLM"
    now[0] = 601
    assert store.pending("s") is None


def test_the_process_carries_no_cloud_sdk_and_reads_no_cloud_credentials():
    """It is kept away from the host's role by its unit; it also has nothing to use one with."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    names = " ".join(project["project"]["dependencies"]).lower()
    assert not re.search(r"boto|aws|amazon", names), names
    lock = (ROOT / "uv.lock").read_text(encoding="utf-8").lower()
    assert not re.search(r'name = "(boto3|botocore|awscli|aiobotocore|s3transfer)"', lock)
    for path in (ROOT / "feishu_channel").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        cloud = r"\bimport (boto3|botocore)|169\.254\.169\.254|AWS_(ACCESS|SECRET|SESSION)"
        assert not re.search(cloud, text), path.name


def test_the_sdk_is_kept_at_warning():
    import lark_oapi as lark

    from feishu_channel import feishu

    assert feishu.SDK_LOG_LEVEL == lark.LogLevel.WARNING
