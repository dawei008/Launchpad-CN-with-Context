"""The page at the entry's root: one paragraph that says where the product's pages are.

The entry serves the identity provider's sign-in pages, the API behind the console's data pages, the endpoint
of external MCP clients and a few public files. It has no web application of its own: the pages are part of the
Launchpad console. A person who opens this address in a browser is told so, and nothing else is offered there.

The page is part of the image: it does not come from the site bucket, so it is there before anything was
published and cannot be replaced by an upload. It names no address of the console: the entry is deployed before
the console and does not know where the console is.

Only the page and its policy are here, with nothing imported beyond the standard library, so that a tool
that wants to know what the entry's root looks like can read it (``static.py`` serves it).
"""

from __future__ import annotations

import base64
import hashlib

_STYLE = (
    "body{margin:0;min-height:100vh;display:grid;place-items:center;"
    'font-family:system-ui,"PingFang SC","Microsoft YaHei",sans-serif;color:#1d2129;background:#f4f6fa}'
    "main{max-width:34rem;padding:2rem;line-height:1.7}"
    "h1{font-size:1.25rem;margin:0 0 .75rem}"
    "p{margin:0 0 .5rem;color:#4e5969}"
)

NOTICE_HTML = (
    '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width,initial-scale=1">'
    '<meta name="robots" content="noindex">'
    "<title>数据服务入口</title>"
    f"<style>{_STYLE}</style></head><body><main>"
    "<h1>这里是数据服务的入口，没有网页界面</h1>"
    "<p>数据域、数据源、本体、指标和演练场都在 Launchpad 控制台的“数据语义”里，请从控制台进入。</p>"
    "<p>这个地址只提供登录、数据接口、MCP 接入和少量公开文件的下载。</p>"
    '<p lang="en">This address is the entry of the data service and has no web pages. '
    "Please use the Launchpad console.</p>"
    "</main></body></html>"
)

# Nothing may load or run on the page: the one style block is admitted by its hash.
_STYLE_HASH = base64.b64encode(hashlib.sha256(_STYLE.encode()).digest()).decode()
NOTICE_CSP = (
    f"default-src 'none'; style-src 'sha256-{_STYLE_HASH}'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
)
