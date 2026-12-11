#!/usr/bin/env bash
# The Launchpad nginx site — ONE source of truth, sourced (never executed) by
#   infra/ec2/bootstrap-host.sh   first boot: renders /etc/nginx/sites-available/launchpad
#   scripts/host-update.sh        every update: re-renders it, installs + reloads nginx ONLY
#                                 when the rendered file differs from the one nginx runs
# so a rule change here reaches running hosts on their next host-update.
#
#   render_nginx_site  <tls: true|false> <console-port> [dist-root] [backend-port] [media-root]
#                      [coa-entry-origin] [entry-ca-file] [runtime-config-file]
#   refresh_nginx_site <site-path> <dist-root> [run-hook]        (host-update step 12)
#
# Rules (docs/cn/interfaces/deploy.md §8.1 "asset caching", §8.8 "self-hosted media"):
#   /api/, /v1/     → the backend on 127.0.0.1:<backend-port>, unbuffered (SSE), 1 h read timeout
#   /assets/        → Vite's content-hashed chunks: a year of immutable caching, and a hash nginx
#                     no longer has (dist/ was rebuilt under an open tab) answers 404 — never
#                     index.html, which the browser cannot parse as a module script; the console
#                     reloads itself once on that 404 (frontend/src/layout/RouteChunk.tsx)
#   /media/         → the demo-video library's media, served from this host (the build
#                     deploys no media stack).
#                     Static files only, aliased from <media-root>
#                     (/home/ubuntu/launchpad-media — OUTSIDE the git checkout, created by
#                     bootstrap-host.sh, never written by host-update.sh), no directory listing,
#                     explicit MIME types (Ubuntu's mime.types has no text/vtt, which <track>
#                     requires; application/pdf + text/html for the library's workshop manuals,
#                     which the console opens in a new tab — octet-stream would download them),
#                     a year of immutable caching (every path carries its revision:
#                     /media/<section>/<YYYYMMDD-v2>/<slug>.zh-CN.mp4). Byte ranges are
#                     nginx's static-file default (Accept-Ranges: bytes) — nothing here disables
#                     them. No CORS header: the player (<video crossOrigin="anonymous">) fetches
#                     from the console's own origin, so the media URL must use the same host:port
#                     the viewer's address bar shows (docs/video-library.md "Media hosting").
#   everything else → the SPA: the file if it exists, else index.html, Cache-Control: no-cache so
#                     a returning tab revalidates the entry and learns the new chunk names
#
# The data pages (the console's pages for COA's data; frontend/src/coa-shell/README.md,
# docs/cn/interfaces/deploy.md §11.0) — rendered ONLY when a COA entry origin is given (the
# sixth argument; infra/ec2/data-pages.sh keeps it in
# /etc/nginx/launchpad-data-pages/data-pages.env). COA's entry is another address; the console
# forwards — to that ONE origin, and only these paths; nothing in a request chooses where it
# goes. **The browser holds no token COA accepts**: a request carries the console's session
# cookie and nothing else, and before nginx forwards it the back end says whether it may go
# and with which token (`auth_request` → GET /api/coa/authorize, backend
# services/data_pages.py):
#   /runtime-config.json → the file infra/ec2/data-pages.sh generated (no-store)
#   /api/coa/data/<rest> → <entry>/api/<rest>      the RAW request URI, never decoded or
#                          re-encoded: the entry forwards /api/ byte for byte and the pages
#                          send identifiers as one percent-encoded segment (…/http%3A%2F%2F…)
#   /api/coa/agentcore/serve/ (+ …/invocations)
#                        → <entry>/agentcore/serve/…  unbuffered, 15 min read timeout (the
#                          entry's own bound on a silent answer is 780 s)
#   /api/coa/files/<ticket> → <entry>/files/<ticket>, GET / HEAD only: the one-time download
#                          tickets COA's API hands out. Served with
#                          `Content-Security-Policy: default-src 'none'; sandbox` (part of
#                          these files is uploaded by data-domain editors); the entry's
#                          `Content-Disposition: attachment` and `no-store` pass
#   For these three, in this order:
#     1. the session cookie must be there, once, and look like one the console issues
#        (`<base64url>.<64 hex>`) → else 401 (400 when it is sent twice) at once: the back
#        end is not asked, the entry not reached. A value in quotes or with a backslash in
#        it — which the back end would read as the same session — is refused here, so the
#        value nginx counts by in 3 is the value the back end reads;
#     2. the raw URI must start with the prefix and hold no `..` segment in any spelling
#        (`%2e%2e`, `..%2f`, `..\`) → else 400. nginx picks the location by the NORMALIZED
#        path but forwards the raw one; the two must not be able to disagree;
#     3. BEFORE the back end is asked, the only limit is per cookie value:
#        NGINX_COA_SESSION_RATE (bursts of NGINX_COA_SESSION_BURST) → 429 with one readable
#        sentence. Nothing is counted for everybody together here: nginx applies this
#        before it knows who is asking, and a counter that anybody can use up is one that
#        people who are not signed in can take from those who are. A request
#        that fails the session check therefore uses up its own cookie value's allowance
#        and nothing else;
#     4. the back end is asked (a subrequest without the body; it sees the cookie, the
#        method, Origin and Sec-Fetch-Site). 401 / 403 come back as JSON with the back end's
#        code; an answer that cannot be had is 503. On 204 the back end names the token —
#        it becomes the forwarded request's `Authorization`, whatever the client sent in
#        that header is gone — and the ACCOUNT the session belongs to (`X-Coa-User`). The
#        token never travels towards the browser: GET /api/coa/authorize is 404 from
#        outside, the back end answers it only to this subrequest (the marker header is
#        cleared on every client request), and `X-Coa-Authorization` / `X-Coa-User` are
#        hidden on everything the back end answers through /api/;
#     5. AFTER the back end's answer the request moves to an internal location
#        (@coa_forward_…, never reachable from outside) where what is in flight is counted
#        per ACCOUNT — not per cookie, so signing in nine times or spelling a cookie nine
#        ways is still one person: at most NGINX_COA_USER_CONNS requests of
#        one account at a time, of which NGINX_COA_USER_SERVE_CONNS may be question
#        answering (one answer may take 15 minutes) → 429. An account's share is a small
#        fraction of 6. (nginx applies a connection limit once per request, in the first
#        location that names one with a key: none is named before the back end's answer.)
#        Without an account named by the back end nothing is forwarded (503);
#     6. at most NGINX_COA_ENTRY_CONNS connections to the entry for all users together
#        (below the share the entry gives this host, and below what nginx itself can hold
#        open); one more is 503 with Retry-After — counted AFTER authentication, so only
#        signed-in users can fill it, and no single one of them can.
#   /api/coa/<anything else>, /coa/…, /files/…
#                          → 404, nothing forwarded
#   /questions/, /downloads/ → <entry>, GET / HEAD only, no session needed (public files of
#                          COA's site bucket, served with the same sandbox policy). The raw
#                          URI is held to the same rule as above, a request body may be 1k, no
#                          credential is forwarded, and they have their own, small pool of
#                          connections to the entry (NGINX_COA_STATIC_CONNS): an anonymous
#                          flood there cannot take the signed-in users' connections.
#   External MCP clients have no console session and do not come through the console: the
#   MCP endpoint the pages show is the entry's own address.
#   That is every path the pages request at the console's address (checked against
#   frontend/src/coa). Uploads go straight to S3 (presigned).
#
#   Never forwarded to the entry: the console's cookies, and the headers a client could use
#   to pose as something upstream of the entry (X-Forwarded-*, Forwarded, X-Real-IP,
#   X-Coa-*, x-apigw-api-id, X-Amz-Security-Token, X-Amz-Date, X-Amz-Content-Sha256), nor
#   the console's own request marker (X-Launchpad-Data).
#
#   When the entry cannot be reached — it refuses the connection or closes it at once (that
#   is how it sheds load at its connection limits), or its certificate does not check out —
#   nginx's own 502 becomes **503** with `Retry-After` and one readable sentence; no answer
#   within the read timeout is a 504 with one as well. An answer the entry itself gives,
#   whatever its status, passes unchanged.
#
#   Long silent answers. `so_keepalive` on the listening socket makes the kernel probe an
#   idle client connection after 60 s (then every 20 s; 3 lost probes close it): the console's
#   load balancer drops a TCP flow that carries nothing for 350 s, and question answering may
#   be silent for up to 780 s before the first word. The probes reset that timer; they also
#   free the connections of clients that vanished. (The leg to the entry is kept alive from
#   the entry's side.) Idle connections to the entry are closed after 50 s, before the
#   entry's own 60 s, so a request is never written into a connection the entry is closing.
#   The entry's certificate is VERIFIED against the entry CA (<entry-ca-file>, the CA the two
#   products share; the name checked is the entry's host — the entry CA issues certificates
#   whose subject is the address). Never passed back: Set-Cookie (COA must not set cookies on
#   the console's origin) and the entry's own copies of the security headers (the console's
#   are emitted instead, exactly once).
# Security headers. Emitted on EVERY response of EVERY location:
# an nginx `add_header` inside a location REPLACES the whole server-level set, so the block is
# rendered into each location, and `always` keeps the headers on 401 / 404 / 502 too.
#   Content-Security-Policy — enforced, explicit allowlist (every source below was read from the
#   bundle's actual needs, see docs/cn/interfaces/deploy.md §11):
#     default-src 'self'             fallback for any fetch directive not listed
#     base-uri 'self'                no <base> hijack of relative URLs
#     object-src 'none'              no plugin content
#     frame-ancestors 'none'         the console may not be framed (clickjacking; = X-Frame-Options)
#     frame-src 'none'               the console frames nothing (no <iframe> in the SPA / DCV SDK)
#     form-action 'self'             forms submit to the console only
#     script-src 'self' 'wasm-unsafe-eval'
#                                    Vite's hashed chunks; the DCV live view decodes video with
#                                    WebAssembly (no eval / new Function anywhere in that SDK).
#                                    No third-party script host: nothing is loaded from a CDN
#     style-src 'self' 'unsafe-inline'
#                                    Cloudscape / the DCV SDK inject <style> elements and
#                                    style="" attributes
#     font-src 'self' data:          bundled @fontsource files
#     img-src 'self' data: blob: https:
#                                    inline SVG data URIs, screenshots / canvases, video posters
#                                    (https: for the same reason as media-src)
#     media-src 'self' blob: https:  the video library's <video> / <track>. /media/ on this host is
#                                    'self'; https: because a library entry may name another
#                                    https host, a media host the operator runs
#     connect-src 'self' data: https://*.amazonaws.com.cn wss://*.amazonaws.com.cn
#                                    same-origin fetch + SSE; DCV fetches embedded data: WASM
#                                    decoder bytes and opens a presigned wss:// stream on the
#                                    AgentCore endpoint; the data pages PUT / GET presigned S3
#                                    URLs. Both are AWS endpoints of the China partition — the
#                                    only partition this console is deployed in — and nothing
#                                    else is listed: not the identity provider (the browser
#                                    navigates there, it never fetches) and not COA's entry
#                                    (reached through this origin). A page script cannot send
#                                    what it reads to an arbitrary https host
#     worker-src 'self' blob:        DCV decoder workers
#     manifest-src 'self'
#   X-Frame-Options DENY             legacy twin of frame-ancestors for older browsers
#   X-Content-Type-Options nosniff   no MIME sniffing of chunks or member uploads
#   Referrer-Policy strict-origin-when-cross-origin
#                                    CloudWatch / docs deep links learn the origin, never the path
#   Permissions-Policy camera=(), microphone=(), geolocation=(), payment=()
#                                    the console uses none of these; clipboard is deliberately NOT
#                                    restricted (copy buttons)
#   Strict-Transport-Security        TLS site only: max-age one year + includeSubDomains, no preload.
#                                    The backend's own `hsts` middleware (app/main.py) stays for the
#                                    dev proxy; the proxy location hides the upstream copy so every
#                                    response carries exactly one HSTS header (nginx's)
_nginx_security_headers() {   # <tls: true|false> — printed with the location indent
  local tls="$1"
  cat <<HEADERS
    add_header Content-Security-Policy "default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'none'; frame-src 'none'; form-action 'self'; script-src 'self' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; font-src 'self' data:; img-src 'self' data: blob: https:; media-src 'self' blob: https:; connect-src 'self' data: https://*.amazonaws.com.cn wss://*.amazonaws.com.cn; worker-src 'self' blob:; manifest-src 'self'" always;
    add_header X-Frame-Options DENY always;
    add_header X-Content-Type-Options nosniff always;
    add_header Referrer-Policy strict-origin-when-cross-origin always;
    add_header Permissions-Policy "camera=(), microphone=(), geolocation=(), payment=()" always;
HEADERS
  if [ "$tls" = "true" ]; then
    echo '    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;'
  fi
}

# TLS: TLS 1.2 + 1.3 only; under 1.2 just the ECDHE + AEAD suites (forward secrecy, no CBC,
# no static RSA — Mozilla "intermediate" minus CBC; every evergreen browser negotiates 1.3 anyway);
# server order wins. nginx's TLS 1.3 suites are not configurable here and are all AEAD.
NGINX_TLS_CIPHERS='ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384:ECDHE-ECDSA-CHACHA20-POLY1305:ECDHE-RSA-CHACHA20-POLY1305:ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256'

# Where infra/ec2/data-pages.sh keeps what the data pages need (readable by nginx's workers;
# /etc/launchpad is root-only): runtime-config.json and data-pages.env (COA_ENTRY_ORIGIN=…).
NGINX_DATA_PAGES_DIR="${LAUNCHPAD_DATA_PAGES_DIR:-/etc/nginx/launchpad-data-pages}"
NGINX_ENTRY_CA_FILE="${LAUNCHPAD_ENTRY_CA_FILE:-/etc/ssl/launchpad-entry-ca.pem}"

# Limits of the forwarded data-pages paths (see the header). The entry gives this host's
# address 1000 connections; nginx's default worker holds 768 (two per forwarded request).
NGINX_COA_ENTRY_CONNS="${LAUNCHPAD_COA_ENTRY_CONNS:-200}"     # all users, signed in
NGINX_COA_STATIC_CONNS="${LAUNCHPAD_COA_STATIC_CONNS:-32}"    # /questions/, /downloads/
NGINX_COA_USER_CONNS="${LAUNCHPAD_COA_USER_CONNS:-12}"        # one account, in flight
NGINX_COA_USER_SERVE_CONNS="${LAUNCHPAD_COA_USER_SERVE_CONNS:-4}"  # … of them, answers
NGINX_COA_SESSION_RATE="${LAUNCHPAD_COA_SESSION_RATE:-20r/s}"  # one cookie value
NGINX_COA_SESSION_BURST="${LAUNCHPAD_COA_SESSION_BURST:-60}"
# The console's session cookie (backend app/routers/auth.py COOKIE_NAME), as nginx names it,
# and what a value the console issued looks like (`_sign`: base64url payload, `.`, the
# HMAC-SHA256 in hex).
NGINX_SESSION_COOKIE_VAR='$cookie_launchpad_session'
NGINX_SESSION_COOKIE_SHAPE='^[A-Za-z0-9_-]+\.[0-9a-f]{64}$'

# The http-level half of the data pages: the upstreams (one fixed address), the raw-URI maps,
# the limit zones and the refusals' wording.
_nginx_data_pages_http() {   # <entry host:port>
  # a `..` path segment in any spelling, anywhere before the query
  local dotdot='(?:/|%2[fF]|%5[cC]|\\\\)(?:\.|%2[eE]){2}(?:/|%2[fF]|%5[cC]|\\\\|\?|$)'
  cat <<NGINX
# Data pages: what the entry is asked for, taken from the RAW request URI (query included).
# Empty = not forwarded: a path outside the three prefixes, or one with a \`..\` segment.
map \$request_uri \$coa_entry_uri {
  default "";
  "~^[^?]*${dotdot}" "";
  "~^/api/coa/data(?<coa_data_path>/.*)\$" /api\$coa_data_path;
  "~^/api/coa(?<coa_serve_path>/agentcore/serve/.*)\$" \$coa_serve_path;
  "~^/api/coa(?<coa_file_path>/files/.*)\$" \$coa_file_path;
}
# The public files: the raw URI itself, when it starts with the prefix nginx matched on.
map \$request_uri \$coa_static_uri {
  default "";
  "~^[^?]*${dotdot}" "";
  "~^/(?:questions|downloads)/" \$request_uri;
}
upstream coa_entry {
  zone coa_entry 64k;
  server $1 max_conns=${NGINX_COA_ENTRY_CONNS};
  keepalive 16;
  keepalive_timeout 50s;
}
upstream coa_entry_static {
  zone coa_entry_static 64k;
  server $1 max_conns=${NGINX_COA_STATIC_CONNS};
  keepalive 4;
  keepalive_timeout 50s;
}
limit_req_zone ${NGINX_SESSION_COOKIE_VAR} zone=coa_session_rate:10m rate=${NGINX_COA_SESSION_RATE};
# In flight, per account: the key is what the back end answered, never what a client sent.
limit_conn_zone \$coa_user zone=coa_user_conns:10m;
limit_conn_zone \$coa_user zone=coa_user_serve_conns:10m;
# Why the back end refused (its X-Coa-Refusal header; only the codes listed here are ever
# written into an answer) and the sentence a person reads.
map \$coa_refusal \$coa_401_code {
  default "auth.required";
  "auth.sign_in_again" "auth.sign_in_again";
}
map \$coa_401_code \$coa_401_message {
  default "请先登录控制台。 Sign in to the console first.";
  "auth.sign_in_again" "请重新登录后再使用数据页面。 Sign in again to use the data pages.";
}
map \$coa_refusal \$coa_403_code {
  default "data_pages.forbidden";
  "data_pages.no_identity" "data_pages.no_identity";
  "data_pages.cross_site" "data_pages.cross_site";
}
map \$coa_403_code \$coa_403_message {
  default "这个请求被拒绝了。 This request was refused.";
  "data_pages.no_identity" "内置管理员没有身份提供方的账户，不能使用数据页面；请用自己的账户登录。 The built-in administrator has no account at the identity provider and cannot use the data pages; sign in with your own account.";
  "data_pages.cross_site" "这个请求不是从控制台页面发出的。 This request did not come from the console.";
}
map \$coa_refusal \$coa_503_code {
  default "data_pages.unavailable";
  "coa.delegation_misconfigured" "coa.delegation_misconfigured";
  "data_pages.not_supported" "data_pages.not_supported";
}
map \$coa_503_code \$coa_503_message {
  default "暂时无法确认您的登录状态，数据页面不可用，请稍后重试。 Your sign-in cannot be confirmed right now; the data pages are unavailable, please try again in a moment.";
  "data_pages.not_supported" "这个身份提供方不支持数据页面，数据页面不可用。 The data pages are not available with this identity provider.";
  "coa.delegation_misconfigured" "控制台与身份源的配置不一致，数据页面暂不可用，请联系管理员。 The console and the identity provider are configured inconsistently; the data pages are unavailable, tell an administrator.";
}
NGINX
}

# What every forwarded location shares. <entry host:port> <entry host> <ca-file> <headers>
_nginx_data_pages_proxy() {
  cat <<NGINX
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_set_header Host $1;
    proxy_set_header Cookie "";
    proxy_set_header Forwarded "";
    proxy_set_header X-Forwarded-For "";
    proxy_set_header X-Forwarded-Host "";
    proxy_set_header X-Forwarded-Port "";
    proxy_set_header X-Forwarded-Proto "";
    proxy_set_header X-Real-IP "";
    proxy_set_header X-Coa-Authorizer-Context "";
    proxy_set_header X-Coa-User-Authorization "";
    proxy_set_header X-Coa-Authorization "";
    proxy_set_header X-Coa-User "";
    proxy_set_header X-Apigw-Api-Id "";
    proxy_set_header X-Amz-Security-Token "";
    proxy_set_header X-Amz-Date "";
    proxy_set_header X-Amz-Content-Sha256 "";
    proxy_set_header X-Launchpad-Subrequest "";
    proxy_set_header X-Launchpad-Data "";
    proxy_set_header X-Original-Method "";
    proxy_connect_timeout 10s;
    error_page 502 = @coa_entry_unavailable;
    error_page 504 = @coa_entry_timeout;
    proxy_ssl_verify on;
    proxy_ssl_verify_depth 2;
    proxy_ssl_trusted_certificate $3;
    proxy_ssl_name $2;
    proxy_ssl_protocols TLSv1.2 TLSv1.3;
    proxy_ssl_session_reuse on;
    proxy_redirect off;
    proxy_hide_header Set-Cookie;
    proxy_hide_header Strict-Transport-Security;
    proxy_hide_header Content-Security-Policy;
    proxy_hide_header X-Frame-Options;
    proxy_hide_header X-Content-Type-Options;
    proxy_hide_header Referrer-Policy;
    proxy_hide_header Permissions-Policy;
$4
NGINX
}

# What the three session-authorized locations share: everything up to the back end's
# answer. Nothing is forwarded from here — on 204 the request moves on to <forward location>.
# `try_files` runs after the access phase, so never before the back end has answered; its
# first argument names a file that cannot exist (below a path that is not a directory).
_nginx_data_pages_session() {   # <forward location> <body limit> <headers>
  local name="${NGINX_SESSION_COOKIE_VAR#\$cookie_}"
  cat <<NGINX
    if (${NGINX_SESSION_COOKIE_VAR} !~ "${NGINX_SESSION_COOKIE_SHAPE}") { return 401; }
    if (\$http_cookie ~* "(?:^|;)\s*${name}=.*;\s*${name}=") { return 400; }
    if (\$coa_entry_uri = "") { return 400; }
    limit_req zone=coa_session_rate burst=${NGINX_COA_SESSION_BURST} nodelay;
    limit_req_status 429;
    auth_request /_launchpad_coa_authorize;
    auth_request_set \$coa_authorization \$upstream_http_x_coa_authorization;
    auth_request_set \$coa_refusal \$upstream_http_x_coa_refusal;
    auth_request_set \$coa_user \$upstream_http_x_coa_user;
    error_page 401 = @coa_refused_401;
    error_page 403 = @coa_refused_403;
    error_page 429 = @coa_too_many;
    error_page 500 = @coa_authorize_failed;
    client_max_body_size $2;
    root /dev/null;
    try_files /- $1;
$3
NGINX
}

# Where an authorized request is forwarded from (internal: only the three locations above
# send a request here, after the back end's 204).
#   <name> <limits and timeouts, one per line> <proxy block>
_nginx_data_pages_forward() {
  cat <<NGINX
  location $1 {
    if (\$coa_user = "") { return 500; }
    limit_conn coa_user_conns ${NGINX_COA_USER_CONNS};
    limit_conn_status 429;
    error_page 429 = @coa_too_many;
    error_page 500 = @coa_authorize_failed;
$2
    proxy_set_header Authorization \$coa_authorization;
    proxy_pass https://coa_entry\$coa_entry_uri;
$3
  }
NGINX
}

# One refusal answered by nginx itself. <name> <status> <json> <headers> [extra directive]
_nginx_data_pages_answer() {
  cat <<NGINX
  location $1 {
    default_type application/json;
    add_header Cache-Control "no-store" always;
${5:+    $5
}$4
    return $2 '$3';
  }
NGINX
}

# The server-level half.
#   <tls> <entry origin> <ca-file> <runtime-config-file> <headers> <backend-port> <proto-header>
_nginx_data_pages_locations() {
  local tls="$1" origin="$2" ca="$3" runtime_config="$4" headers="$5" backend_port="$6"
  local proto_header="$7"
  local hostport="${origin#https://}" host proxy static_headers static_proxy
  host="${hostport%:*}"
  proxy="$(_nginx_data_pages_proxy "$hostport" "$host" "$ca" "$headers")"
  # files of COA's site bucket and downloads: never a page of the console
  static_headers="$(printf '%s\n' "$headers" | sed -E \
    "s|add_header Content-Security-Policy \"[^\"]*\" always;|add_header Content-Security-Policy \"default-src 'none'; sandbox; frame-ancestors 'none'\" always;|")"
  static_proxy="$(_nginx_data_pages_proxy "$hostport" "$host" "$ca" "$static_headers")"
  cat <<NGINX
  location = /runtime-config.json {
    alias ${runtime_config};
    default_type application/json;
    add_header Cache-Control "no-store";
${headers}
  }
  location = /_launchpad_coa_authorize {
    internal;
    proxy_pass http://127.0.0.1:${backend_port}/api/coa/authorize;
    proxy_http_version 1.1;
    proxy_pass_request_body off;
    proxy_set_header Content-Length "";
    proxy_set_header Host \$host;
    proxy_set_header Forwarded "";
    proxy_set_header X-Forwarded-Host \$host;
    proxy_set_header X-Forwarded-Port \$server_port;
    ${proto_header}
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    proxy_set_header X-Launchpad-Subrequest data-pages;
    proxy_set_header X-Original-Method \$request_method;
    proxy_connect_timeout 5s;
    proxy_read_timeout 30s;
  }
  location = /api/coa/authorize {
    return 404;
  }
  location ^~ /api/coa/data/ {
$(_nginx_data_pages_session @coa_forward_data 10m "$headers")
  }
  location ^~ /api/coa/agentcore/serve/ {
$(_nginx_data_pages_session @coa_forward_serve 10m "$headers")
  }
  location ^~ /api/coa/files/ {
    if (\$request_method !~ ^(GET|HEAD)\$) { return 405; }
$(_nginx_data_pages_session @coa_forward_files 1k "$static_headers")
  }
$(_nginx_data_pages_forward @coa_forward_data "    client_max_body_size 10m;
    proxy_read_timeout 60s;" "$proxy")
$(_nginx_data_pages_forward @coa_forward_serve "    limit_conn coa_user_serve_conns ${NGINX_COA_USER_SERVE_CONNS};
    client_max_body_size 10m;
    proxy_buffering off;
    proxy_read_timeout 900s;" "$proxy")
$(_nginx_data_pages_forward @coa_forward_files "    client_max_body_size 1k;
    proxy_read_timeout 60s;" "$static_proxy")
  location ^~ /api/coa/ {
    return 404;
  }
  location ^~ /coa/ {
    return 404;
  }
  location ^~ /files/ {
    return 404;
  }
  location ^~ /questions/ {
    limit_except GET { deny all; }
    if (\$coa_static_uri = "") { return 400; }
    client_max_body_size 1k;
    proxy_set_header Authorization "";
    proxy_read_timeout 60s;
    proxy_pass https://coa_entry_static\$coa_static_uri;
${static_proxy}
  }
  location ^~ /downloads/ {
    limit_except GET { deny all; }
    if (\$coa_static_uri = "") { return 400; }
    client_max_body_size 1k;
    proxy_set_header Authorization "";
    proxy_read_timeout 60s;
    proxy_pass https://coa_entry_static\$coa_static_uri;
${static_proxy}
  }
$(_nginx_data_pages_answer @coa_refused_401 401 '{"code": "$coa_401_code", "message": "$coa_401_message"}' "$headers")
$(_nginx_data_pages_answer @coa_refused_403 403 '{"code": "$coa_403_code", "message": "$coa_403_message"}' "$headers")
$(_nginx_data_pages_answer @coa_authorize_failed 503 '{"code": "$coa_503_code", "message": "$coa_503_message"}' "$headers" 'add_header Retry-After 5 always;')
$(_nginx_data_pages_answer @coa_too_many 429 '{"code": "data_pages.too_many_requests", "message": "请求过于频繁，请稍后重试。 Too many requests; please try again in a moment."}' "$headers" 'add_header Retry-After 1 always;')
$(_nginx_data_pages_answer @coa_entry_unavailable 503 '{"code": "DataServiceUnavailable", "message": "暂时连不上数据服务，请稍后重试。 The data service cannot be reached right now; please try again in a moment."}' "$headers" 'add_header Retry-After 5 always;')
$(_nginx_data_pages_answer @coa_entry_timeout 504 '{"code": "DataServiceTimeout", "message": "数据服务没有在时限内应答，请稍后重试。 The data service did not answer in time; please try again."}' "$headers")
NGINX
}

# An origin this file will forward to: https, a host name or address, an optional port, and
# nothing else (no path, no user info, nothing that could end the directive it is rendered into).
nginx_coa_entry_origin_ok() {
  [[ "$1" =~ ^https://[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?$ ]]
}

# TCP keepalive on client connections: first probe after 60 s idle, then every 20 s, the
# connection is closed after 3 unanswered ones. Well inside the 350 s after which the
# console's load balancer drops a silent TCP flow.
NGINX_SO_KEEPALIVE="60s:20s:3"

render_nginx_site() {
  local tls="${1:?render_nginx_site <tls: true|false> <console-port> [dist-root] [backend-port] [media-root] [coa-entry-origin] [entry-ca-file] [runtime-config-file]}"
  local port="${2:?render_nginx_site: console port missing}"
  local dist_root="${3:-/home/ubuntu/launchpad/frontend/dist}" backend_port="${4:-8000}"
  local media_root="${5:-/home/ubuntu/launchpad-media}"
  local coa_entry="${6:-}" entry_ca="${7:-$NGINX_ENTRY_CA_FILE}"
  local runtime_config="${8:-$NGINX_DATA_PAGES_DIR/runtime-config.json}"
  local listen_block proto_header headers data_pages_http="" data_pages=""
  if [ -n "$coa_entry" ]; then
    if ! nginx_coa_entry_origin_ok "$coa_entry"; then
      echo "render_nginx_site: '$coa_entry' is not an https origin (https://host[:port])" >&2
      return 2
    fi
    [[ "$coa_entry" == *:*:* ]] || coa_entry="$coa_entry:443"
  fi
  if [ "$tls" = "true" ]; then
    listen_block="listen ${port} ssl default_server so_keepalive=${NGINX_SO_KEEPALIVE};
    ssl_certificate /etc/nginx/launchpad-tls/cert.pem;
    ssl_certificate_key /etc/nginx/launchpad-tls/key.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_ciphers ${NGINX_TLS_CIPHERS};
    ssl_prefer_server_ciphers on;"
    proto_header='proxy_set_header X-Forwarded-Proto https;
    proxy_hide_header Strict-Transport-Security;'
  else
    listen_block="listen ${port} default_server so_keepalive=${NGINX_SO_KEEPALIVE};"
    proto_header='proxy_set_header X-Forwarded-Proto http;
    proxy_hide_header Strict-Transport-Security;'
  fi
  headers="$(_nginx_security_headers "$tls")"
  if [ -n "$coa_entry" ]; then
    data_pages_http="$(_nginx_data_pages_http "${coa_entry#https://}")
"
    data_pages="$(_nginx_data_pages_locations "$tls" "$coa_entry" "$entry_ca" "$runtime_config" "$headers" "$backend_port" "$proto_header")
"
  fi
  cat <<NGINX
${data_pages_http}server {
  $listen_block
  server_tokens off;
  client_max_body_size 64m;
  # The chat channel's process (docs/cn/interfaces/deploy.md §16) calls the back end on
  # loopback, never through this entrance: its routes are not served here ...
  location ^~ /v1/channel/ {
${headers}
    return 404;
  }
${data_pages}  location ~ ^/(api|v1)/ {
    proxy_pass http://127.0.0.1:${backend_port};
    proxy_http_version 1.1;
    proxy_buffering off;
    proxy_read_timeout 3600s;
    proxy_set_header Host \$host;
    proxy_set_header Forwarded "";
    proxy_set_header X-Forwarded-Host \$host;
    proxy_set_header X-Forwarded-Port \$server_port;
    $proto_header
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    proxy_set_header X-Launchpad-Subrequest "";
    proxy_set_header X-Original-Method "";
    # ... and its two headers never pass: a channel key counts only from the host itself
    proxy_set_header X-Launchpad-Channel "";
    proxy_set_header X-Launchpad-Channel-Subject "";
    proxy_hide_header X-Coa-Authorization;
    proxy_hide_header X-Coa-Refusal;
    proxy_hide_header X-Coa-User;
${headers}
  }
  location /assets/ {
    root ${dist_root};
    try_files \$uri =404;
    add_header Cache-Control "public, max-age=31536000, immutable";
${headers}
  }
  location /media/ {
    alias ${media_root%/}/;
    autoindex off;
    types {
      video/mp4 mp4;
      video/webm webm;
      text/vtt vtt;
      image/jpeg jpg jpeg;
      application/pdf pdf;
      text/html html htm;
    }
    default_type application/octet-stream;
    charset utf-8;
    add_header Cache-Control "public, max-age=31536000, immutable";
${headers}
  }
  location / {
    root ${dist_root};
    try_files \$uri /index.html;
    add_header Cache-Control "no-cache";
${headers}
  }
}
NGINX
}

# refresh_nginx_site <site-path> <dist-root> [run-hook]
#   The update-time half (scripts/host-update.sh step 12): re-render <site-path> for this
#   checkout's <dist-root> and install + `nginx -t` + `systemctl reload nginx` ONLY when the
#   rendering differs from the file nginx runs. TLS and the console port are read from the
#   live site's `listen` line; the backend port is 8000 (what the systemd unit binds). The
#   COA entry origin of the data pages is read from <data-pages-dir>/data-pages.env (written
#   by infra/ec2/data-pages.sh; no file, no data-page locations).
#   Every root-run command (install / nginx -t / systemctl) goes through <run-hook>
#   (default: execute it), so a dry run passes a hook that prints the plan and writes
#   nothing. The function NEVER fails its caller — every outcome returns 0 — because the
#   backend restart that follows must still run: an aborted step 12 would leave the OLD backend
#   serving the NEW dist. Outcomes:
#     no site file                      → "skipped — … (not an nginx host)"
#     no `listen <port>` line           → WARNING, site left untouched
#     rendering == live site            → "unchanged — nginx not reloaded" (nginx untouched)
#     differs, `nginx -t` already fails → WARNING "already failing before our change", skipped
#     differs, `nginx -t` passes after  → <site>.prev kept, rendering installed, nginx reloaded
#     differs, `nginx -t` fails after   → <site>.prev restored, WARNING, nginx NOT reloaded
#     an install itself fails           → WARNING, nginx NOT reloaded (a failed RESTORE gets its
#       (read-only /etc, ENOSPC …)        own WARNING: the rejected rendering is still on disk)
#   Every install is guarded for the same reason — under the caller's `set -e` a bare failing
#   `install` would end the script before the restart.
_nginx_site_exec() { "$@"; }
refresh_nginx_site() {
  local site="${1:?refresh_nginx_site <site-path> <dist-root> [run-hook]}"
  local dist_root="${2:?refresh_nginx_site: dist root missing}"
  local run="${3:-_nginx_site_exec}"
  if [ ! -f "$site" ]; then
    echo "  skipped — $site does not exist (not an nginx host)"; return 0
  fi
  local listen_line port tls=false rendered
  listen_line="$(grep -m1 -E '^[[:space:]]*listen[[:space:]]+[0-9]+' "$site" || true)"
  port="$(printf '%s' "$listen_line" | sed -nE 's/^[[:space:]]*listen[[:space:]]+([0-9]+).*/\1/p')"
  if [ -z "$port" ]; then
    echo "  WARNING: $site has no recognisable 'listen <port>' line — left untouched" >&2
    return 0
  fi
  case " $listen_line " in *" ssl "*) tls=true ;; esac
  local coa_entry=""
  if [ -r "$NGINX_DATA_PAGES_DIR/data-pages.env" ]; then
    coa_entry="$(grep -m1 -E '^COA_ENTRY_ORIGIN=' "$NGINX_DATA_PAGES_DIR/data-pages.env" | cut -d= -f2- || true)"
  fi
  rendered="$(mktemp)"
  if ! render_nginx_site "$tls" "$port" "$dist_root" 8000 "" "$coa_entry" >"$rendered"; then
    echo "  WARNING: $NGINX_DATA_PAGES_DIR/data-pages.env does not name a usable COA entry" \
         "origin — site left untouched" >&2
    rm -f "$rendered"
    return 0
  fi
  echo "  rendered for tls=$tls port=$port dist=$dist_root${coa_entry:+ data pages → $coa_entry}"
  if cmp -s "$rendered" "$site"; then
    echo "  unchanged — nginx not reloaded"
    rm -f "$rendered"
    return 0
  fi
  echo "  site differs from the rendered template:"
  diff -u "$site" "$rendered" | sed 's/^/    /' || true
  # A config that already fails is not ours to fix — and must not be blamed on the rendering.
  echo "  checking the CURRENT nginx config before touching the site:"
  if ! "$run" nginx -t; then
    echo "  WARNING: nginx config already failing before our change — site refresh skipped" >&2
    rm -f "$rendered"
    return 0
  fi
  echo "  installing the rendered site and reloading nginx:"
  if ! "$run" install -m 0644 "$site" "$site.prev" ||
     ! "$run" install -m 0644 "$rendered" "$site"; then
    echo "  WARNING: could not write $site — nginx not reloaded" >&2
    rm -f "$rendered"
    return 0
  fi
  rm -f "$rendered"
  if "$run" nginx -t; then
    # nginx -t only checks the config: a stopped nginx passes it and fails the reload. Warn and
    # continue — the site on disk is valid, the service restart that follows still runs.
    "$run" systemctl reload nginx \
      || echo "  WARNING: nginx reload failed (is nginx running?) — $site is installed and valid;" \
              "reload or start nginx by hand" >&2
  elif "$run" install -m 0644 "$site.prev" "$site"; then
    echo "  WARNING: the rendered nginx site failed nginx -t — restored $site from $site.prev" \
         "(nginx not reloaded; the service restart still runs)" >&2
  else
    echo "  WARNING: restore of $site from $site.prev FAILED — $site may be invalid;" \
         "fix before the next nginx reload" >&2
  fi
  return 0
}
