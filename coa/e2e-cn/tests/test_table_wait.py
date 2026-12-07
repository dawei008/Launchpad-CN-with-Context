"""Simulated-page tests for the list reads of lib/ui.py (no deployment, no AWS).

    python3 -m pytest e2e-cn/tests -q      (system interpreter: needs playwright with chromium)

A local HTTP server plays the console. As on the China build, a page and the API route
that feeds it end the same way (page ``/namespaces/<ns>/sources``, request
``/api/namespaces/<ns>/sources``), so a wait that takes the page's own document for the
API answer is caught here. Each scenario is set by the query string:

    api=<ms>        how long the API takes to answer
    render=<ms>     how long the grid shows its "-" placeholder row after the answer arrived
    n=<k>           how many rows the API returns
    fail=1          the API answers 500 and the page shows a one-cell error row
    deny=1          the API answers 403
    noapi=1         the page gets its data from a route the scripts do not know
    emptystyle=dash an empty list is rendered as a bare "-" row instead of a message
    stale=1         a row of old data and a "Loading" row are shown until the rows render
    partial=<ms>    one row is rendered first, the rest <ms> later
    names=plain     table rows carry bare names, not `<database>.<table>` ids
    shape=errors    the answer carries another array before the list
    docfail=1       the page's own document answers 503 (no script runs)
    htmlapi=1       the API route answers 200 with an HTML page (a fallback page, not data)
    abortfirst=1    the page makes the list request twice and cancels the first after its headers
    slowbody=<ms>   the API sends its headers at once and the body <ms> later
    shape=noarray   the answer is an object without any array
    twice=<ms>      the list page asks a second time <ms> after the first answer; a1= and a2=
                    (rows | empty | deny | fail) say what the first and the second call get;
                    abort2=1 cancels the second call after its headers (its body comes late)

tests/run_mutations.py applies a list of mutations to this code and requires
every one of them to make a test here fail.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib import ui

NS = "11111111-1111-1111-1111-111111111111"
SID = "22222222-2222-2222-2222-222222222222"
TABLES = ["db.customers", "db.orders", "db.products"]

COMMON_JS = """
const q = new URLSearchParams(location.search), b = document.getElementById('b');
const one = (t) => '<tr><td colspan=2>' + t + '</td></tr>';
const url = (path) => q.get('noapi') ? '/api/other' + location.search : '/api' + path + location.search;
const api = (path) => {
  if (q.get('abortfirst')) {                    // headers arrive, then the request is cancelled
    const c = new AbortController();
    fetch(url(path), {signal: c.signal}).catch(() => {});
    setTimeout(() => c.abort(), 300);
    return new Promise(r => setTimeout(r, 400)).then(() => fetch(url(path)))
      .then(r => r.ok ? r.json() : Promise.reject(r.status));
  }
  return fetch(url(path)).then(r => r.ok ? r.json() : Promise.reject(r.status));
};
"""

DETAIL = (
    """<main><button>Back to sources</button>
<dl id=summary><dt>Tables discovered</dt><dd>%(discovered)s</dd></dl>
<div role=tablist><button role=tab id=tab>Tables (0)</button></div>
<table aria-label="Tables"><thead><tr><th>Table</th><th>Database</th></tr></thead><tbody id=b></tbody></table></main>
<script>"""
    + COMMON_JS
    + """
const row = (t) => '<tr><td><button>' + t + '</button></td><td>db</td></tr>';
const tab = (n) => { document.getElementById('tab').textContent = 'Tables (' + n + ')'; };
if (q.get('nosummary')) document.getElementById('summary').remove();
b.innerHTML = (q.get('stale') ? row('db.old') : '') + one('Loading tables');
api('/namespaces/%(ns)s/sources/%(sid)s/tables').then(d => {
  const tables = d.items;
  if (q.get('stale')) {
    setTimeout(() => { tab(tables.length); b.innerHTML = tables.map(row).join(''); }, Number(q.get('render') || 0));
    return;
  }
  if (q.get('partial')) {                       // first row at once, the rest later
    tab(tables.length);
    b.innerHTML = row(tables[0]);
    setTimeout(() => { b.innerHTML = tables.map(row).join(''); }, Number(q.get('partial')));
    return;
  }
  b.innerHTML = one('-');                        // answer is in, rows not rendered yet
  setTimeout(() => {
    tab(tables.length);
    b.innerHTML = tables.length ? tables.map(row).join('')
      : (q.get('emptystyle') === 'dash' ? one('-') : one('<b>No tables discovered.</b>'));
  }, Number(q.get('render') || 0));
}).catch(() => { b.innerHTML = one('Failed to load tables. Try again.'); });
</script>"""
)

LIST = (
    """<main><h1>Sources</h1>
<table aria-label="Sources"><thead><tr><th>Name</th><th>Status</th></tr></thead><tbody id=b></tbody></table></main>
<script>"""
    + COMMON_JS
    + """
const render = (d) => {
  b.innerHTML = one('-');
  setTimeout(() => {
    b.innerHTML = d.items.length
      ? d.items.map(s => '<tr><td><a href="/namespaces/%(ns)s/sources/' + s + '">src</a></td>'
                         + '<td>Approved</td></tr>').join('')
      : one('<b>No sources</b>');
  }, Number(q.get('render') || 0));
};
const failed = () => { b.innerHTML = one('Failed to load sources. Try again.'); };
b.innerHTML = one('Loading sources');
if (q.get('twice')) {                           // the same list asked twice, answered two ways
  const call = (n, signal) => fetch('/api/namespaces/%(ns)s/sources' + location.search + '&call=' + n, {signal})
    .then(r => r.ok ? r.json() : Promise.reject(r.status));
  call(1).then(render).catch(failed).then(() => setTimeout(() => {
    const c = new AbortController();
    call(2, c.signal).then(render).catch(failed);
    if (q.get('abort2')) setTimeout(() => c.abort(), 300);
  }, Number(q.get('twice'))));
} else {
  api('/namespaces/%(ns)s/sources').then(render).catch(failed);
}
</script>"""
)

PROPOSALS = (
    """<main><button>Start induction</button><div role=tablist><button role=tab>Proposals</button></div>
<h2 id=h>Proposals (0)</h2><button id=next disabled>Next page</button>
<table aria-label="Proposals"><thead><tr><th>Proposal ID</th><th>Status</th></tr></thead><tbody id=b></tbody></table>
</main><script>"""
    + COMMON_JS
    + """
b.innerHTML = one('Loading proposals');
api('/namespaces/%(ns)s/proposals').then(d => {
  const shown = d.proposals.slice(0, Number(q.get('page') || 20));
  document.getElementById('h').textContent = 'Proposals (' + d.proposals.length + ')';
  if (shown.length < d.proposals.length && !q.get('nonext')) document.getElementById('next').disabled = false;
  b.innerHTML = shown.length
    ? shown.map(p => '<tr><td><a href="/namespaces/%(ns)s/ontology/proposals/' + p + '">' + p + '</a></td>'
                     + '<td>Accepted</td></tr>').join('')
    : one('No proposals yet.');
});
</script>"""
)


class Console(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        u = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        n = int(q.get("n", 3))
        if u.path.startswith("/api/"):
            time.sleep(float(q.get("api", 0)) / 1000)
            # The unknown route serves whatever list the calling page shows.
            kind = urlsplit(self.headers.get("Referer", "")).path if u.path == "/api/other" else u.path
            kind = kind + "/tables" if kind.endswith(f"/sources/{SID}") else kind
            kind = kind.replace("/ontology", "/proposals")
            scripted = q.get("a" + q.get("call", ""))  # what this call of a twice-asked list gets
            if scripted in ("rows", "empty"):
                late = 1.5 if q.get("abort2") and q.get("call") == "2" else 0.0
                rows = [SID] if scripted == "rows" else []
                self._send(200, "application/json", json.dumps({"items": rows}).encode(), body_delay=late)
            elif scripted in ("deny", "fail"):
                code = 403 if scripted == "deny" else 500
                late = 1.5 if q.get("abort2") and q.get("call") == "2" else 0.0
                self._send(code, "application/json", b'{"message":"refused or failed"}', body_delay=late)
            elif q.get("htmlapi"):
                self._send(200, "text/html", b"<html><body>fallback page</body></html>")
            elif q.get("fail"):
                self._send(500, "application/json", b'{"message":"Internal server error"}')
            elif q.get("deny"):
                self._send(403, "application/json", b'{"message":"Forbidden"}')
            elif kind.endswith("/tables"):
                names = [t.split(".")[1] for t in TABLES] if q.get("names") == "plain" else TABLES
                body = {"items": names[:n]}
                if q.get("shape") == "errors":
                    body = {"errors": [], "items": names[:n], "skippedAssets": 0}
                self._send(200, "application/json", json.dumps(body).encode())
            elif kind.endswith("/proposals"):
                self._send(200, "application/json", json.dumps({"proposals": [f"p{i}" for i in range(n)]}).encode())
            elif q.get("shape") == "noarray":
                self._send(200, "application/json", json.dumps({"count": 1, "note": "no list here"}).encode())
            else:
                self._send(
                    200,
                    "application/json",
                    json.dumps({"items": [SID][: min(n, 1)]}).encode(),
                    body_delay=float(q.get("slowbody", 0)) / 1000,
                )
        elif q.get("docfail"):
            self._send(503, "text/html", b"<html><body>Service unavailable</body></html>")
        elif u.path.endswith(f"/sources/{SID}"):
            self._send(200, "text/html", (DETAIL % {"ns": NS, "sid": SID, "discovered": q.get("n", "3")}).encode())
        elif u.path.endswith("/ontology"):
            self._send(200, "text/html", (PROPOSALS % {"ns": NS}).encode())
        else:
            self._send(200, "text/html", (LIST % {"ns": NS}).encode())

    def _send(self, code, ctype, body, body_delay=0.0):
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.flush()
        if body_delay:
            time.sleep(body_delay)
        with contextlib.suppress(OSError):  # the client may have cancelled the request
            self.wfile.write(body)


@pytest.fixture(scope="module")
def base():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Console)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture(autouse=True)
def _clean_records():
    ui.drain_list_reads()
    yield


def _page(browser, base, query: str = ""):
    """A page whose navigations carry the scenario's query string."""
    page = browser.new_context(base_url=base).new_page()
    if query:
        goto = page.goto
        page.goto = lambda url, **kw: goto(url + ("&" if "?" in url else "?") + query, **kw)
    return page


def _sources(browser, base, query: str = "") -> ui.Sources:
    return ui.Sources(_page(browser, base, query), NS)


DETAIL_URL = f"/namespaces/{NS}/sources/{SID}"
LIST_URL = f"/namespaces/{NS}/sources"
TABLES_RE = rf"/sources/{SID}/tables/?$"
SOURCES_RE = rf"/namespaces/{NS}/sources/?$"


def _grid(page):
    return page.get_by_role("table", name="Tables")


# ------------------------------------------------------------------ goto_listing
def test_listing_is_the_api_answer_not_the_page_with_the_same_path(browser, base):
    """The list page's own address matches the pattern; only the fetch may be taken."""
    page = _page(browser, base, "api=2000")
    t0 = time.time()
    listing = ui.goto_listing(page, LIST_URL, SOURCES_RE, "source list", items_key="items")
    assert listing["seen"] and listing["status"] == 200 and listing["items"] == 1
    assert listing["path"].startswith("/api/")
    assert time.time() - t0 >= 2  # it waited for the API, not for the document (0.02 s)


def test_a_failing_document_is_not_a_failed_list_request(browser, base):
    """The page itself answers 503 at an address that matches the pattern. That is not the
    API's answer: no API response was seen (the navigation's own status is not this read's)."""
    listing = ui.goto_listing(_page(browser, base, "docfail=1"), LIST_URL, SOURCES_RE, "source list", timeout=3000)
    assert listing["seen"] is False


def test_an_html_answer_on_the_api_route_is_not_a_list_answer(browser, base):
    """The API route answers 200 with a fallback HTML page: not data, so not "seen"."""
    listing = ui.goto_listing(_page(browser, base, "htmlapi=1"), LIST_URL, SOURCES_RE, "source list", timeout=3000)
    assert listing["seen"] is False and listing["items"] is None


def test_count_is_read_from_the_repeated_request_when_the_first_was_cancelled(browser, base):
    """A read must not end with `status 200, items: None` for a list whose answer has a
    countable array. One way to get there: the page cancels its first request after the headers
    (no body to read) and repeats it. The count must come from the request that completed."""
    page = _page(browser, base, "abortfirst=1&slowbody=1500")
    listing = ui.goto_listing(page, LIST_URL, SOURCES_RE, "source list", items_key="items")
    assert listing["seen"] and listing["status"] == 200 and listing["items"] == 1
    assert listing["items_unknown_because"] is None


def test_an_unknown_count_says_why(browser, base):
    page = _page(browser, base, "shape=noarray")
    listing = ui.goto_listing(page, LIST_URL, SOURCES_RE, "source list", items_key="items")
    assert listing["items"] is None and "has no array" in listing["items_unknown_because"]
    assert "has no array" in ui.drain_list_reads()[-1]["items_unknown_because"]


# ---- a list asked more than once: every answer is kept, the last one decides
def _statuses(listing):
    return [(a["status"], a["items"]) for a in listing["answers"]]


def test_rows_then_a_refusal_is_not_a_clean_refusal(browser, base):
    """200 with rows, then 403 half a second later. The last answer decides, not the first
    (200, 1 row); as a refusal it must not count either: there was data."""
    listing = ui.goto_listing(_page(browser, base, "twice=500&a1=rows&a2=deny"), LIST_URL, SOURCES_RE, refusal_ok=True)
    assert _statuses(listing) == [(200, 1), (403, None)]
    assert listing["status"] == 403 and listing["data_answer"] is True
    assert listing["answers"][0]["at"] < listing["answers"][1]["at"]
    with pytest.raises(RuntimeError, match="HTTP 403"):
        ui.goto_listing(_page(browser, base, "twice=500&a1=rows&a2=deny"), LIST_URL, SOURCES_RE)


def test_a_clean_refusal_has_no_data_answer(browser, base):
    listing = ui.goto_listing(_page(browser, base, "twice=300&a1=deny&a2=deny"), LIST_URL, SOURCES_RE, refusal_ok=True)
    assert _statuses(listing) == [(403, None), (403, None)]
    assert listing["status"] == 403 and listing["data_answer"] is False


def test_a_refused_first_answer_followed_by_a_successful_retry_does_not_raise(browser, base):
    """403, then the same request answered with a row: the last answer decides."""
    listing = ui.goto_listing(
        _page(browser, base, "twice=300&a1=deny&a2=rows"), LIST_URL, SOURCES_RE, items_key="items"
    )
    assert _statuses(listing) == [(403, None), (200, 1)]
    assert listing["status"] == 200 and listing["items"] == 1 and listing["data_answer"] is True


def test_empty_then_rows_within_the_settle_window_is_not_empty(browser, base):
    """200 with an empty list, then the same request answered with a row: the last answer
    decides, so the list is not reported as empty and the source is found."""
    page = _page(browser, base, "twice=600&a1=empty&a2=rows")
    listing = ui.goto_listing(page, LIST_URL, SOURCES_RE, items_key="items")
    assert _statuses(listing) == [(200, 0), (200, 1)] and listing["items"] == 1
    assert "Approved" in _sources(browser, base, "twice=600&a1=empty&a2=rows").status_text(SID)


def test_rows_then_empty_is_empty(browser, base):
    listing = ui.goto_listing(
        _page(browser, base, "twice=600&a1=rows&a2=empty"), LIST_URL, SOURCES_RE, items_key="items"
    )
    assert _statuses(listing) == [(200, 1), (200, 0)] and listing["items"] == 0
    assert listing["data_answer"] is True  # there was data on the way: not a clean "never anything"


def test_every_answer_is_in_the_recorded_list_read(browser, base):
    ui.goto_listing(_page(browser, base, "twice=400&a1=empty&a2=rows"), LIST_URL, SOURCES_RE, "source list")
    record = ui.drain_list_reads()[-1]
    assert [(a["status"], a["items"], a["path"].startswith("/api/")) for a in record["answers"]] == [
        (200, 0, True),
        (200, 1, True),
    ]
    assert all(isinstance(a["at"], float) for a in record["answers"])
    assert record["status"] == 200 and record["items"] == 1


def test_unreadable_last_answer_falls_back_to_the_earlier_readable_one(browser, base):
    """The second call is cancelled after its headers: it has a status and no body. The count
    then comes from the earlier answer that could be read, and both answers are on record."""
    page = _page(browser, base, "twice=300&a1=rows&a2=rows&abort2=1")
    listing = ui.goto_listing(page, LIST_URL, SOURCES_RE, items_key="items")
    assert [a["status"] for a in listing["answers"]] == [200, 200]
    assert listing["answers"][1]["items"] is None and "could not be read" in listing["answers"][1]["unknown_because"]
    assert listing["items"] == 1 and listing["items_unknown_because"] is None


def test_an_error_answer_counts_by_its_status_even_without_a_body(browser, base):
    """A 403 whose body never arrives (cancelled) is still a 403 and still the last answer."""
    page = _page(browser, base, "twice=300&a1=rows&a2=deny&abort2=1")
    listing = ui.goto_listing(page, LIST_URL, SOURCES_RE, refusal_ok=True)
    assert [a["status"] for a in listing["answers"]] == [200, 403]
    assert listing["status"] == 403 and listing["data_answer"] is True


def test_the_response_listener_is_removed(browser, base):
    """After the read, later answers of the page must not reach this read any more."""
    page = _page(browser, base, "twice=300&a1=rows&a2=rows")
    removed = []
    remove = page.remove_listener
    page.remove_listener = lambda event, handler: (removed.append(event), remove(event, handler))[1]
    listing = ui.goto_listing(page, LIST_URL, SOURCES_RE, items_key="items")
    assert removed == ["response"]
    seen = len(listing["answers"])
    page.evaluate(f"fetch('/api/namespaces/{NS}/sources?a1=rows&call=1').then(r => r.json())")
    page.wait_for_timeout(500)
    assert len(listing["answers"]) == seen and len(ui.drain_list_reads()[-1]["answers"]) == seen


def test_no_api_request_is_an_explicit_recorded_state(browser, base):
    page = _page(browser, base, "noapi=1")
    listing = ui.goto_listing(page, LIST_URL, SOURCES_RE, "source list", timeout=3000)
    assert (listing["seen"], listing["status"], listing["items"], listing["answers"]) == (False, None, None, [])
    assert listing["data_answer"] is False
    assert ui.drain_list_reads() == [
        {
            "what": "source list",
            "api_response_seen": False,
            "status": None,
            "items": None,
            "path": SOURCES_RE,
            "answers": [],
        }
    ]


def test_failed_list_request_raises_on_a_page_whose_address_matches(browser, base):
    """The API answers 500 and the page shows a one-cell error row."""
    with pytest.raises(RuntimeError, match="HTTP 500"):
        _sources(browser, base, "fail=1").status_text(SID)


def test_refused_list_request_is_an_answer_only_when_asked_for(browser, base):
    page = _page(browser, base, "deny=1")
    listing = ui.goto_listing(page, LIST_URL, SOURCES_RE, refusal_ok=True)
    assert listing["seen"] and listing["status"] == 403 and listing["items"] is None
    with pytest.raises(RuntimeError, match="HTTP 403"):
        ui.goto_listing(_page(browser, base, "deny=1"), LIST_URL, SOURCES_RE)


def test_items_are_counted_from_the_named_array_or_not_at_all(browser, base):
    """Another array before the list must not be read as 'zero items'."""
    named = ui.goto_listing(_page(browser, base, "shape=errors"), DETAIL_URL, TABLES_RE, items_key="items")
    assert named["items"] == 3
    unnamed = ui.goto_listing(_page(browser, base, "shape=errors"), DETAIL_URL, TABLES_RE)
    assert unnamed["items"] is None


# ------------------------------------------------------------------ wait_table_loaded
def test_the_wait_does_not_return_on_a_placeholder_row(browser, base):
    """Answer in, grid shows '-' for 4 s (longer than the list read's settle window, so the
    wait starts while the placeholder is still there), then three rows — judged on
    wait_table_loaded alone.

    A simpler rule (one body row, no 'Loading', twice half a second apart) returns on the
    '-' row; then no data row is there when the wait returns.
    """
    page = _page(browser, base, "render=4000")
    listing = ui.goto_listing(page, DETAIL_URL, TABLES_RE, items_key="items")
    ui.wait_table_loaded(page, _grid(page), listing=listing)
    assert ui._body_rows(_grid(page))[0] == 3


def test_request_count_keeps_waiting_past_the_longest_timer(browser, base):
    """Source list, API says one item, '-' row for 12 s (longer than any timer), then the row.

    Without the request's count the source reads as absent ("") after 3 or 10 s.
    """
    src = _sources(browser, base, "render=12000")
    assert "Approved" in src.status_text(SID)


def test_page_count_keeps_waiting_when_no_request_was_seen(browser, base):
    """No awaited answer; the count shown elsewhere on the page says 3; '-' row for 12 s."""
    page = _page(browser, base, "noapi=1&render=12000")
    listing = ui.goto_listing(page, DETAIL_URL, TABLES_RE, timeout=1000)
    assert not listing["seen"]
    rows = _grid(page).get_by_role("button", name="db.orders")
    found = ui.wait_table_loaded(page, _grid(page), wanted=rows, listing=listing, expected=lambda: 3, timeout=30_000)
    assert found is True


def test_rows_announced_but_never_rendered_is_an_error_not_empty(browser, base):
    """The answer had three items, the grid stays on '-' beyond the 10 s timer: an error."""
    page = _page(browser, base, "render=600000&nosummary=1")
    listing = ui.goto_listing(page, DETAIL_URL, TABLES_RE, items_key="items")
    assert listing["items"] == 3
    t0 = time.time()
    with pytest.raises(RuntimeError, match="did not finish loading"):
        ui.wait_table_loaded(page, _grid(page), timeout=14_000, listing=listing)
    assert time.time() - t0 >= 13  # it did not conclude "empty" at 3 s or 10 s


def test_data_rows_are_not_read_while_a_loading_row_is_shown(browser, base):
    """Old data plus a "Loading" row for 5 s (past the list read's settle window), then the real rows."""
    page = _page(browser, base, "stale=1&render=5000")
    listing = ui.goto_listing(page, DETAIL_URL, TABLES_RE, items_key="items")
    ui.wait_table_loaded(page, _grid(page), listing=listing)
    assert _grid(page).get_by_text("Loading").count() == 0
    assert [t for t in _grid(page).get_by_role("button").all_inner_texts()] == TABLES


def test_error_row_is_not_an_empty_list(browser, base):
    """No awaited request, and the table body shows an error message."""
    page = _page(browser, base, "noapi=1&fail=1")
    page.goto(DETAIL_URL)
    with pytest.raises(RuntimeError, match="shows an error instead of rows: Failed to load tables"):
        ui.wait_table_loaded(page, _grid(page), timeout=15_000)


def test_truly_empty_with_message(browser, base):
    assert _sources(browser, base, "n=0&render=300").table_names(SID) == []


def test_truly_empty_with_placeholder_only_needs_the_longer_period(browser, base):
    """Empty list rendered as a bare '-': accepted as empty only because the request said zero."""
    src = _sources(browser, base, "n=0&render=300&emptystyle=dash")
    t0 = time.time()
    assert src.table_names(SID) == []
    assert time.time() - t0 >= 3


def test_no_request_seen_falls_back_to_the_longest_stable_period(browser, base):
    page = _page(browser, base, "n=0&emptystyle=dash&nosummary=1")
    page.goto(DETAIL_URL)
    t0 = time.time()
    assert ui.wait_table_loaded(page, _grid(page), timeout=20_000) is False
    assert time.time() - t0 >= 10


def test_slow_response(browser, base):
    src = _sources(browser, base, "api=4000&render=300")
    t0 = time.time()
    assert src.table_names(SID) == TABLES
    assert time.time() - t0 >= 4


# ------------------------------------------------------------------ callers
def test_table_names_after_placeholder(browser, base):
    assert _sources(browser, base, "render=1500").table_names(SID) == TABLES


def test_table_names_waits_until_grid_tab_and_answer_agree(browser, base):
    """One row is rendered first (a loaded grid by itself), the other two 5 s later — after
    the list read's settle window and the wait's own half second."""
    assert _sources(browser, base, "partial=5000").table_names(SID) == TABLES


def test_table_names_rows_without_a_table_id_against_a_count_is_an_error(browser, base):
    """The grid has loaded three rows but none carries a `<database>.<table>` id, while tab
    and answer say 3: reading that as "no tables" would be wrong — an error naming the counts."""
    src = _sources(browser, base, "names=plain")
    with pytest.raises(RuntimeError, match="no table id .* tab label says 3, the tables request answered 3"):
        src.table_names(SID, agree_seconds=3)


def test_status_text_absent_only_when_the_loaded_list_lacks_the_source(browser, base):
    assert _sources(browser, base, "n=0&render=1500").status_text(SID) == ""


def test_proposals_read_must_match_the_heading(browser, base):
    onto = ui.Ontology(_page(browser, base, "n=3"), NS)
    assert [p["href"].rsplit("/", 1)[-1] for p in onto.proposals()] == ["p0", "p1", "p2"]


def test_proposals_first_page_is_enough_when_there_is_a_next_page(browser, base):
    """More proposals than one page shows must not be an error."""
    onto = ui.Ontology(_page(browser, base, "n=25&page=20"), NS)
    assert len(onto.proposals()) == 20


def test_proposals_fewer_rows_than_the_heading_without_a_next_page_is_an_error(browser, base):
    onto = ui.Ontology(_page(browser, base, "n=5&page=2&nonext=1"), NS)
    with pytest.raises(RuntimeError, match="heading says 5, the table lists 2"):
        onto.proposals()
