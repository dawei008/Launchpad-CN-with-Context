"""The host side of the console's data pages (COA's pages inside the console):

* infra/ec2/nginx-site.sh — /runtime-config.json and the fixed list of paths forwarded to
  COA's entry, each only after the console's back end said the session may and named the
  token (docs/cn/interfaces/deploy.md §11.0). The forwarding is exercised with the REAL
  nginx binary against a TLS server that stands where the entry does and a plain one that
  stands where the back end does (skipped where nginx / openssl are not installed);
* infra/ec2/data-pages.sh — the two files the host derives from the stack's
  /launchpad/<EnvName>/data-pages parameter, with a fake `aws`;
* the host template — the two parameters, the SSM parameter and the one permission.

What the pages need is frontend/src/coa-shell/README.md; what the entry accepts is
coa/docs/cn/interfaces/entry.md §2.
"""

import base64
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from test_ec2_template import TEMPLATE_PATH, _load, _script_text, _user_data_text

EC2 = Path(__file__).resolve().parents[1] / "ec2"
SITE_LIB = EC2 / "nginx-site.sh"
PAGES_LIB = EC2 / "data-pages.sh"
ENTRY = "https://203.0.113.10:8443"


def render(*args: str, check: bool = True,
           env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", '. "$1" && shift && render_nginx_site "$@"', "_", str(SITE_LIB), *args],
        check=check, capture_output=True, text=True, env={**os.environ, **(env or {})},
    )


def site_with_pages(tls: str = "true", origin: str = ENTRY) -> str:
    return render(tls, "8443", "/srv/dist", "8000", "", origin).stdout


def location(site: str, opener: str) -> str:
    start = site.index(opener)
    depth = 0
    for end in range(site.index("{", start), len(site)):
        depth += {"{": 1, "}": -1}.get(site[end], 0)
        if depth == 0:
            return site[start: end + 1]
    raise AssertionError(f"unbalanced braces after {opener!r}")


# ─── the rendering ─────────────────────────────────────────────────────────────


def test_scripts_parse_and_are_shellcheck_clean():
    for script in (SITE_LIB, PAGES_LIB):
        subprocess.run(["bash", "-n", str(script)], check=True)
        if shutil.which("shellcheck"):
            subprocess.run(["shellcheck", "-S", "warning", str(script)], check=True)


def test_a_host_without_a_coa_entry_renders_exactly_the_site_it_always_had():
    plain = render("true", "8443", "/srv/dist").stdout
    assert render("true", "8443", "/srv/dist", "8000", "", "").stdout == plain
    for marker in ("coa_", "runtime-config", "/questions/", "/downloads/", "upstream", "map ",
                   "auth_request", "limit_"):
        assert marker not in plain, marker
    assert plain.startswith("server {")


SESSION = ["location ^~ /api/coa/data/ {", "location ^~ /api/coa/agentcore/serve/ {",
           "location ^~ /api/coa/files/ {"]
# … and where each of them sends a request once the back end has answered: internal
# locations, the only ones that forward with a credential
FORWARDS = ["location @coa_forward_data {", "location @coa_forward_serve {",
            "location @coa_forward_files {"]
PUBLIC_FILES = ["location ^~ /questions/ {", "location ^~ /downloads/ {"]
FORWARDED = FORWARDS + PUBLIC_FILES


def test_the_forwarded_paths_are_a_fixed_list_to_one_address():
    site = site_with_pages()
    # one address, written into the file: nothing in a request can choose another
    assert re.findall(r"^upstream (\S+) \{", site, re.M) == ["coa_entry", "coa_entry_static"]
    assert re.findall(r"^  server (\S+) ", site, re.M) == ["203.0.113.10:8443"] * 2
    targets = sorted(set(re.findall(r"proxy_pass (\S+);", site)))
    assert targets == [
        "http://127.0.0.1:8000", "http://127.0.0.1:8000/api/coa/authorize",
        "https://coa_entry$coa_entry_uri", "https://coa_entry_static$coa_static_uri",
    ]
    named = [m for m in re.findall(r"location (\S+ ?\S*) \{", site) if "coa" in m
             or "questions" in m or "downloads" in m or "files" in m]
    assert named == [
        "= /_launchpad_coa_authorize", "= /api/coa/authorize", "^~ /api/coa/data/",
        "^~ /api/coa/agentcore/serve/", "^~ /api/coa/files/", "@coa_forward_data",
        "@coa_forward_serve", "@coa_forward_files", "^~ /api/coa/", "^~ /coa/",
        "^~ /files/", "^~ /questions/", "^~ /downloads/", "@coa_refused_401",
        "@coa_refused_403", "@coa_authorize_failed", "@coa_too_many",
        "@coa_entry_unavailable", "@coa_entry_timeout",
    ]
    # exactly the five forward to the entry; the other named ones only answer, and the
    # three a browser can address forward nothing themselves
    assert site.count("proxy_pass https://coa_entry") == 5
    for opener in FORWARDED:
        assert "proxy_pass https://coa_entry" in location(site, opener)
    for opener, forward in zip(SESSION, FORWARDS, strict=True):
        block = location(site, opener)
        assert "proxy_pass" not in block
        assert f"try_files /- {forward.split()[1]};" in block and "root /dev/null;" in block
    # the rest of /api/coa/, and the paths a browser holding a token of its own would use: refused
    for dead in ("= /api/coa/authorize", "^~ /api/coa/", "^~ /coa/", "^~ /files/"):
        assert location(site, f"location {dead} {{").split() == [
            "location", *dead.split(), "{", "return", "404;", "}"]
    # the raw URI, for the three prefixes that need a session and no other
    for line in (
        '"~^/api/coa/data(?<coa_data_path>/.*)$" /api$coa_data_path;',
        '"~^/api/coa(?<coa_serve_path>/agentcore/serve/.*)$" $coa_serve_path;',
        '"~^/api/coa(?<coa_file_path>/files/.*)$" $coa_file_path;',
        '"~^/(?:questions|downloads)/" $request_uri;',
    ):
        assert line in site, line
    assert site.count('default "";') == 2
    assert "agentcore/mcp" not in site   # MCP clients do not come through the console
    for opener in SESSION:
        assert 'if ($coa_entry_uri = "") { return 400; }' in location(site, opener)
    for opener in PUBLIC_FILES:
        assert 'if ($coa_static_uri = "") { return 400; }' in location(site, opener)


@pytest.mark.parametrize("opener", FORWARDED)
def test_every_forwarded_location_verifies_the_entry_and_keeps_the_origins_apart(opener):
    block = location(site_with_pages(), opener)
    for line in (
        "proxy_ssl_verify on;",
        "proxy_ssl_trusted_certificate /etc/ssl/launchpad-entry-ca.pem;",
        "proxy_ssl_name 203.0.113.10;",
        "proxy_ssl_protocols TLSv1.2 TLSv1.3;",
        "proxy_set_header Host 203.0.113.10:8443;",
        'proxy_set_header Cookie "";',       # the console's cookies are the console's
        "proxy_hide_header Set-Cookie;",     # and COA sets none on the console's origin
        "proxy_hide_header Content-Security-Policy;",
        "proxy_hide_header Strict-Transport-Security;",
        "proxy_redirect off;",
        # an entry that cannot be reached is a readable 503 / 504, not nginx's bare page
        "error_page 502 = @coa_entry_unavailable;",
        "error_page 504 = @coa_entry_timeout;",
        "proxy_connect_timeout 10s;",
    ):
        assert line in block, line
    assert "proxy_intercept_errors" not in block   # the entry's own answers pass unchanged
    assert "proxy_ssl_verify off" not in block
    # the console's own headers, once (an add_header in a location replaces the server set)
    assert block.count("add_header Content-Security-Policy ") == 1
    assert block.count("add_header Strict-Transport-Security ") == 1
    assert block.count("add_header X-Content-Type-Options nosniff always;") == 1


CLEARED = [
    "Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Port",
    "X-Forwarded-Proto", "X-Real-IP", "X-Coa-Authorizer-Context", "X-Coa-User-Authorization",
    "X-Coa-Authorization", "X-Coa-User", "X-Apigw-Api-Id", "X-Amz-Security-Token",
    "X-Amz-Date", "X-Amz-Content-Sha256", "X-Launchpad-Subrequest", "X-Launchpad-Data",
    "X-Original-Method",
]


@pytest.mark.parametrize("opener", FORWARDED)
def test_headers_that_pose_as_something_upstream_of_the_entry_are_cleared(opener):
    block = location(site_with_pages(), opener)
    for name in CLEARED:
        assert f'proxy_set_header {name} "";' in block, name


@pytest.mark.parametrize(("opener", "forward"), list(zip(SESSION, FORWARDS, strict=True)))
def test_a_session_decides_before_anything_is_forwarded(opener, forward):
    site = site_with_pages()
    block = location(site, opener)
    order = [
        'if ($cookie_launchpad_session !~ "^[A-Za-z0-9_-]+\\.[0-9a-f]{64}$") { return 401; }',
        'if ($http_cookie ~* "(?:^|;)\\s*launchpad_session=.*;\\s*launchpad_session=") '
        '{ return 400; }',
        'if ($coa_entry_uri = "") { return 400; }',
        "auth_request /_launchpad_coa_authorize;",
        "auth_request_set $coa_authorization $upstream_http_x_coa_authorization;",
        "auth_request_set $coa_user $upstream_http_x_coa_user;",
        f"try_files /- {forward.split()[1]};",
    ]
    positions = [block.index(line) for line in order]
    assert positions == sorted(positions)
    for line in ("error_page 401 = @coa_refused_401;", "error_page 403 = @coa_refused_403;",
                 "error_page 429 = @coa_too_many;", "error_page 500 = @coa_authorize_failed;",
                 "limit_req_status 429;"):
        assert line in block, line
    # nginx applies a connection limit once per request, in the first location that names
    # one: named here — before the back end's answer — it would replace the per-account one
    assert "limit_conn" not in block
    # where the request goes on 204: nothing a browser can address, nobody asked again,
    # nothing forwarded for an account the back end did not name
    onward = location(site, forward)
    order = [
        'if ($coa_user = "") { return 500; }',
        "limit_conn coa_user_conns ",
        "proxy_set_header Authorization $coa_authorization;",
        "proxy_pass https://coa_entry$coa_entry_uri;",
    ]
    positions = [onward.index(line) for line in order]
    assert positions == sorted(positions)
    assert forward.split()[1].startswith("@") and "auth_request" not in onward
    # the one Authorization the entry sees is the back end's
    assert onward.count("proxy_set_header Authorization ") == 1
    for line in ("error_page 429 = @coa_too_many;", "error_page 500 = @coa_authorize_failed;",
                 "limit_conn_status 429;"):
        assert line in onward, line
    assert "limit_req" not in onward


def test_the_authorize_question_is_internal_and_marked():
    site = site_with_pages()
    ask = location(site, "location = /_launchpad_coa_authorize {")
    for line in (
        "internal;", "proxy_pass http://127.0.0.1:8000/api/coa/authorize;",
        "proxy_pass_request_body off;", 'proxy_set_header Content-Length "";',
        "proxy_set_header X-Launchpad-Subrequest data-pages;",
        "proxy_set_header X-Original-Method $request_method;",
        "proxy_set_header X-Forwarded-Proto https;",
    ):
        assert line in ask, line


@pytest.mark.parametrize("args", [("true", "8443", "/srv/dist"),
                                  ("true", "8443", "/srv/dist", "8000", "", ENTRY)])
def test_the_public_api_location_never_carries_the_marker_in_or_the_token_out(args):
    """Also on a host without data pages: the back end's route exists either way."""
    block = location(render(*args).stdout, "location ~ ^/(api|v1)/ {")
    for line in ('proxy_set_header X-Launchpad-Subrequest "";',
                 'proxy_set_header X-Original-Method "";',
                 "proxy_hide_header X-Coa-Authorization;", "proxy_hide_header X-Coa-User;"):
        assert line in block, line


def test_the_limits_stay_below_what_the_entry_and_nginx_can_hold():
    site = site_with_pages()
    shared = r"upstream %s \{\n  zone %s 64k;\n  server \S+ max_conns=(\d+);"
    (total,) = re.findall(shared % ("coa_entry", "coa_entry"), site)
    (static,) = re.findall(shared % ("coa_entry_static", "coa_entry_static"), site)
    # the entry gives this host 1000 connections; a default nginx worker holds 768, two per
    # forwarded request
    assert 0 < int(total) + int(static) < 384
    assert 0 < int(static) < int(total)
    # what is in flight is counted per ACCOUNT — the back end's answer, nothing a client
    # sends — and one account's share is a small part of everybody's
    assert re.findall(r"^limit_conn_zone (\S+) zone=(\w+):10m;$", site, re.M) == [
        ("$coa_user", "coa_user_conns"), ("$coa_user", "coa_user_serve_conns")]
    for forward in FORWARDS:
        (conns,) = re.findall(r"limit_conn coa_user_conns (\d+);", location(site, forward))
        assert 0 < int(conns) * 10 <= int(total)
        serving = re.findall(r"limit_conn coa_user_serve_conns (\d+);", location(site, forward))
        assert len(serving) == ("serve" in forward)
        for answers in serving:   # an answer may take 15 minutes: a handful per account
            assert 0 < int(answers) < 10 and int(answers) < int(conns)
    # before the back end's answer the only limit is per cookie value: no counter that
    # everybody shares, which somebody who is not signed in could use up
    assert re.findall(r"^limit_req_zone (\S+) zone=(\w+):\d+m rate=\d+r/s;$", site, re.M) == [
        ("$cookie_launchpad_session", "coa_session_rate")]
    assert site.count("limit_req_zone") == 1 and site.count("limit_conn_zone") == 2
    for opener in SESSION:
        assert re.findall(r"limit_req zone=(\w+) burst=\d+ nodelay;", location(site, opener)) == [
            "coa_session_rate"]
    for opener in PUBLIC_FILES:   # no session there to key a limit on: their own small pool
        assert "limit_" not in location(site, opener).replace("limit_except", "")


def test_files_can_never_run_as_a_page_of_the_console_and_are_read_only():
    site = site_with_pages()
    for opener in (*PUBLIC_FILES, "location ^~ /api/coa/files/ {",
                   "location @coa_forward_files {"):
        block = location(site, opener)
        assert ("add_header Content-Security-Policy \"default-src 'none'; sandbox; "
                "frame-ancestors 'none'\" always;") in block
        assert "script-src" not in block
        assert "client_max_body_size 1k;" in block   # 0 would mean "no limit" to nginx
    for opener in PUBLIC_FILES:
        block = location(site, opener)
        assert "limit_except GET { deny all; }" in block
        assert 'proxy_set_header Authorization "";' in block   # nobody's token goes there
        assert "auth_request" not in block
    assert "if ($request_method !~ ^(GET|HEAD)$) { return 405; }" in location(
        site, "location ^~ /api/coa/files/ {")
    # the API answers keep the console's policy (they are data, fetched by the pages)
    assert "script-src 'self'" in location(site, "location ^~ /api/coa/data/ {")


@pytest.mark.parametrize("args", [("true", "8443", "/srv/dist"),
                                  ("false", "8080", "/srv/dist", "8000", "", ENTRY)])
def test_a_page_script_cannot_send_what_it_reads_to_an_arbitrary_host(args):
    """`connect-src` names no whole scheme."""
    site = render(*args).stdout
    policies = set(re.findall(r'add_header Content-Security-Policy "([^"]*)" always;', site))
    console = [policy for policy in policies if "script-src" in policy]
    assert len(console) == 1
    (connect,) = re.findall(r"connect-src ([^;]*);", console[0])
    assert connect.split() == [
        "'self'", "data:", "https://*.amazonaws.com.cn", "wss://*.amazonaws.com.cn"]


def test_long_answers_are_not_buffered_and_outlive_the_entrys_own_bound():
    block = location(site_with_pages(), "location @coa_forward_serve {")
    assert "proxy_buffering off;" in block
    (timeout,) = (int(value) for value in re.findall(r"proxy_read_timeout (\d+)s;", block))
    assert timeout > 780  # the entry ends a silent answer after 780 s (entry.md §2)
    for opener in ("location ^~ /api/coa/data/ {", "location @coa_forward_data {"):
        # the entry's own limit on /api/
        assert "client_max_body_size 10m;" in location(site_with_pages(), opener)


@pytest.mark.parametrize("tls", ["true", "false"])
def test_client_connections_are_probed_long_before_the_load_balancer_gives_up(tls):
    """The console's load balancer drops a TCP flow that is silent for 350 s; question
    answering may say nothing for up to 780 s. The kernel's probes keep the flow alive."""
    for site in (render(tls, "8443", "/srv/dist").stdout, site_with_pages(tls)):
        (listen,) = [line.strip() for line in site.splitlines()
                     if line.strip().startswith("listen ")]
        idle, interval, count = re.fullmatch(
            r"listen 8443 (?:ssl )?default_server so_keepalive=(\d+)s:(\d+)s:(\d+);", listen
        ).groups()
        assert int(idle) <= 120 and int(idle) + int(interval) * int(count) < 350
        assert int(count) >= 2   # one lost probe does not close a live connection


@pytest.mark.parametrize("name", ["coa_entry", "coa_entry_static"])
def test_idle_connections_to_the_entry_are_closed_before_the_entry_closes_them(name):
    upstream = location(site_with_pages(), f"upstream {name} {{")
    (seconds,) = re.findall(r"keepalive_timeout (\d+)s;", upstream)
    assert int(seconds) < 60   # the entry parks an idle connection for 60 s (entry.md §2)


ANSWERS = {
    "@coa_refused_401": 401, "@coa_refused_403": 403, "@coa_authorize_failed": 503,
    "@coa_too_many": 429, "@coa_entry_unavailable": 503, "@coa_entry_timeout": 504,
}


@pytest.mark.parametrize(("name", "status"), sorted(ANSWERS.items()))
def test_what_nginx_answers_itself_is_json_a_person_can_read(name, status):
    site = site_with_pages()
    block = location(site, f"location {name} {{")
    assert "default_type application/json;" in block
    assert 'add_header Cache-Control "no-store" always;' in block
    assert block.count("add_header Content-Security-Policy ") == 1
    assert "proxy_pass" not in block
    assert ("add_header Retry-After " in block) == (status in (429, 503))
    (body,) = re.findall(rf"return {status} '(.*)';", block)
    assert set(json.loads(body)) == {"code", "message"}
    # every sentence, fixed or chosen by a map: both languages of the console, and nothing
    # about addresses, certificates or the machinery
    sentences = [json.loads(body)["message"]]
    if sentences[0].startswith("$"):
        chosen = location(site, f"map $coa_{status}_code {sentences[0]} {{")
        sentences = re.findall(r'^  \S+ "(.*)";$', chosen, re.M)
        assert len(sentences) >= 2
    for sentence in sentences:
        assert re.search(r"[一-鿿]", sentence), sentence
        assert re.search(r"[A-Za-z]{4}", sentence), sentence
        assert not re.search(r"\d+\.\d+|nginx|upstream|certificate|token", sentence), sentence


def test_only_codes_this_file_lists_are_ever_written_into_an_answer():
    """The code comes from a header of the back end's answer: it is looked up, never copied."""
    site = site_with_pages()
    for status, codes in ((401, {"auth.required", "auth.sign_in_again"}),
                          (403, {"data_pages.forbidden", "data_pages.no_identity",
                                 "data_pages.cross_site"}),
                          (503, {"data_pages.unavailable", "coa.delegation_misconfigured",
                                 "data_pages.not_supported"})):
        chosen = location(site, f"map $coa_refusal $coa_{status}_code {{")
        assert set(re.findall(r'^  \S+ "(.*)";$', chosen, re.M)) == codes
    assert "$coa_refusal" not in "".join(re.findall(r"return \d+ '.*';", site))
    assert "$upstream_http" not in "".join(re.findall(r"return \d+ '.*';", site))


def test_runtime_config_is_the_generated_file_never_cached():
    block = location(site_with_pages(), "location = /runtime-config.json {")
    assert "alias /etc/nginx/launchpad-data-pages/runtime-config.json;" in block
    assert "default_type application/json;" in block
    assert 'add_header Cache-Control "no-store";' in block
    custom = render("true", "8443", "/d", "8000", "", ENTRY, "/ca.pem", "/x/rc.json").stdout
    assert "alias /x/rc.json;" in custom
    assert "proxy_ssl_trusted_certificate /ca.pem;" in custom


def test_an_origin_without_a_port_is_https_443():
    site = site_with_pages(origin="https://coa.example.internal")
    assert "  server coa.example.internal:443 max_conns=" in site
    assert "proxy_ssl_name coa.example.internal;" in site
    assert "proxy_set_header Host coa.example.internal:443;" in site


@pytest.mark.parametrize("origin", [
    "http://203.0.113.10:8443",                  # not TLS
    "https://203.0.113.10:8443/",                # a path
    "https://203.0.113.10:8443/api",
    "https://user@203.0.113.10:8443",            # user info
    "https://203.0.113.10:8443;proxy_pass http://evil.example",   # ends the directive
    "https://203.0.113.10:8443 evil.example",
    "https://a b",
    "https://",
    "203.0.113.10:8443",
    "https://[2001:db8::1]:8443",                # not supported: say so rather than mis-render
    "https://203.0.113.10:8443\n}",
])
def test_an_origin_that_is_not_one_is_refused_and_nothing_is_rendered(origin):
    out = render("true", "8443", "/d", "8000", "", origin, check=False)
    assert out.returncode == 2
    assert out.stdout == ""
    assert "is not an https origin" in out.stderr


# ─── the forwarding, with the real nginx ───────────────────────────────────────

UPSTREAM = textwrap.dedent('''
    import http.server, json, ssl, sys, time
    port, cert, key, log = int(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *args): pass
        def _answer(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode() if length else ""
            with open(log, "a") as out:
                headers = {k.lower(): v for k, v in self.headers.items()}
                out.write(json.dumps({"method": self.command, "target": self.path,
                                      "body": body, "headers": headers}) + "\\n")
            if self.path.startswith("/api/entry-says-"):
                status = int(self.path.rsplit("-", 1)[1])
                data = json.dumps({"message": "the entry's own words"}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if self.path.startswith("/agentcore/serve/slow"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for part in (b"data: first\\n\\n", b"data: second\\n\\n"):
                    self.wfile.write(b"%x\\r\\n%s\\r\\n" % (len(part), part))
                    self.wfile.flush()
                    time.sleep(1.5)
                self.wfile.write(b"0\\r\\n\\r\\n")
                return
            if self.path.startswith("/files/"):
                data = b"@prefix ex: <http://example.org/> .\\n"
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", "attachment")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            data = json.dumps({"seen": self.path}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Set-Cookie", "launchpad_session=planted; Path=/")
            self.send_header("Content-Security-Policy", "default-src *")
            self.send_header("Strict-Transport-Security", "max-age=1")
            self.send_header("X-Coa-Entry-Request-Id", "req-1")
            self.end_headers()
            self.wfile.write(data)
        do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _answer
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()
''')


# What the entry does at a connection limit: accept, close, say nothing.
CLOSES_AT_ONCE = textwrap.dedent('''
    import socket, sys
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", int(sys.argv[1])))
    server.listen(16)
    while True:
        connection, _ = server.accept()
        connection.close()
''')


# Where the console's back end is: GET /api/coa/authorize as services/data_pages.py answers
# it, decided here by WHO the session cookie's payload names (the real decisions are the
# back end's own tests; `cookie_of` writes the cookie), and an echo for everything else
# under /api/. One person may hold several cookies, as after several sign-ins.
TOKEN = "eyJ.token-of-{}.sig"
ACCOUNT = "account-of-{}"
BACKEND = textwrap.dedent('''
    import base64, http.server, json, sys
    port, log = int(sys.argv[1]), sys.argv[2]
    REFUSALS = {
        "signed-out": (401, None), "stale": (401, "auth.sign_in_again"),
        "builtin-admin": (403, "data_pages.no_identity"),
        "idp-down": (503, "data_pages.unavailable"),
        "misconfigured": (503, "coa.delegation_misconfigured"),
        "other-provider": (503, "data_pages.not_supported"),
        "odd": (403, 'x", "injected": "1'), "broken": (500, None),
    }
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *args): pass
        def _send(self, status, headers=(), body=b""):
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def _answer(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode() if length else ""
            headers = {k.lower(): v for k, v in self.headers.items()}
            with open(log, "a") as out:
                out.write(json.dumps({"method": self.command, "target": self.path,
                                      "body": body, "headers": headers}) + "\\n")
            if self.path != "/api/coa/authorize":
                data = json.dumps({"backend": self.path, "headers": headers}).encode()
                return self._send(200, [("Content-Type", "application/json"),
                                        ("X-Coa-Authorization", "Bearer leaked"),
                                        ("X-Coa-User", "leaked"),
                                        ("X-Coa-Refusal", "leaked")], data)
            if headers.get("x-launchpad-subrequest") != "data-pages":
                return self._send(404)
            cookies = dict(part.strip().split("=", 1) for part in
                           headers.get("cookie", "").split(";") if "=" in part)
            payload = cookies.get("launchpad_session", "").split(".")[0]
            try:
                who = base64.urlsafe_b64decode(
                    payload + "=" * (-len(payload) % 4)).decode().split(":")[0]
            except ValueError:
                who = ""
            if not who:
                return self._send(401)
            if who in REFUSALS:
                status, code = REFUSALS[who]
                return self._send(status, [("X-Coa-Refusal", code)] if code else [],
                                  b'{"code": "from the back end"}')
            if (headers.get("x-original-method") not in ("GET", "HEAD")
                    and headers.get("x-launchpad-data") not in ("1", "retry")):
                return self._send(403, [("X-Coa-Refusal", "data_pages.cross_site")])
            named = [] if who == "nameless" else [("X-Coa-User", "account-of-" + who)]
            # the page's second send of a request the entry answered 401: a new token
            if headers.get("x-launchpad-data") == "retry":
                who += "-traded-again"
            self._send(204, [("X-Coa-Authorization", "Bearer eyJ.token-of-%s.sig" % who),
                             *named, ("Cache-Control", "no-store")])
        do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _answer
    http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
''')


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _openssl(*args: str, cwd: Path) -> None:
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)


def _ca(directory: Path, name: str) -> None:
    _openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
             "-keyout", f"{name}.key", "-out", f"{name}.pem", "-subj", f"/CN={name}",
             "-addext", "basicConstraints=critical,CA:TRUE",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign", cwd=directory)


def _leaf(directory: Path, name: str, ca: str, address: str) -> None:
    """A certificate as the entry CA issues them: the subject is the address, and so is the
    one subject alternative name (an IP entry)."""
    _openssl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{name}.key",
             "-out", f"{name}.csr", "-subj", f"/CN={address}", cwd=directory)
    (directory / f"{name}.ext").write_text(
        f"subjectAltName=IP:{address}\nbasicConstraints=CA:FALSE\n"
        "extendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n")
    _openssl("x509", "-req", "-in", f"{name}.csr", "-CA", f"{ca}.pem", "-CAkey", f"{ca}.key",
             "-CAcreateserial", "-out", f"{name}.pem", "-days", "2",
             "-extfile", f"{name}.ext", cwd=directory)


def cookie_of(who: str = "alice", sitting: int = 1) -> str:
    """A session cookie shaped like the console's (`routers/auth._sign`): the payload names
    `who` and which of their sign-ins this is; 64 hex digits stand where the HMAC does."""
    payload = base64.urlsafe_b64encode(f"{who}:{sitting}".encode()).decode().rstrip("=")
    return f"{payload}.{hashlib.sha256(payload.encode()).hexdigest()}"


def session(who: str = "alice", sitting: int = 1, **headers: str) -> dict:
    """The headers of a request the console's own page makes for `who`."""
    return {"Cookie": f"launchpad_session={cookie_of(who, sitting)}", "X-Launchpad-Data": "1",
            **headers}


class Console:
    """nginx with the rendered site in front of a TLS server standing where the entry does
    and a plain one standing where the console's back end does."""

    def __init__(self, root: Path, upstream_cert: str = "entry", trusted_ca: str = "ca",
                 upstream: str = "answers", backend: bool = True, limits: dict | None = None):
        """`upstream`: `answers` (the TLS stand-in), `closes` (accepts, then closes at once)
        or `absent` (nothing listens: the connection is refused). `limits`: the
        LAUNCHPAD_COA_* overrides of nginx-site.sh's limits."""
        self.root = root
        self.port, self.upstream_port, self.backend_port = (
            _free_port(), _free_port(), _free_port())
        self.log = root / f"upstream-{self.upstream_port}.jsonl"
        self.backend_log = root / f"backend-{self.backend_port}.jsonl"
        self.log.write_text("")
        self.backend_log.write_text("")
        command = {
            "answers": [sys.executable, "-c", UPSTREAM, str(self.upstream_port),
                        str(root / f"{upstream_cert}.pem"), str(root / f"{upstream_cert}.key"),
                        str(self.log)],
            "closes": [sys.executable, "-c", CLOSES_AT_ONCE, str(self.upstream_port)],
            "absent": None,
        }[upstream]
        self.upstream = subprocess.Popen(command) if command else None
        self.backend = subprocess.Popen(
            [sys.executable, "-c", BACKEND, str(self.backend_port), str(self.backend_log)]
        ) if backend else None
        (root / "dist").mkdir(exist_ok=True)
        (root / "dist" / "index.html").write_text("<!doctype html><title>console</title>")
        (root / "runtime-config.json").write_text('{"region": "cn-northwest-1"}\n')
        site = render(
            "false", str(self.port), str(root / "dist"), str(self.backend_port),
            str(root / "media"), f"https://127.0.0.1:{self.upstream_port}",
            str(root / f"{trusted_ca}.pem"), str(root / "runtime-config.json"),
            env=limits,
        ).stdout.replace(f"listen {self.port} default_server ", f"listen 127.0.0.1:{self.port} ")
        assert f"listen 127.0.0.1:{self.port} so_keepalive=" in site
        prefix = root / f"nginx-{self.port}"
        (prefix / "tmp").mkdir(parents=True)
        (prefix / "site.conf").write_text(site)
        temp = "".join(f"  {kind}_temp_path {prefix}/tmp/{kind};\n" for kind in
                       ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"))
        (prefix / "nginx.conf").write_text(
            f"daemon off;\npid {prefix}/nginx.pid;\nerror_log {prefix}/error.log info;\n"
            f"events {{}}\nhttp {{\n  access_log off;\n{temp}  include {prefix}/site.conf;\n}}\n")
        self.error_log = prefix / "error.log"
        self.nginx = subprocess.Popen(
            ["nginx", "-p", str(prefix), "-c", str(prefix / "nginx.conf")],
            stderr=subprocess.DEVNULL)
        listening = [self.port]
        listening += [self.upstream_port] if self.upstream else []
        listening += [self.backend_port] if self.backend else []
        for port in listening:
            for _ in range(100):
                with socket.socket() as probe:
                    if probe.connect_ex(("127.0.0.1", port)) == 0:
                        break
                time.sleep(0.05)
            else:
                raise AssertionError(f"nothing listens on {port}")

    def close(self) -> None:
        for process in (self.nginx, self.upstream, self.backend):
            if process is not None:
                process.send_signal(signal.SIGTERM)
                process.wait(10)

    def request(self, target: str, method: str = "GET", headers: dict | None = None,
                body: bytes | None = None):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{target}", method=method, headers=headers or {},
            data=body)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=20) as response:
                return response.status, response.headers, response.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read().decode()

    def seen(self) -> list[dict]:
        """What reached the entry."""
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def asked(self) -> list[dict]:
        """What reached the back end."""
        return [json.loads(line) for line in self.backend_log.read_text().splitlines()]


@pytest.fixture(scope="module")
def pki(tmp_path_factory) -> Path:
    if shutil.which("nginx") is None or shutil.which("openssl") is None:
        pytest.skip("nginx or openssl not installed")
    root = tmp_path_factory.mktemp("data-pages")
    _ca(root, "ca")
    _ca(root, "other-ca")
    _leaf(root, "entry", "ca", "127.0.0.1")
    _leaf(root, "stranger", "other-ca", "127.0.0.1")     # right name, a CA nobody trusts here
    _leaf(root, "elsewhere", "ca", "127.0.0.2")          # the entry CA, another address
    return root


@pytest.fixture(scope="module")
def console(pki):
    running = Console(pki)
    yield running
    running.close()


@pytest.fixture
def fresh(console):
    console.log.write_text("")
    console.backend_log.write_text("")
    return console


def no_token_in(headers, body: str) -> None:
    """Nothing of an answer to the browser carries a token."""
    dumped = json.dumps(dict(headers.items())) + body
    assert "eyJ" not in dumped and "Bearer" not in dumped
    assert headers.get("X-Coa-Authorization") is None


def test_api_calls_reach_the_entry_with_the_raw_path_the_sessions_token_and_no_cookie(fresh):
    """The pages send an identifier as ONE percent-encoded segment and the entry forwards
    /api/ byte for byte: nginx must neither decode nor re-encode on the way. The token is
    the one the back end named for this session — not the one a client put there."""
    rest = ("/namespaces/ns-1/ontologies/http%3A%2F%2Fexample.org%2Fonto%23Order"
            "/download?filter=a%2Fb&x=%25")
    status, headers, body = fresh.request(f"/api/coa/data{rest}", headers=session(
        Authorization="Bearer chosen-by-the-client", Host="evil.example"))
    assert status == 200 and json.loads(body) == {"seen": f"/api{rest}"}
    (seen,) = fresh.seen()
    assert seen["target"] == f"/api{rest}"
    assert seen["headers"]["authorization"] == "Bearer " + TOKEN.format("alice")
    assert "cookie" not in seen["headers"]
    assert seen["headers"]["host"] == f"127.0.0.1:{fresh.upstream_port}"   # not the client's
    # the back end was asked once, by nginx, about a GET, with the session and no body
    (asked,) = fresh.asked()
    assert (asked["method"], asked["target"], asked["body"]) == ("GET", "/api/coa/authorize", "")
    assert asked["headers"]["x-launchpad-subrequest"] == "data-pages"
    assert asked["headers"]["x-original-method"] == "GET"
    assert asked["headers"]["cookie"] == session()["Cookie"]
    # nothing of the entry's lands on the console's origin except its answer, and no token
    no_token_in(headers, body)
    assert headers.get("Set-Cookie") is None
    assert headers.get_all("Strict-Transport-Security") is None   # plain-http test site
    assert "default-src 'self'" in headers["Content-Security-Policy"]
    assert len(headers.get_all("Content-Security-Policy")) == 1
    assert headers["X-Coa-Entry-Request-Id"] == "req-1"           # useful to an operator


def test_each_session_is_forwarded_with_its_own_token(fresh):
    for who in ("alice", "bob", "alice"):
        assert fresh.request("/api/coa/data/namespaces", headers=session(who))[0] == 200
    assert [seen["headers"]["authorization"] for seen in fresh.seen()] == [
        "Bearer " + TOKEN.format(who) for who in ("alice", "bob", "alice")]


def test_writes_and_question_answering_pass_through_and_the_back_end_sees_no_body(fresh):
    status, _h, _b = fresh.request("/api/coa/data/namespaces", "POST", body=b'{"name": "x"}',
                                   headers=session(**{"Content-Type": "application/json"}))
    assert status == 200
    status, _h, _b = fresh.request("/api/coa/agentcore/serve/invocations", "POST", body=b"{}",
                                   headers=session())
    assert status == 200
    assert [(s["method"], s["target"], s["body"]) for s in fresh.seen()] == [
        ("POST", "/api/namespaces", '{"name": "x"}'),
        ("POST", "/agentcore/serve/invocations", "{}"),
    ]
    assert [(a["method"], a["headers"]["x-original-method"], a["body"],
             a["headers"].get("content-length")) for a in fresh.asked()] == [
        ("GET", "POST", "", None)] * 2
    # what the back end needs to tell the console's own request from another site's
    status, _h, _b = fresh.request(
        "/api/coa/data/namespaces", "POST", body=b"{}",
        headers=session(Origin="https://console.example", **{"Sec-Fetch-Site": "same-origin"}))
    assert status == 200
    asked = fresh.asked()[-1]["headers"]
    assert (asked["origin"], asked["sec-fetch-site"], asked["x-launchpad-data"]) == (
        "https://console.example", "same-origin", "1")


SESSION_PATHS = ["/api/coa/data/namespaces", "/api/coa/agentcore/serve/invocations",
                 "/api/coa/files/ontology.4f3a9c"]


@pytest.mark.parametrize("target", SESSION_PATHS)
@pytest.mark.parametrize("headers", [
    {}, {"Authorization": "Bearer a-token-from-somewhere"}, {"Cookie": "other=1"},
    {"Cookie": "launchpad_session="},
    # not what the console issues
    {"Cookie": "launchpad_session=alice"},
    {"Cookie": f"launchpad_session={cookie_of()}0"},
    {"Cookie": f"launchpad_session={cookie_of().upper()}"},
    # the SAME session in another spelling — the back end would read each of these as
    # alice's cookie; to nginx it would be one more session to count by
    {"Cookie": f'launchpad_session="{cookie_of()}"'},
    {"Cookie": "launchpad_session=" + cookie_of().replace(".", "\\.")},
    {"Cookie": f"launchpad_session={cookie_of()[:3]}\\{cookie_of()[3:]}"},
    {"Cookie": f"launchpad_session={cookie_of()} ; x=1"},
])
def test_without_a_session_cookie_nobody_is_asked_and_nothing_is_forwarded(
        fresh, target, headers):
    status, answered, body = fresh.request(target, headers=headers)
    assert status == 401
    assert json.loads(body)["code"] == "auth.required"
    assert answered["Content-Type"] == "application/json"
    assert answered["Cache-Control"] == "no-store"
    assert answered["X-Content-Type-Options"] == "nosniff"
    assert fresh.asked() == [] and fresh.seen() == []


@pytest.mark.parametrize("target", SESSION_PATHS)
@pytest.mark.parametrize(("who", "status", "code", "said"), [
    ("signed-out", 401, "auth.required", "请先登录"),
    ("stale", 401, "auth.sign_in_again", "Sign in again"),
    ("builtin-admin", 403, "data_pages.no_identity", "内置管理员"),
    ("idp-down", 503, "data_pages.unavailable", "try again"),
    ("misconfigured", 503, "coa.delegation_misconfigured", "administrator"),
    ("other-provider", 503, "data_pages.not_supported",
     "not available with this identity provider"),
    ("broken", 503, "data_pages.unavailable", "try again"),
    ("odd", 403, "data_pages.forbidden", "refused"),   # a code nginx does not know
])
def test_what_the_back_end_refuses_never_reaches_the_entry(fresh, target, who, status, code,
                                                           said):
    answered, headers, body = fresh.request(target, headers=session(who))
    assert answered == status
    message = json.loads(body)
    assert message["code"] == code and said in message["message"]
    assert set(message) == {"code", "message"}     # the back end's body is not passed on
    assert "injected" not in body
    assert headers["Content-Type"] == "application/json"
    assert (headers.get("Retry-After") == "5") == (status == 503)
    no_token_in(headers, body)
    assert len(fresh.asked()) == 1 and fresh.seen() == []


def test_a_request_another_site_makes_is_refused_by_the_back_end_and_not_forwarded(fresh):
    answered, _headers, body = fresh.request(
        "/api/coa/data/namespaces", "POST", body=b"{}",
        headers={"Cookie": session()["Cookie"]})   # a form cannot add the header
    assert answered == 403 and json.loads(body)["code"] == "data_pages.cross_site"
    assert fresh.asked()[0]["headers"]["x-original-method"] == "POST"
    assert fresh.seen() == []


def test_a_back_end_that_is_not_there_is_a_503_and_nothing_is_forwarded(pki):
    running = Console(pki, backend=False)
    try:
        for target in SESSION_PATHS:
            status, headers, body = running.request(target, headers=session())
            assert status == 503 and json.loads(body)["code"] == "data_pages.unavailable"
            assert headers["Retry-After"] == "5"
        assert running.seen() == []
        # the public files need no session and no back end
        assert running.request("/questions/ns.json")[0] == 200
    finally:
        running.close()


@pytest.mark.parametrize("headers", [
    {}, session(), session(**{"X-Launchpad-Subrequest": "data-pages"}),
])
def test_the_authorize_route_does_not_exist_from_outside(fresh, headers):
    for target in ("/api/coa/authorize", "/api/coa/authorize?x=1", "/_launchpad_coa_authorize"):
        status, answered, body = fresh.request(target, headers=headers)
        assert status == 404
        no_token_in(answered, body)
    assert fresh.asked() == [] and fresh.seen() == []


def test_a_client_cannot_pose_as_nginx_towards_the_back_end(fresh):
    """Whatever the back end answers through /api/, the marker never arrives and the header
    that carries a token never leaves."""
    status, headers, body = fresh.request("/api/anything", headers=session(**{
        "X-Launchpad-Subrequest": "data-pages", "X-Original-Method": "GET"}))
    assert status == 200
    received = json.loads(body)["headers"]
    assert "x-launchpad-subrequest" not in received and "x-original-method" not in received
    assert headers.get("X-Coa-Authorization") is None and headers.get("X-Coa-Refusal") is None
    assert headers.get("X-Coa-User") is None
    # …and by way of a path that normalizes to the route: still nginx's own 404
    for target in ("/api/coa/data/../authorize", "/api/coa/files/%2e%2e/authorize",
                   "/api/x/../coa/authorize"):
        assert fresh.request(target, headers=session(**{
            "X-Launchpad-Subrequest": "data-pages"}))[0] == 404, target
    assert [asked["target"] for asked in fresh.asked()] == ["/api/anything"]


SPOOFED = {
    "X-Forwarded-For": "198.51.100.7", "X-Forwarded-Host": "evil.example",
    "X-Forwarded-Proto": "http", "X-Forwarded-Port": "1", "Forwarded": "for=198.51.100.7",
    "X-Real-IP": "198.51.100.7", "X-Coa-Authorizer-Context": '{"sub": "somebody-else"}',
    "X-Coa-User-Authorization": "Bearer forged", "X-Coa-Authorization": "Bearer forged",
    "X-Coa-User": "forged-account",
    "x-apigw-api-id": "abc123", "X-Amz-Security-Token": "forged", "X-Amz-Date": "20260101",
    "X-Amz-Content-Sha256": "forged", "X-Launchpad-Subrequest": "data-pages",
    "X-Original-Method": "GET", "X-Launchpad-Data": "1",
}


@pytest.mark.parametrize("target", [*SESSION_PATHS, "/questions/ns.json",
                                    "/downloads/coa-entry-ca.pem"])
def test_the_entry_never_sees_headers_a_client_wrote_to_pose_as_its_front(fresh, target):
    status, _headers, _body = fresh.request(target, headers=session(**SPOOFED))
    assert status == 200
    (seen,) = fresh.seen()
    for name in SPOOFED:
        assert name.lower() not in seen["headers"], name
    assert "forged" not in json.dumps(seen["headers"])
    assert "cookie" not in seen["headers"]
    # the public files travel without anybody's credential
    assert ("authorization" in seen["headers"]) == target.startswith("/api/coa/")


@pytest.mark.parametrize(("target", "status"), [
    ("/api/coa/idp/realms/master/protocol/openid-connect/token", 404),   # not the provider
    ("/api/coa/agentcore/mcp/", 404),         # MCP clients go to the entry itself
    ("/api/coa/agentcore/other/", 404),
    ("/api/coa/healthz", 404),
    ("/api/coa/", 404),
    ("/api/coa/datax/", 404),
    ("/api/coa/data/../idp/realms/master/", 404),             # resolves to /api/coa/idp/…
    ("/api/coa/data/%2e%2e/idp/realms/master/", 404),
    # the paths a browser holding a token of its own would use
    ("/coa/api/namespaces", 404),
    ("/coa/agentcore/serve/invocations", 404),
    ("/coa/agentcore/mcp/", 404),
    ("/files/ontology.4f3a9c", 404),
    # a `..` segment, in any spelling, that nginx's own normalization keeps inside the prefix
    ("/api/coa/data/a/../namespaces", 400),
    ("/api/coa/data/a/%2e%2e/namespaces", 400),
    ("/api/coa/data/a/.%2E/namespaces", 400),
    ("/api/coa/data/a/..%2fnamespaces", 400),
    ("/api/coa/data/a/%2e%2e%2Fnamespaces", 400),
    ("/api/coa/data/a/b/..", 400),
    ("/api/coa/agentcore/serve/x/../invocations", 400),
    ("/api/coa/files/a/../ticket", 400),
    ("/api/coa/x/../data/namespaces", 400),   # normalizes INTO the prefix; the raw URI says no
])
def test_nothing_else_is_forwarded(fresh, target, status):
    assert fresh.request(target, headers=session())[0] == status
    assert fresh.seen() == []


def test_a_query_may_hold_two_dots(fresh):
    status, _h, body = fresh.request("/api/coa/data/search?q=a/../b&r=..", headers=session())
    assert status == 200 and json.loads(body) == {"seen": "/api/search?q=a/../b&r=.."}


@pytest.mark.parametrize("target", [
    "/idp/realms/platform/../../../questions/x",      # a path that climbs out of its prefix
    "/api/../questions/x",
    "/questions/a/../x.json",
    "/questions/%2e%2e/questions/x.json",
    "/x/..%2fdownloads/coa-entry-ca.pem",
    "/downloads/a/..%5c..%5cx",
])
def test_the_public_files_are_judged_by_the_raw_address_too(fresh, target):
    status, _headers, _body = fresh.request(target)
    assert status == 400
    assert fresh.seen() == []


def test_a_path_that_climbs_out_of_the_prefix_is_the_console_itself_not_the_entry(fresh):
    status, _headers, body = fresh.request("/api/coa/data/../../../idp/admin/",
                                           headers=session())
    assert status == 200 and "<title>console</title>" in body   # the SPA's own fallback
    assert fresh.seen() == []


def test_public_files_are_read_only_sandboxed_and_need_no_session(fresh):
    status, headers, _body = fresh.request("/questions/ns-sales.json")
    assert status == 200
    assert headers["Content-Security-Policy"] == (
        "default-src 'none'; sandbox; frame-ancestors 'none'")
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers.get("Set-Cookie") is None
    assert fresh.request("/downloads/coa-entry-ca.pem")[0] == 200
    assert [s["target"] for s in fresh.seen()] == [
        "/questions/ns-sales.json", "/downloads/coa-entry-ca.pem"]
    assert fresh.asked() == []
    for target in ("/questions/x.json", "/downloads/x.zip"):
        for method in ("POST", "PUT", "DELETE"):
            assert fresh.request(target, method, body=b"x")[0] == 403, (method, target)
        # a GET may not carry a megabyte to the entry
        assert fresh.request(target, "GET", body=b"x" * 2048)[0] == 413
    assert len(fresh.seen()) == 2


def test_runtime_config_is_served_from_the_generated_file(fresh):
    status, headers, body = fresh.request("/runtime-config.json")
    assert status == 200 and json.loads(body) == {"region": "cn-northwest-1"}
    assert headers["Content-Type"] == "application/json"
    assert headers["Cache-Control"] == "no-store"
    assert fresh.seen() == []


def test_a_download_ticket_is_redeemed_with_the_session(fresh):
    """COA's API answers a download with `/files/<ticket>`; the page fetches it under
    /api/coa/ with its session, and the entry gets the ticket with that person's token."""
    status, headers, body = fresh.request("/api/coa/files/ontology.4f3a9c", headers=session())
    assert status == 200 and body.startswith("@prefix ex:")
    (seen,) = fresh.seen()
    assert seen["target"] == "/files/ontology.4f3a9c"
    assert seen["headers"]["authorization"] == "Bearer " + TOKEN.format("alice")
    assert "cookie" not in seen["headers"]
    # the entry says "save this, never show it"; the console says so too, once
    assert headers["Content-Disposition"] == "attachment"
    assert headers["Cache-Control"] == "no-store"
    assert headers.get_all("Content-Security-Policy") == [
        "default-src 'none'; sandbox; frame-ancestors 'none'"]
    assert headers.get_all("X-Content-Type-Options") == ["nosniff"]
    for method in ("POST", "PUT", "DELETE"):
        assert fresh.request("/api/coa/files/ontology.4f3a9c", method, body=b"x",
                             headers=session())[0] == 405, method
    assert fresh.request("/api/coa/files/ontology.4f3a9c", "GET", body=b"x" * 2048,
                         headers=session())[0] == 413
    assert len(fresh.seen()) == 1


def test_an_answer_reaches_the_reader_while_the_rest_is_still_being_written(fresh):
    """Question answering streams: the first words must not wait for the last."""
    request = urllib.request.Request(
        f"http://127.0.0.1:{fresh.port}/api/coa/agentcore/serve/slow", method="POST",
        data=b"{}", headers=session())
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    started = time.monotonic()
    with opener.open(request, timeout=20) as response:
        first = response.readline()
        first_at = time.monotonic() - started
        rest = response.read()
        done_at = time.monotonic() - started
    assert first == b"data: first\n" and b"data: second" in rest
    assert first_at < 1.0 and done_at - first_at > 1.0, (first_at, done_at)


@pytest.mark.parametrize("target, method", [
    ("/api/coa/data/namespaces", "GET"), ("/api/coa/data/namespaces", "POST"),
    ("/api/coa/agentcore/serve/invocations", "POST"), ("/api/coa/files/ticket-1", "GET"),
])
def test_the_pages_second_send_reaches_the_back_end_marked_and_the_entry_unmarked(
        fresh, target, method):
    """The entry's own 401 passes to the page unchanged (below); the page sends the request
    once more with `X-Launchpad-Data: retry` (frontend `coa/auth/session.ts`). nginx hands
    the marker to the back end's question — which then names a new token — and, like the
    marker of every request, not to the entry. Nothing else about the request differs."""
    body = b"{}" if method == "POST" else None
    for marker in ("1", "retry"):
        status, _h, _b = fresh.request(target, method, body=body,
                                       headers=session(**{"X-Launchpad-Data": marker}))
        assert status == 200
    first, second = fresh.asked()
    assert (first["headers"]["x-launchpad-data"], second["headers"]["x-launchpad-data"]) == (
        "1", "retry")
    assert second["headers"]["x-original-method"] == method and second["body"] == ""
    sent, sent_again = fresh.seen()
    assert sent["headers"]["authorization"] == "Bearer " + TOKEN.format("alice")
    assert sent_again["headers"]["authorization"] == "Bearer " + TOKEN.format(
        "alice-traded-again")
    for forwarded in (sent, sent_again):
        assert "x-launchpad-data" not in forwarded["headers"]
        assert "cookie" not in forwarded["headers"]
    assert (sent["method"], sent["target"], sent["body"]) == (
        sent_again["method"], sent_again["target"], sent_again["body"])


@pytest.mark.parametrize("status", [400, 401, 403, 404, 429, 500, 502, 503])
def test_what_the_entry_itself_answers_passes_unchanged(fresh, status):
    """Also the statuses nginx has its own answer for in these locations."""
    answered, headers, body = fresh.request(f"/api/coa/data/entry-says-{status}",
                                            headers=session())
    assert answered == status
    assert json.loads(body) == {"message": "the entry's own words"}
    assert headers.get("Retry-After") is None


@pytest.mark.parametrize("upstream", ["absent", "closes"])
@pytest.mark.parametrize("target", [*SESSION_PATHS, "/questions/ns.json",
                                    "/downloads/coa-entry-ca.pem"])
def test_an_entry_that_refuses_or_drops_the_connection_is_a_503_with_a_sentence(
    pki, upstream, target
):
    """At its connection limits the entry closes a new connection at once. nginx has
    already decided to forward, so its own answer would be a bare 502 page."""
    running = Console(pki, upstream=upstream)
    try:
        method = "POST" if "agentcore" in target else "GET"
        status, headers, body = running.request(
            target, method, body=b"{}" if method == "POST" else None, headers=session())
        assert status == 503
        assert headers["Content-Type"] == "application/json"
        assert headers["Retry-After"] == "5" and headers["Cache-Control"] == "no-store"
        message = json.loads(body)
        assert message["code"] == "DataServiceUnavailable"
        assert "请稍后重试" in message["message"] and "try again" in message["message"]
        assert "nginx" not in body.lower()
        assert headers["X-Content-Type-Options"] == "nosniff"
    finally:
        running.close()


def test_the_kernel_probes_an_idle_client_connection(fresh):
    if shutil.which("ss") is None:
        pytest.skip("ss (iproute2) not installed")
    with socket.create_connection(("127.0.0.1", fresh.port)) as client:
        client.sendall(b"GET /runtime-config.json HTTP/1.1\r\nHost: x\r\n\r\n")
        client.recv(65536)
        local = client.getsockname()[1]
        # nginx's end of this connection: source port = the console's, peer port = ours
        ours = f"( sport = :{fresh.port} and dport = :{local} )"
        out = subprocess.run(["ss", "-tno", "state", "established", ours],
                             capture_output=True, text=True, check=True).stdout
    timers = re.findall(r"timer:\(keepalive,(\d+)(sec|min)", out)
    assert timers, out
    value, unit = timers[0]
    assert unit == "sec" and int(value) <= 60, out   # not the kernel's two hours


@pytest.mark.parametrize(("certificate", "trusted", "why"), [
    ("stranger", "ca", "issued by a CA the host does not trust"),
    ("elsewhere", "ca", "issued by the entry CA for another address"),
    ("entry", "other-ca", "the host trusts another CA"),
])
def test_an_entry_whose_certificate_does_not_check_out_gets_nothing(pki, certificate, trusted,
                                                                    why):
    running = Console(pki, upstream_cert=certificate, trusted_ca=trusted)
    try:
        status, _headers, _body = running.request("/api/coa/data/namespaces",
                                                  headers=session())
        assert status == 503, why                 # (nginx's 502, told as "cannot be reached")
        assert len(running.asked()) == 1, why     # the back end had named a token…
        assert running.seen() == [], why          # …and it never left the host
        assert "certificate" in running.error_log.read_text().lower()
        assert running.request("/questions/x.json")[0] == 503
        assert running.request("/api/coa/files/ontology.4f3a9c", headers=session())[0] == 503
    finally:
        running.close()


# ─── the limits, with the real nginx ───────────────────────────────────────────


def _hold(console: "Console", who: str, results: list, sitting: int = 1) -> threading.Thread:
    """One slow answer (3 s at the stand-in) for `who`, in the background."""
    def run() -> None:
        results.append(console.request("/api/coa/agentcore/serve/slow", "POST", body=b"{}",
                                       headers=session(who, sitting))[0])
    thread = threading.Thread(target=run)
    thread.start()
    return thread


def _wait_for(console: "Console", count: int) -> None:
    for _ in range(100):
        if len(console.seen()) >= count:
            return
        time.sleep(0.05)
    raise AssertionError(f"the entry saw {len(console.seen())} requests, not {count}")


DATA = "/api/coa/data/namespaces"


def test_one_person_cannot_hold_more_than_their_share_however_many_cookies_they_have(pki):
    """The share is the account's. Signing in again — a new cookie — or sending
    a header of one's own choosing does not make a second person."""
    running = Console(pki, limits={"LAUNCHPAD_COA_USER_CONNS": "2"})
    held: list = []
    try:
        threads = [_hold(running, "alice", held, sitting) for sitting in (1, 2)]
        _wait_for(running, 2)
        for headers in (session("alice", 3), session("alice", 1),
                        session("alice", 4, **{"X-Coa-User": ACCOUNT.format("bob")})):
            status, answered, body = running.request(DATA, headers=headers)
            assert status == 429
            assert json.loads(body)["code"] == "data_pages.too_many_requests"
            assert "请稍后重试" in json.loads(body)["message"]
            assert (answered["Retry-After"], answered["Content-Type"]) == (
                "1", "application/json")
        assert len(running.seen()) == 2   # none of the three reached the entry
        # somebody else is not affected, and neither is she once an answer has ended
        assert running.request(DATA, headers=session("bob"))[0] == 200
        for thread in threads:
            thread.join(20)
        assert held == [200, 200]
        assert running.request(DATA, headers=session("alice", 3))[0] == 200
    finally:
        running.close()


def test_question_answering_has_a_smaller_share_of_its_own(pki):
    """An answer may take 15 minutes: a person's answers in flight are capped below their
    other requests, which go on while the answers run."""
    running = Console(pki, limits={"LAUNCHPAD_COA_USER_SERVE_CONNS": "1"})
    held: list = []
    try:
        thread = _hold(running, "alice", held)
        _wait_for(running, 1)
        serve = "/api/coa/agentcore/serve/invocations"
        assert running.request(serve, "POST", body=b"{}", headers=session("alice", 2))[0] == 429
        assert running.request(DATA, headers=session("alice"))[0] == 200
        assert running.request("/api/coa/files/ontology.4f3a9c", headers=session("alice"))[0] == 200
        assert running.request(serve, "POST", body=b"{}", headers=session("bob"))[0] == 200
        thread.join(20)
        assert held == [200]
        assert running.request(serve, "POST", body=b"{}", headers=session("alice"))[0] == 200
    finally:
        running.close()


def test_a_session_cookie_sent_twice_is_refused_before_anybody_is_asked(fresh):
    """The back end reads the LAST cookie of a name, nginx the first (and without regard to
    case): two of them would let the value nginx counts by differ from the session."""
    mine, other = cookie_of("alice"), cookie_of("mallory")
    for cookie in (f"launchpad_session={other}; launchpad_session={mine}",
                   f"launchpad_session={other};launchpad_session={mine}",
                   f"a=1; LAUNCHPAD_SESSION={other}; b=2; launchpad_session={mine}"):
        for target in SESSION_PATHS:
            assert fresh.request(target, headers={"Cookie": cookie})[0] == 400, cookie
    assert fresh.asked() == [] and fresh.seen() == []
    # other cookies beside it — also ones whose names merely contain ours — change nothing
    status, _headers, _body = fresh.request(DATA, headers={
        "Cookie": f"theme=dark; x_launchpad_session=1; launchpad_session={mine}; "
                  "launchpad_session_hint=2"})
    assert status == 200
    assert fresh.seen()[0]["headers"]["authorization"] == "Bearer " + TOKEN.format("alice")


def test_nothing_is_forwarded_for_an_account_the_back_end_did_not_name(fresh):
    """A back end older than this site answers 204 without the account: the request is
    not forwarded uncounted."""
    for target in SESSION_PATHS:
        status, headers, body = fresh.request(target, headers=session("nameless"))
        assert status == 503 and json.loads(body)["code"] == "data_pages.unavailable"
        assert headers["Retry-After"] == "5"
        no_token_in(headers, body)
    assert len(fresh.asked()) == len(SESSION_PATHS) and fresh.seen() == []


def test_one_cookie_cannot_ask_faster_than_its_rate_signed_in_or_not(pki):
    running = Console(pki, limits={"LAUNCHPAD_COA_SESSION_RATE": "1r/s",
                                   "LAUNCHPAD_COA_SESSION_BURST": "2"})
    try:
        statuses = [running.request(DATA, headers=session("alice"))[0] for _ in range(8)]
        assert statuses[:3] == [200, 200, 200] and statuses.count(429) >= 4, statuses
        assert len(running.seen()) == statuses.count(200)
        assert running.request(DATA, headers=session("bob"))[0] == 200
        # a cookie the back end refuses is held to the same rate: past it, the back end is
        # not even asked — and what it used up was its own allowance, nobody else's
        running.backend_log.write_text("")
        refused = [running.request(DATA, headers=session("signed-out"))[0] for _ in range(8)]
        assert refused[:3] == [401, 401, 401] and refused.count(429) >= 4, refused
        assert len(running.asked()) == refused.count(401)
        assert running.request(DATA, headers=session("carol"))[0] == 200
    finally:
        running.close()


def test_requests_that_fail_the_session_check_take_nothing_from_people_who_are_signed_in(pki):
    """A rate for everybody together, counted before the back end has
    said who is asking, could be used up by people who are not signed in. So a flood of
    them (every cookie well-shaped and different, each refused by the back end) leaves the
    signed-in person's requests alone, while it is running and after."""
    running = Console(pki)
    served: list[int] = []
    flood: list[int] = []

    def refused(start: int) -> None:
        for sitting in range(start, start + 250):
            flood.append(running.request(DATA, headers=session("signed-out", sitting))[0])

    try:
        threads = [threading.Thread(target=refused, args=(n * 1000,)) for n in range(6)]
        for thread in threads:
            thread.start()
        while any(thread.is_alive() for thread in threads):
            served.append(running.request(DATA, headers=session("alice"))[0])
        for thread in threads:
            thread.join(60)
        served += [running.request(DATA, headers=session("alice"))[0] for _ in range(12)]
        assert set(flood) == {401} and len(flood) == 1500
        assert set(served) == {200} and len(served) >= 12, sorted(set(served))
        assert len(running.seen()) == len(served)
    finally:
        running.close()


def test_signed_in_users_together_cannot_take_more_of_the_entry_than_its_share(pki):
    """Counted after authentication: refused sessions and the public files use none of it."""
    running = Console(pki, limits={"LAUNCHPAD_COA_ENTRY_CONNS": "2"})
    held: list = []
    try:
        threads = [_hold(running, who, held) for who in ("alice", "bob")]
        _wait_for(running, 2)
        status, headers, body = running.request("/api/coa/data/namespaces",
                                                headers=session("carol"))
        # (each of the two holds ONE: well inside a person's own share)
        assert status == 503 and json.loads(body)["code"] == "DataServiceUnavailable"
        assert headers["Retry-After"] == "5"
        assert running.request("/questions/ns.json")[0] == 200       # their own pool
        assert running.request("/api/coa/data/namespaces",
                               headers=session("builtin-admin"))[0] == 403
        for thread in threads:
            thread.join(20)
        assert held == [200, 200]
        assert running.request("/api/coa/data/namespaces", headers=session("carol"))[0] == 200
    finally:
        running.close()


# ─── infra/ec2/data-pages.sh ───────────────────────────────────────────────────

FAKE_AWS = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_AWS_LOG"
case "${FAKE_AWS_MODE:-ok}" in
  missing) echo "An error occurred (ParameterNotFound) when calling GetParameter" >&2
           exit 254 ;;
  denied)  echo "An error occurred (AccessDeniedException) when calling GetParameter" >&2
           exit 254 ;;
  denied-once) if [ ! -e "$FAKE_AWS_LOG.second" ]; then touch "$FAKE_AWS_LOG.second"
                 echo "An error occurred (AccessDeniedException)" >&2; exit 254; fi ;;
esac
printf '%s\\n' "$FAKE_AWS_VALUE"
"""
SETTINGS = '{"entryOrigin": "https://203.0.113.10:8443", "clientId": "coa-mcp-cli"}'
ISSUER = "https://203.0.113.10:8443/idp/realms/platform"


@pytest.fixture
def host(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "aws").write_text(FAKE_AWS)
    (bin_dir / "aws").chmod(0o755)
    env_file = tmp_path / "env"
    env_file.write_text(
        "LAUNCHPAD_ENV_NAME=v3\nLAUNCHPAD_REGION=cn-northwest-1\n"
        f"LAUNCHPAD_OIDC_ISSUER={ISSUER}\nLAUNCHPAD_OIDC_CLIENT_SECRET=never-read\n")
    state = tmp_path / "state"
    log = tmp_path / "aws.log"

    def refresh(value: str = SETTINGS, mode: str = "ok", *, dry_run: bool = False,
                attempts: str = "1") -> subprocess.CompletedProcess:
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
               "FAKE_AWS_LOG": str(log), "FAKE_AWS_MODE": mode, "FAKE_AWS_VALUE": value,
               "DATA_PAGES_RETRY_SECONDS": "0"}
        body = ('. "$1"; plan() { printf "  + %s\\n" "$*"; }; refresh_data_pages "$2" "$3" plan'
                if dry_run else '. "$1"; refresh_data_pages "$2" "$3" _data_pages_exec "$4"')
        return subprocess.run(["bash", "-euo", "pipefail", "-c", body, "_", str(PAGES_LIB),
                               str(env_file), str(state), attempts],
                              env=env, capture_output=True, text=True)

    return refresh, state, env_file, log


def test_the_runtime_configuration_is_what_the_pages_read(host):
    refresh, state, _env, log = host
    out = refresh()
    assert out.returncode == 0 and out.stderr == "", out.stderr
    assert json.loads((state / "runtime-config.json").read_text()) == {
        "region": "cn-northwest-1",
        "apiEndpoint": "/api/coa/data",           # paths on the console's own address ...
        "agentCoreEndpoint": "/api/coa/agentcore/serve/",
        "entryCaCertificateUrl": "/downloads/coa-entry-ca.pem",
        # ... and what the MCP page shows for a client of one's own: the entry itself
        "mcpEndpoint": "https://203.0.113.10:8443/agentcore/mcp/",
        "authority": ISSUER,
        "clientId": "coa-mcp-cli",
    }
    assert (state / "data-pages.env").read_text() == "COA_ENTRY_ORIGIN=https://203.0.113.10:8443\n"
    for name in ("runtime-config.json", "data-pages.env"):
        assert (state / name).stat().st_mode & 0o777 == 0o644     # nginx's workers read them
    # one read, of this environment's parameter, undecrypted (it is not a secret)
    assert log.read_text().splitlines() == [
        "ssm get-parameter --name /launchpad/v3/data-pages --region cn-northwest-1 "
        "--query Parameter.Value --output text"]
    assert "never-read" not in out.stdout + (state / "runtime-config.json").read_text()


def test_every_address_the_pages_request_is_a_path_nginx_forwards(host):
    """The two endpoints requests go to are paths on the console's own
    address, never another host; the only absolute address is the one the MCP page shows."""
    refresh, state, _env, _log = host
    refresh()
    config = json.loads((state / "runtime-config.json").read_text())
    site = site_with_pages()
    forwarded = [prefix for prefix in re.findall(r"location \^~ (/\S+) \{", site)
                 if re.search(r"proxy_pass https://coa_entry|try_files /- @coa_forward_",
                              location(site, f"location ^~ {prefix} {{"))]
    assert len(forwarded) == 5
    for key in ("apiEndpoint", "agentCoreEndpoint", "entryCaCertificateUrl"):
        assert config[key].startswith("/") and not config[key].startswith("//"), key
        path = config[key].rstrip("/") + "/"
        assert any(path.startswith(prefix) for prefix in forwarded), key
    patterns = [pattern.replace("?<", "?P<") for pattern in
                re.findall(r'"~(\^/api/coa[^"]+)" ', site)]
    for key in ("apiEndpoint", "agentCoreEndpoint"):
        assert any(re.match(pattern, config[key].rstrip("/") + "/x") for pattern in patterns), key
    assert [key for key, value in config.items() if "://" in str(value)] == [
        "mcpEndpoint", "authority"]
    assert config["mcpEndpoint"] == f"{ENTRY}/agentcore/mcp/"


def test_a_second_run_writes_nothing_and_a_changed_parameter_is_picked_up(host):
    refresh, state, _env, _log = host
    refresh()
    stamps = {p.name: p.stat().st_mtime_ns for p in state.iterdir()}
    out = refresh()
    assert "runtime-config.json unchanged" in out.stdout
    assert "data-pages.env unchanged" in out.stdout
    assert {p.name: p.stat().st_mtime_ns for p in state.iterdir()} == stamps
    out = refresh(SETTINGS.replace("203.0.113.10", "203.0.113.77"))
    # the entry moved: nginx's upstream, and the MCP address the pages show
    assert "data-pages.env written" in out.stdout and "runtime-config.json written" in out.stdout
    assert (state / "data-pages.env").read_text() == "COA_ENTRY_ORIGIN=https://203.0.113.77:8443\n"
    config = json.loads((state / "runtime-config.json").read_text())
    assert config["mcpEndpoint"] == "https://203.0.113.77:8443/agentcore/mcp/"
    out = refresh(SETTINGS.replace("coa-mcp-cli", "coa-cli"))
    assert "data-pages.env written" in out.stdout and "runtime-config.json written" in out.stdout


def test_an_environment_without_the_parameter_has_no_data_pages(host):
    refresh, state, _env, _log = host
    out = refresh(mode="missing")
    assert out.returncode == 0 and out.stderr == ""
    assert "no data pages for this environment" in out.stdout and not state.exists()
    # ... and one that had them loses them when the parameter goes (the stack dropped it)
    refresh()
    out = refresh(mode="missing")
    assert "removed the files of an earlier configuration" in out.stdout
    assert list(state.iterdir()) == []


def test_a_read_that_fails_keeps_what_was_there_and_says_so(host):
    refresh, state, _env, log = host
    refresh()
    before = (state / "data-pages.env").read_text()
    out = refresh(mode="denied", attempts="3")
    assert out.returncode == 0                                   # never aborts its caller
    assert "WARNING" in out.stderr and "AccessDeniedException" in out.stderr
    assert (state / "data-pages.env").read_text() == before
    assert len(log.read_text().splitlines()) == 1 + 3            # tried three times
    # a permission that arrives a moment later (first boot) is waited for
    log.write_text("")
    out = refresh(SETTINGS.replace("coa-mcp-cli", "coa-mcp-cli-2"), mode="denied-once",
                  attempts="3")
    assert out.stderr == "" and len(log.read_text().splitlines()) == 2
    assert json.loads((state / "runtime-config.json").read_text())["clientId"] == "coa-mcp-cli-2"


def test_a_parameter_that_does_not_exist_is_not_retried(host):
    refresh, _state, _env, log = host
    refresh(mode="missing", attempts="5")
    assert len(log.read_text().splitlines()) == 1


@pytest.mark.parametrize(("value", "why"), [
    ("not json", "not JSON"),
    ("[]", "not a JSON object"),
    ('{"clientId": "coa-mcp-cli"}', "entryOrigin is not an https origin"),
    ('{"entryOrigin": "http://203.0.113.10:8443", "clientId": "coa-mcp-cli"}', "entryOrigin"),
    ('{"entryOrigin": "https://203.0.113.10:8443/api", "clientId": "coa-mcp-cli"}', "entryOrigin"),
    ('{"entryOrigin": "https://203.0.113.10:8443;", "clientId": "coa-mcp-cli"}', "entryOrigin"),
    ('{"entryOrigin": "https://203.0.113.10:8443", "clientId": ""}', "clientId"),
    ('{"entryOrigin": "https://203.0.113.10:8443", "clientId": "a b"}', "clientId"),
    ('{"entryOrigin": "https://203.0.113.10:8443", "clientId": 7}', "clientId"),
])
def test_settings_that_cannot_be_used_change_nothing(host, value, why):
    refresh, state, _env, _log = host
    out = refresh(value)
    assert out.returncode == 0 and why in out.stderr and "WARNING" in out.stderr
    assert not state.exists()


def test_data_pages_need_the_sign_in_they_take_their_token_from(host):
    refresh, state, env_file, _log = host
    env_file.write_text("LAUNCHPAD_ENV_NAME=v3\nLAUNCHPAD_REGION=cn-northwest-1\n")
    out = refresh()
    assert out.returncode == 0 and "has no LAUNCHPAD_OIDC_ISSUER" in out.stderr
    assert not state.exists()


def test_a_host_without_an_env_file_or_an_environment_name_is_skipped(host, tmp_path):
    refresh, state, env_file, log = host
    env_file.write_text("LAUNCHPAD_REGION=cn-northwest-1\n")
    assert "names no environment or region" in refresh().stdout
    env_file.unlink()
    assert "skipped — no readable" in refresh().stdout
    assert not state.exists() and not log.exists()


def test_a_dry_run_prints_the_plan_and_writes_nothing(host):
    refresh, state, _env, _log = host
    out = refresh(dry_run=True)
    assert out.returncode == 0
    assert out.stdout.count("  + install -D -m 0644 ") == 2
    assert not state.exists()


# ─── the update-time half of the site ──────────────────────────────────────────


def _refresh_site(tmp_path: Path, pages_dir: Path) -> tuple[str, subprocess.CompletedProcess]:
    site = tmp_path / "launchpad"
    site.write_text("server {\n  listen 8443 ssl default_server;\n}\n")
    out = subprocess.run(
        ["bash", "-c", '. "$1"; plan() { printf "  + %s\\n" "$*"; }; '
         'refresh_nginx_site "$2" "$3" plan', "_", str(SITE_LIB), str(site), "/srv/dist"],
        env={**os.environ, "LAUNCHPAD_DATA_PAGES_DIR": str(pages_dir)},
        capture_output=True, text=True)
    return site.read_text(), out


def test_host_update_renders_the_data_pages_from_the_hosts_own_file(tmp_path):
    pages = tmp_path / "pages"
    pages.mkdir()
    _site, out = _refresh_site(tmp_path, pages)          # no file: no data pages
    assert "coa_entry" not in out.stdout and "data pages →" not in out.stdout
    (pages / "data-pages.env").write_text("COA_ENTRY_ORIGIN=https://203.0.113.10:8443\n")
    _site, out = _refresh_site(tmp_path, pages)
    assert "data pages → https://203.0.113.10:8443" in out.stdout
    assert "+  server 203.0.113.10:8443 max_conns=200;" in out.stdout   # the diff shown
    assert f"+    alias {pages}/runtime-config.json;" in out.stdout


def test_a_data_pages_file_that_names_no_origin_leaves_the_site_alone(tmp_path):
    pages = tmp_path / "pages"
    pages.mkdir()
    (pages / "data-pages.env").write_text("COA_ENTRY_ORIGIN=http://203.0.113.10;evil\n")
    site, out = _refresh_site(tmp_path, pages)
    assert out.returncode == 0 and "WARNING" in out.stderr and "left untouched" in out.stderr
    assert site == "server {\n  listen 8443 ssl default_server;\n}\n"
    assert "install" not in out.stdout


# ─── the wiring ────────────────────────────────────────────────────────────────


def test_first_boot_reads_the_settings_before_it_renders_the_site():
    body = _script_text()
    read = body.index('refresh_data_pages /etc/launchpad/env "$NGINX_DATA_PAGES_DIR" '
                      "_data_pages_exec 12")
    rendered = body.index('/home/ubuntu/launchpad/frontend/dist 8000 "" "$COA_ENTRY_ORIGIN"')
    assert body.index('/data-pages.sh"') < read < rendered < body.index("\nnginx -t\n")
    # after the env file exists (the issuer is in it) and nginx is installed
    assert body.index("} > /etc/launchpad/env") < read


def test_host_update_reads_them_again_before_its_nginx_step_and_never_aborts_on_them():
    script = (EC2.parents[1] / "scripts" / "host-update.sh").read_text()
    step = script[script.index('log "12/14 nginx site'):script.index('log "12a/14')]
    assert step.index('refresh_data_pages "$ENV_FILE" "$NGINX_DATA_PAGES_DIR" run') < step.index(
        'refresh_nginx_site "$NGINX_SITE" "$ROOT/frontend/dist" run')
    assert "refresh_data_pages() {" in PAGES_LIB.read_text()
    function = PAGES_LIB.read_text().split("refresh_data_pages() {")[1]
    returns = re.findall(r"^\s*return (\d+)", function, re.M)
    assert returns and set(returns) == {"0"}


def test_the_stub_is_untouched_and_the_settings_travel_by_parameter():
    """UserData has no room left and would not reach a running host."""
    stub = _user_data_text()
    for name in ("CoaEntryOrigin", "DataPagesClientId", "data-pages", "DATA_PAGES"):
        assert name not in stub, name
    assert "LAUNCHPAD_BOOT_COA" not in _script_text()


# ─── the template ──────────────────────────────────────────────────────────────


def test_the_entry_origin_parameter_accepts_an_origin_and_nothing_else():
    parameter = _load()["Parameters"]["CoaEntryOrigin"]
    assert parameter["Default"] == ""
    pattern = re.compile(parameter["AllowedPattern"])
    for accepted in ("", "https://203.0.113.10:8443", "https://coa.example.internal",
                     "https://coa-entry.example.internal:443"):
        assert pattern.match(accepted), accepted
    for refused in ("http://203.0.113.10:8443", "https://203.0.113.10:8443/",
                    "https://203.0.113.10:8443/api", "https://u@203.0.113.10",
                    "https://203.0.113.10:8443;", 'https://203.0.113.10:8443"', "203.0.113.10",
                    "https://203.0.113.10:8443 x", "https://-a", "https://a-"):
        assert not pattern.match(refused), refused
    # the same rule the host applies before it renders the origin into the site
    (host_rule,) = re.findall(r"\[\[ \"\$1\" =~ (\S+) \]\]", SITE_LIB.read_text())
    assert parameter["AllowedPattern"] == "^$|" + host_rule
    client = _load()["Parameters"]["DataPagesClientId"]
    assert client["Default"] == "coa-mcp-cli"
    assert re.fullmatch(client["AllowedPattern"], "coa-mcp-cli")
    for refused in ("", "a b", 'a"b', "a{b}"):
        assert not re.fullmatch(client["AllowedPattern"], refused), refused


def test_the_settings_are_one_parameter_the_host_may_read_and_nothing_more():
    template = _load()
    assert template["Conditions"]["UseDataPages"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "CoaEntryOrigin"}, ""]}]}
    settings = template["Resources"]["DataPagesSettings"]
    assert settings["Type"] == "AWS::SSM::Parameter" and settings["Condition"] == "UseDataPages"
    properties = settings["Properties"]
    assert properties["Type"] == "String"                      # not a secret
    assert properties["Name"] == {"Fn::Sub": "/launchpad/${EnvName}/data-pages"}
    value = properties["Value"]["Fn::Sub"]
    filled = value.replace("${CoaEntryOrigin}", "https://203.0.113.10:8443").replace(
        "${DataPagesClientId}", "coa-mcp-cli")
    assert json.loads(filled) == json.loads(SETTINGS)          # what data-pages.sh parses
    policy = template["Resources"]["DataPagesSettingsRead"]
    assert policy["Type"] == "AWS::IAM::Policy" and policy["Condition"] == "UseDataPages"
    assert policy["Properties"]["Roles"] == [{"Ref": "InstanceRole"}]
    [statement] = policy["Properties"]["PolicyDocument"]["Statement"]
    assert statement["Effect"] == "Allow" and statement["Action"] == "ssm:GetParameter"
    assert statement["Resource"] == [{
        "Fn::Sub": "arn:${AWS::Partition}:ssm:${AWS::Region}:${AWS::AccountId}"
                   ":parameter/launchpad/${EnvName}/data-pages"}]
    # the name the host derives is the name the template gives
    assert 'name="/launchpad/$env_name/data-pages"' in PAGES_LIB.read_text()


def test_data_pages_need_unified_sign_in():
    rule = _load()["Rules"]["TheDataPagesNeedUnifiedSignIn"]
    assert rule["RuleCondition"] == {"Fn::Not": [{"Fn::Equals": [{"Ref": "CoaEntryOrigin"}, ""]}]}
    [assertion] = rule["Assertions"]
    assert assertion["Assert"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "UnifiedSignInSecretName"}, ""]}]}


def test_the_template_text_names_no_partition_or_account():
    text = TEMPLATE_PATH.read_text(encoding="utf-8")
    block = text[text.index("  DataPagesSettings:"):text.index("  PolicyPrincipalKey:")]
    assert "arn:aws" not in block and not re.search(r"\d{12}", block)
