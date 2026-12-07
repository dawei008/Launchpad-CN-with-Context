"""真实的传输：对着本机的一个 TLS 服务器。只信任给定的 CA，不跟随重定向，不发明文请求。

证书用 openssl 现做（一个 CA，一张由它签的服务器证书，另一个不相干的 CA）；机器上没有 openssl 就跳过。
"""

from __future__ import annotations

import http.server
import pathlib
import shutil
import ssl
import subprocess
import threading

import acceptance_fakes  # noqa: F401 - 把 integration/acceptance 放进 sys.path
import pytest

from lpcoa_acceptance.http import Agent, HttpError, UrllibTransport

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="要 openssl 来做测试用的证书")


def _openssl(*arguments: str, cwd: pathlib.Path) -> None:
    subprocess.run(["openssl", *arguments], cwd=cwd, check=True, capture_output=True)


@pytest.fixture(scope="module")
def certificates(tmp_path_factory) -> pathlib.Path:
    folder = tmp_path_factory.mktemp("certs")
    for name in ("ca", "other"):
        _openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{name}.key", "-out", f"{name}.pem", "-days", "1",
                 "-subj", f"/CN=test {name}", "-addext", "basicConstraints=critical,CA:TRUE",
                 "-addext", "keyUsage=critical,keyCertSign,cRLSign", cwd=folder)
    # 与入口的证书同样的扩展（coa/idp/scripts/run_local.sh）；Python 3.13 起默认的严格校验要它们
    (folder / "san.cnf").write_text(
        "subjectAltName=IP:127.0.0.1\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n"
        "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n"
    )
    _openssl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "server.key", "-out", "server.csr", "-subj", "/CN=127.0.0.1", cwd=folder)
    _openssl("x509", "-req", "-in", "server.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-out", "server.pem",
             "-days", "1", "-extfile", "san.cnf", cwd=folder)
    return folder


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - http.server 的命名
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/landed")
            self.send_header("Set-Cookie", "seen=1; Path=/")
            self.end_headers()
            return
        status = 401 if self.path == "/refused" else 200
        body = f'{{"path": "{self.path}", "cookie": "{self.headers.get("Cookie", "")}"}}'.encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass


@pytest.fixture(scope="module")
def server(certificates):
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificates / "server.pem", certificates / "server.key")
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"https://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def test_a_server_whose_certificate_the_given_ca_signed_is_reached(server, certificates):
    agent = Agent(UrllibTransport(str(certificates / "ca.pem")))
    answer = agent.get(server + "/hello")
    assert answer.status == 200 and answer.json()["path"] == "/hello"


def test_a_server_under_any_other_ca_is_not_talked_to(server, certificates):
    agent = Agent(UrllibTransport(str(certificates / "other.pem")))
    with pytest.raises(HttpError, match="CERTIFICATE_VERIFY_FAILED"):
        agent.get(server + "/hello")


def test_a_redirect_is_returned_not_followed_and_its_cookie_is_kept(server, certificates):
    agent = Agent(UrllibTransport(str(certificates / "ca.pem")))
    answer = agent.get(server + "/redirect")
    assert answer.status == 302 and answer.location == server + "/landed"
    assert agent.get(answer.location).json() == {"path": "/landed", "cookie": "seen=1"}


def test_an_error_status_is_an_answer_not_an_exception(server, certificates):
    assert Agent(UrllibTransport(str(certificates / "ca.pem"))).get(server + "/refused").status == 401


def test_plain_http_is_never_sent(certificates):
    with pytest.raises(HttpError, match="只发 https"):
        Agent(UrllibTransport(str(certificates / "ca.pem"))).get("http://127.0.0.1:9/hello")


def test_an_unreachable_address_is_an_http_error_without_the_query_string(certificates):
    with pytest.raises(HttpError) as stopped:
        Agent(UrllibTransport(str(certificates / "ca.pem"))).get("https://127.0.0.1:9/callback?code=secret-code")
    assert "secret-code" not in str(stopped.value)
