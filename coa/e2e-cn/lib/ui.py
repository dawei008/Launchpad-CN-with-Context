"""Page helpers for the COA web console (Cloudscape components).

All waits poll the UI; nothing is read from AWS.
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Page, expect

from .judge import check_answer, count_items, numbers_in  # noqa: F401  (kept here for callers of this module)

LANG_RADIO = {"en": r"\(en\)", "ja": r"\(ja\)", "zh": r"\(zh\)"}
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
ACTIVE_SOURCE = ("Registered", "Scanning", "Enriching", "Scan in progress", "Processing", "Deleting", "Approving")


def poll(fn, timeout: float, interval: float = 10, what: str = "condition"):
    """Calls fn until it returns something truthy; raises TimeoutError otherwise."""
    end = time.time() + timeout
    last = None
    while time.time() < end:
        last = fn()
        if last:
            return last
        time.sleep(interval)
    raise TimeoutError(f"timed out after {timeout:.0f}s waiting for {what} (last: {last!r})")


def flash_text(page: Page) -> str:
    """Text of the notifications currently shown (errors surface here)."""
    try:
        return " | ".join(t.strip() for t in page.locator('[class*="awsui_flash_"]').all_inner_texts() if t.strip())
    except Exception:
        return ""


_PLACEHOLDER_CELLS = {"", "-", "–", "—"}
# How long "no data row" must hold before a table counts as loaded and empty:
# (what the body shows, whether the list request was seen answering with zero items).
_EMPTY_STABLE_SECONDS = {
    ("message", True): 1.0,
    ("message", False): 3.0,
    ("placeholder", True): 3.0,
    ("placeholder", False): 10.0,
}


# Every list read, with what was known about the request that feeds the list:
# [{what, api_response_seen, status, items, path}]. Drained into the evidence.
_LIST_READS: list[dict] = []
_ERROR_ROW = re.compile(r"error|fail|could not|couldn't|unable|denied|forbidden|unauthori[sz]ed|try again", re.I)


def drain_list_reads() -> list[dict]:
    """Returns and clears the list reads recorded since the last call (for the evidence)."""
    out = list(_LIST_READS)
    _LIST_READS.clear()
    return out


SETTLE_QUIET_MS = 1500  # a list read ends when no further matching answer came for this long …
SETTLE_MAX_MS = 6000  # … and at the latest this long after the first answer


def goto_listing(
    page: Page,
    url: str,
    path_re: str,
    what: str = "list",
    timeout: int = 30_000,
    items_key: str | None = None,
    refusal_ok: bool = False,
) -> dict:
    """Navigates to ``url`` and reads the API request(s) that feed the page's list.

    Only a data request counts: a GET made by the page's script (resource type ``fetch``
    or ``xhr``) whose path matches ``path_re`` and whose answer is JSON. The page's own
    document is never taken for it, even where the console's address and the API route
    end the same way (``/namespaces``, ``…/sources``, ``…/metrics``).

    A page may ask more than once (a provider and the page itself, a request cancelled and
    repeated, a retry). **Every** matching answer is kept, from the navigation until no
    further one came for ``SETTLE_QUIET_MS`` (at most ``SETTLE_MAX_MS`` after the first),
    and all of them are in the result and in the item's recorded list reads.

    Returns ``{"seen", "status", "items", "more", "path", "answers", "data_answer",
    "items_unknown_because"}``:

    - ``seen`` False: no such request within ``timeout``. A state of its own, kept in the
      evidence ("api_response_seen": false); :func:`wait_table_loaded` then applies its
      longest stable period.
    - ``answers``: one entry per matching answer, in order of arrival: ``{"status",
      "path", "items", "at"}`` (``at``: seconds since the navigation began; ``items`` as
      counted by :func:`lib.judge.count_items`, None when unknown, with ``unknown_because``).
    - ``status``, ``path``, ``more``: of the **last** answer in the window. An answer whose
      body cannot be read (a cancelled request) still has its status and counts as one.
    - ``items``: the count of the last answer; if that one is a 2xx whose body could not be
      read, the count of the latest earlier 2xx answer that could. So "0" means the last
      word of the page's requests was an empty list, not that some early answer was empty.
    - ``data_answer``: some answer in the window was a 2xx that was not an empty list. A
      caller judging a refusal must require this to be False: a 403 does not make up for
      a 200 with rows before or after it.

    If the last answer is not 2xx the read raises — an error must not be read as an empty
    list — unless ``refusal_ok`` is set and it is 401, 403 or 404, which is returned with
    ``items`` None. A refused first answer followed by a successful one (a retry) does not
    raise; both are in ``answers``.
    """

    def matches(resp) -> bool:
        return (
            resp.request.method == "GET"
            and resp.request.resource_type in ("fetch", "xhr")
            and re.search(path_re, urlsplit(resp.url).path) is not None
            and (resp.status >= 400 or "json" in (resp.headers.get("content-type") or "").lower())
        )

    record = {"what": what, "api_response_seen": False, "status": None, "items": None, "path": path_re, "answers": []}
    _LIST_READS.append(record)
    raw: list = []  # (response, seconds since the navigation began)
    began = time.time()

    def keep(resp) -> None:
        if matches(resp):
            raw.append((resp, round(time.time() - began, 2)))

    page.on("response", keep)
    try:
        try:
            with page.expect_response(matches, timeout=timeout):
                page.goto(url)
        except Exception as e:
            if "Timeout" not in type(e).__name__:
                raise
            return {
                "seen": False, "status": None, "items": None, "more": False, "path": None,
                "answers": [], "data_answer": False, "items_unknown_because": "no API answer was seen",
            }  # fmt: skip
        first = time.time()
        while True:  # until the page's requests have gone quiet
            quiet_since = began + raw[-1][1] if raw else first
            now = time.time()
            if (now - quiet_since) * 1000 >= SETTLE_QUIET_MS or (now - first) * 1000 >= SETTLE_MAX_MS:
                break
            page.wait_for_timeout(200)
    finally:
        page.remove_listener("response", keep)

    answers, bodies = [], []
    for resp, at in raw:
        entry = {"status": resp.status, "path": urlsplit(resp.url).path, "items": None, "at": at}
        body = None
        if 200 <= resp.status < 300:
            try:
                body = resp.json()
                entry["items"], unknown = count_items(body, items_key)
            except Exception as e:  # no body to read (a cancelled request), or not JSON after all
                unknown = f"the answer's body could not be read: {type(e).__name__}: {str(e)[:120]}"
            if unknown:
                entry["unknown_because"] = unknown
        answers.append(entry)
        bodies.append(body)
    last = answers[-1]
    record.update(api_response_seen=True, status=last["status"], path=last["path"], answers=answers)
    data_answer = any(200 <= a["status"] < 300 and a["items"] != 0 for a in answers)
    if not 200 <= last["status"] < 300:
        if refusal_ok and last["status"] in (401, 403, 404):
            return {
                "seen": True, "status": last["status"], "items": None, "more": False, "path": last["path"],
                "answers": answers, "data_answer": data_answer, "items_unknown_because": "the list was refused",
            }  # fmt: skip
        raise RuntimeError(f"{what}: GET {last['path']} answered HTTP {last['status']} (answers: {answers})")
    # The last answer decides. Only when its body could not be read does the latest earlier
    # readable 2xx answer stand in for the count.
    chosen = len(answers) - 1
    if bodies[chosen] is None:
        readable = [i for i, b in enumerate(bodies) if b is not None]
        chosen = readable[-1] if readable else chosen
    items = answers[chosen]["items"]
    why = answers[chosen].get("unknown_because")
    body = bodies[chosen]
    more = isinstance(body, dict) and bool(body.get("nextToken") or body.get("next_token"))
    record["items"] = items
    if items is None:
        record["items_unknown_because"] = why
    return {
        "seen": True, "status": last["status"], "items": items, "more": more, "path": last["path"],
        "answers": answers, "data_answer": data_answer, "items_unknown_because": why,
    }  # fmt: skip


def shown_count(page: Page, label: str) -> int | None:
    """The number in a heading or tab such as ``Tables (3)`` / ``Proposals (0)``; None if not shown."""
    pattern = re.compile(rf"^\s*{re.escape(label)}\s*\((\d+)\)\s*$")
    for role in ("tab", "heading"):
        for text in page.get_by_role(role, name=pattern).all_inner_texts():
            m = pattern.match(text.replace("\n", " "))
            if m:
                return int(m.group(1))
    return None


def _body_rows(table) -> tuple[int, int, str]:
    """(data rows, message rows, text of the message rows) of a table body.

    A data row has several cells and some text. A message row is a single cell spanning the
    table with text (the empty-state message, or an error shown in its place). A row whose
    only text is "-" — what the grid shows between receiving its data and rendering it —
    is neither.
    """
    rows = table.first.locator("tbody tr").evaluate_all(
        "rows => rows.map(r => [r.querySelectorAll('td, th').length, (r.innerText || '').trim()])"
    )
    data = sum(1 for cells, text in rows if cells > 1 and text not in _PLACEHOLDER_CELLS)
    messages = [text for cells, text in rows if cells <= 1 and text not in _PLACEHOLDER_CELLS]
    return data, len(messages), " | ".join(" ".join(m.split()) for m in messages)


def wait_table_loaded(
    page: Page,
    table,
    wanted=None,
    timeout: int = 60_000,
    what: str = "list",
    listing: dict | None = None,
    expected=None,
) -> bool:
    """Waits until a Cloudscape table has finished loading; True if ``wanted`` is in it.

    A read right after a navigation sees an empty page, and a table that has just received
    its data still shows a placeholder row ("-") for a moment: neither means "absent".

    - ``wanted`` present: loaded, True.
    - Data rows, no "Loading" row, stable for half a second: loaded.
    - No data row (an empty-state message, a placeholder row, or nothing): loaded-and-empty
      only if nothing says there are rows, and only after a stable period — 1 s for an
      empty-state message when the list request was seen answering with zero items, 3 s for
      a message without that answer or a placeholder with it, 10 s for a placeholder when
      no request could be awaited.
    - A message that reads like an error ("Failed to load…", "Access denied") is not an
      empty list: it raises, with the text.
    - ``listing`` is the result of :func:`goto_listing`; ``expected`` a callable returning
      a count the page shows elsewhere (tab label, summary) or None. If either says there
      are rows, the table is not accepted as loaded before it shows data rows. A listing
      whose request was not seen says nothing, and counts as "no request could be awaited".

    Never loaded within ``timeout`` raises: callers must not mistake it for "absent".
    """
    end = time.time() + timeout / 1000
    request_seen = bool(listing and listing.get("seen"))
    known_items = listing.get("items") if request_seen else None
    answered_empty = request_seen and known_items == 0
    data_since = empty_since = None
    empty_kind = None
    seen = "nothing rendered"
    while time.time() < end:
        if wanted is not None and wanted.count():
            return True
        now = time.time()
        rendered = (
            table.count() > 0
            and table.first.is_visible()
            and table.first.get_by_text(re.compile(r"^\s*Loading")).count() == 0
        )
        shown = expected() if expected else None
        must_have_rows = bool(known_items) or bool(shown)
        if not rendered:
            data_since = empty_since = empty_kind = None
            seen = "table not rendered or still loading"
        else:
            data, message, message_text = _body_rows(table)
            if data:
                empty_since = empty_kind = None
                data_since = data_since or now
                if now - data_since >= 0.5:
                    return bool(wanted is not None and wanted.count())
            else:
                data_since = None
                kind = "message" if message else "placeholder"
                if kind != empty_kind:
                    empty_kind, empty_since = kind, now
                needed = _EMPTY_STABLE_SECONDS[(kind, answered_empty)]
                seen = (
                    f"no data row, only {'an empty-state message' if message else 'a placeholder row'} "
                    f"(list request items: {known_items}, count shown on the page: {shown})"
                )
                if not must_have_rows and now - empty_since >= needed:
                    if message and _ERROR_ROW.search(message_text):
                        raise RuntimeError(f"{what} shows an error instead of rows: {message_text[:300]}")
                    return False
        page.wait_for_timeout(250)
    raise RuntimeError(
        f"{what} did not finish loading within {timeout // 1000}s: {seen} (page {urlsplit(page.url).path})"
    )


# Every write the scripts trigger, with the status the API answered: [{what, method, path, status}].
_WRITES: list[dict] = []


def drain_evidence() -> dict:
    """What the item's result should keep about requests: writes and list reads since the last call."""
    return {
        "write requests and the status the API answered": drain_writes(),
        "list reads and whether the API request feeding the list was seen": drain_list_reads(),
    }


def drain_writes() -> list[dict]:
    """Returns and clears the writes recorded since the last call (for the evidence)."""
    out = list(_WRITES)
    _WRITES.clear()
    return out


@contextlib.contextmanager
def api_write(page: Page, what: str, path_re: str, method: str = "POST", timeout: int = 60_000):
    """Runs the block that triggers a write and waits for the API's answer to it.

    A click that starts a request must not be followed by a navigation or reload before
    the answer is in: the browser aborts the pending request, and the China entry cancels
    a request whose client has gone, so the write never reaches the API.
    The block therefore ends only when the response matching ``method`` and
    ``path_re`` (searched in the URL path) has arrived; a status outside 2xx, or no such
    request at all, is an error carrying the status and the body.
    """

    def matches(resp) -> bool:
        return resp.request.method == method and re.search(path_re, urlsplit(resp.url).path) is not None

    try:
        with page.expect_response(matches, timeout=timeout) as info:
            yield
        resp = info.value
    except Exception as e:
        if "Timeout" not in type(e).__name__:
            raise
        _WRITES.append({"what": what, "method": method, "path": path_re, "status": None})
        raise RuntimeError(
            f"{what}: no answer to {method} …{path_re} within {timeout // 1000}s; console says: {flash_text(page)!r}"
        ) from e
    path = urlsplit(resp.url).path
    _WRITES.append({"what": what, "method": method, "path": path, "status": resp.status})
    if not 200 <= resp.status < 300:
        try:
            body = resp.text()[:500]
        except Exception:
            body = "<body not readable>"
        raise RuntimeError(f"{what}: {method} {path} answered HTTP {resp.status}: {body}")


def choose_option(page: Page, trigger, option: str | re.Pattern) -> None:
    """Opens a Cloudscape Select / Multiselect and picks one option."""
    trigger.click()
    page.get_by_role("option", name=option).first.click()


# --------------------------------------------------------------------- namespaces
# The current data domain is chosen in the console's shell: the data-domain bar above the pages
# of one domain and the Playground (launchpad/frontend/src/coa-shell/CoaLayout.tsx). Its select
# is a button showing the label and, in bold, the current domain; it opens a list of options.
DOMAIN_SELECT = '[data-testid="coa-domain-select"]'


def page_text(page) -> str:
    """What a page shows: its main region, or the whole body when it has none (the console's
    denied and failed states are drawn without one)."""
    main = page.locator("main")
    return (main.first if main.count() else page.locator("body")).inner_text()


def current_domain(page) -> str:
    """The display name the data-domain bar shows as current ('' when the bar is not there)."""
    shown = page.locator(f"{DOMAIN_SELECT} b")
    return shown.first.inner_text().strip() if shown.count() else ""


def select_domain(page, display_name: str) -> None:
    """Makes ``display_name`` the current data domain in the bar, and waits until the bar says so."""
    select = page.locator(DOMAIN_SELECT)
    expect(select).to_be_visible(timeout=60_000)
    if current_domain(page) != display_name:
        select.click()
        page.get_by_role("option", name=display_name, exact=True).click()
    expect(page.locator(f"{DOMAIN_SELECT} b")).to_have_text(display_name, timeout=30_000)


class Namespaces:
    def __init__(self, page: Page):
        self.page = page

    def goto_list(self) -> None:
        self.page.goto("/namespaces")
        expect(self.page.get_by_role("heading", name="Namespaces", level=1)).to_be_visible()

    def row(self, name: str):
        return self.page.get_by_role("row").filter(has_text=name)

    def filter_to(self, text: str) -> None:
        self.page.get_by_role("searchbox", name="Filter namespaces").fill(text)

    def language_options(self) -> list[str]:
        """Labels of the language radio buttons on the create form."""
        self.page.goto("/namespaces/create")
        expect(self.page.get_by_role("heading", name="Create namespace", level=1)).to_be_visible()
        group = self.page.get_by_role("radiogroup", name="Language")
        return [t.strip() for t in group.inner_text().split("\n") if t.strip()]

    def create(self, display_name: str, language: str = "en", description: str = "", on_form=None) -> None:
        self.page.goto("/namespaces/create")
        expect(self.page.get_by_role("heading", name="Create namespace", level=1)).to_be_visible()
        self.page.get_by_placeholder("e.g., Insurance Prod").fill(display_name)
        self.page.get_by_role("radio", name=re.compile(LANG_RADIO[language])).check()
        if on_form:
            on_form(self.page)
        self.page.get_by_role("button", name="Create namespace").last.click()
        dialog = self.page.get_by_role("dialog")
        expect(dialog).to_be_visible()
        if on_form:
            on_form(self.page)
        with api_write(self.page, f"create namespace {display_name}", r"/namespaces/?$", timeout=120_000):
            dialog.get_by_role("button", name="Confirm and create").click()
        expect(self.page.get_by_role("heading", name="Namespaces", level=1)).to_be_visible(timeout=120_000)
        self.filter_to(display_name)
        expect(self.row(display_name)).to_be_visible(timeout=60_000)

    def open(self, display_name: str) -> str:
        """Opens the detail page and returns the namespace id."""
        self.goto_list()
        self.filter_to(display_name)
        self.row(display_name).get_by_role("link", name=display_name).click()
        expect(self.page.get_by_text("Namespace ID")).to_be_visible()
        self.page.wait_for_url(re.compile(rf"/namespaces/{UUID}"))
        return re.search(rf"/namespaces/({UUID})", self.page.url).group(1)

    def status(self, display_name: str) -> str:
        """Row text of the namespace in the list; "" only when the loaded list does not have it."""
        listing = goto_listing(self.page, "/namespaces", r"/namespaces/?$", "namespace list", items_key="namespaces")
        expect(self.page.get_by_role("heading", name="Namespaces", level=1)).to_be_visible()
        table = self.page.get_by_role("grid", name="Namespaces").or_(self.page.get_by_role("table", name="Namespaces"))
        wait_table_loaded(self.page, table, what="namespace list", listing=listing)
        self.filter_to(display_name)
        row = self.row(display_name)
        # The filter works on rows already in the page, so "no match" is final once the
        # unfiltered list has loaded; the row count of the answer no longer applies.
        found = wait_table_loaded(
            self.page,
            table,
            wanted=row,
            what="namespace list",
            listing={"seen": listing["seen"], "items": 0 if listing["seen"] else None},  # filter is client-side
        )
        return row.first.inner_text().replace("\n", " ") if found else ""

    def _change_status(self, display_name: str, action: str) -> None:
        self.goto_list()
        self.filter_to(display_name)
        self.row(display_name).get_by_role("checkbox").check()
        self.page.get_by_role("button", name="Change status").click()
        self.page.get_by_role("menuitem", name=action).click()

    def archive(self, display_name: str) -> None:
        with api_write(self.page, f"archive namespace {display_name}", rf"/namespaces/{UUID}/status$", "PATCH"):
            self._change_status(display_name, "Archive")
        expect(self.row(display_name)).to_contain_text("Archived", timeout=60_000)

    def delete(self, display_name: str, timeout: int = 1500) -> str:
        """Deletes an archived namespace; retries on 'Delete failed'. Returns the final state."""
        end = time.time() + timeout
        for _attempt in range(5):
            self._change_status(display_name, "Delete")
            modal = self.page.get_by_role("dialog")
            expect(modal).to_be_visible()
            modal.get_by_role("textbox").fill(display_name)
            with api_write(self.page, f"delete namespace {display_name}", rf"/namespaces/{UUID}$", "DELETE"):
                modal.get_by_role("button", name="Delete").click()
            expect(modal).to_be_hidden(timeout=60_000)
            while time.time() < end:
                text = self.status(display_name)
                if not text:
                    return "gone"
                if "Delete failed" in text:
                    break
                if "Deleted" in text:
                    return "deleted"
                time.sleep(15)
            else:
                return "timeout: " + self.status(display_name)
        return "delete-failed: " + self.status(display_name)


# ------------------------------------------------------------------------ sources
class Sources:
    def __init__(self, page: Page, namespace_id: str):
        self.page, self.ns = page, namespace_id

    def goto_list(self) -> None:
        self.page.goto(f"/namespaces/{self.ns}/sources")
        expect(self.page.get_by_role("heading", name="Sources").first).to_be_visible()

    def row(self, name: str):
        return self.page.get_by_role("row").filter(has_text=name)

    def _start(self, kind_label: str) -> None:
        self.page.goto(f"/namespaces/{self.ns}/sources/connect")
        expect(self.page.get_by_role("heading", name="Choose source type", level=1)).to_be_visible()
        self.page.get_by_text(kind_label, exact=True).click()
        self.page.get_by_role("button", name="Next").click()

    def _to_review(self) -> None:
        submit = self.page.get_by_role("button", name="Connect source")
        nxt = self.page.get_by_role("button", name="Next")
        for _ in range(8):
            if submit.is_visible():
                return
            if nxt.is_enabled():
                nxt.click()
            self.page.wait_for_timeout(1500)
        expect(submit).to_be_visible(timeout=15_000)

    def _submit(self, name: str) -> str:
        # For a document source the files go to S3 first; the POST that creates the source follows.
        with api_write(self.page, f"create source {name}", rf"/namespaces/{UUID}/sources/?$", timeout=300_000):
            self.page.get_by_role("button", name="Connect source").click()
        try:
            self.page.wait_for_url(re.compile(rf"/sources/{UUID}"), timeout=180_000)
        except Exception as e:
            raise RuntimeError(f"source '{name}' was not created: {flash_text(self.page) or e}") from e
        return re.search(rf"/sources/({UUID})", self.page.url).group(1)

    def fill_glue(self, name: str, catalog_id: str, database: str, region: str | None = None) -> None:
        self._start("Glue database")
        self.page.get_by_placeholder("My Glue Database").fill(name)
        self.page.get_by_placeholder("123456789012").fill(catalog_id)
        if region:
            # The field's placeholder is a region name; it is matched by shape, not by one region.
            self.page.get_by_placeholder(re.compile(r"^[a-z]{2}(-[a-z]+)+-\d$")).first.fill(region)
        self.page.get_by_placeholder("my_glue_db").fill(database)

    def fill_jdbc(
        self,
        name: str,
        engine: str,
        host: str,
        port: str,
        database: str,
        secret_arn: str,
        schema_filter: str | None = None,
    ) -> None:
        self._start("JDBC database")
        self.page.get_by_placeholder("My JDBC Database").fill(name)
        choose_option(self.page, self.page.get_by_text("Select an engine"), re.compile(engine, re.I))
        self.page.get_by_placeholder("db.example.com").fill(host)
        port_box = self.page.get_by_role("spinbutton").first
        if port_box.count():
            port_box.fill(port)
        self.page.get_by_placeholder("my_database").fill(database)
        self.page.get_by_placeholder(re.compile(r"^arn:aws")).first.fill(secret_arn)
        if schema_filter:
            adv = self.page.get_by_text("Advanced configuration").first
            adv.click()
            self.page.get_by_placeholder("public|sales").fill(schema_filter)

    def fill_documents(self, name: str, files: list[Path]) -> None:
        self._start("Documents")
        self.page.get_by_placeholder("e.g. product-docs").first.fill(name)
        self.page.locator('input[type="file"]').first.set_input_files([str(f) for f in files])

    def to_review(self) -> None:
        self._to_review()

    def submit(self, name: str) -> str:
        return self._submit(name)

    def cancel(self) -> None:
        self.page.get_by_role("button", name="Cancel").first.click()

    def open(self, source_id: str) -> None:
        self.page.goto(f"/namespaces/{self.ns}/sources/{source_id}")
        expect(self.page.get_by_role("button", name="Back to sources")).to_be_visible(timeout=60_000)

    def status_text(self, source_id: str) -> str:
        """Status line of a source as the list shows it."""
        listing = goto_listing(
            self.page,
            f"/namespaces/{self.ns}/sources",
            rf"/namespaces/{self.ns}/sources/?$",
            "source list",
            items_key="items",
        )
        expect(self.page.get_by_role("heading", name="Sources").first).to_be_visible()
        rows = self.page.get_by_role("row").filter(has=self.page.locator(f'a[href*="{source_id}"]'))
        table = self.page.get_by_role("table").or_(self.page.get_by_role("grid"))
        # "" only when the list has loaded and does not contain the source.
        if not wait_table_loaded(self.page, table, wanted=rows, what="source list", listing=listing):
            return ""
        return rows.first.inner_text().replace("\n", " | ")

    def detail_status(self, source_id: str) -> str:
        """Status shown in the summary of the source's detail page (opens it)."""
        self.open(source_id)
        dd = self.page.locator('xpath=//dt[normalize-space()="Status"]/following-sibling::dd[1]')
        expect(dd.first).to_have_text(re.compile(r"\S"), timeout=60_000)
        return dd.first.inner_text().strip()

    def wait_settled(self, source_id: str, timeout: int, done: tuple[str, ...], on_tick=None) -> str:
        """Waits until the source row shows one of `done` (or a failure). Returns the row text."""

        def tick():
            text = self.status_text(source_id)
            if on_tick:
                on_tick(text)
            if any(d.lower() in text.lower() for d in done) or "fail" in text.lower() or "error" in text.lower():
                return text
            return None

        return poll(tick, timeout, 20, f"source {source_id} to reach {done}")

    def approve_source(self, source_id: str) -> str:
        """Approves the source and returns once the API has answered the approve request.

        Returns "approved", or "already approved" when the detail page shows the source
        as Approved and offers no enabled button (nothing is clicked then).
        """
        status = self.detail_status(source_id)
        button = self.page.get_by_role("button", name=re.compile(r"^(Retry approve|Approve) source$"))
        if status.startswith("Approved") and not (button.count() and button.first.is_enabled()):
            return "already approved"
        try:
            expect(button.first).to_be_enabled(timeout=120_000)
        except AssertionError as e:
            status = self.detail_status(source_id)
            if status.startswith("Approved"):
                return "already approved"
            raise RuntimeError(f"'Approve source' is not available; the source's status is '{status}'") from e
        with api_write(self.page, f"approve source {source_id}", rf"/sources/{source_id}/approve$"):
            button.first.click()
            self.page.wait_for_timeout(1000)
            dialog = self.page.get_by_role("dialog")
            if dialog.count() and dialog.first.is_visible():
                dialog.get_by_role("button", name=re.compile("Approve")).click()
        return "approved"

    def table_names(self, source_id: str, timeout: int = 60_000, agree_seconds: float = 30) -> list[str]:
        """Table ids (`<database>.<table>`) listed on the source's Tables tab.

        The grid is read only when it agrees with the other counts the page has: the
        answer of the tables request, the tab label "Tables (n)" and the summary's
        "Tables discovered". A grid that still shows its placeholder row is not "no tables".
        """
        listing = goto_listing(
            self.page,
            f"/namespaces/{self.ns}/sources/{source_id}",
            rf"/sources/{source_id}/tables/?$",
            "tables of the source",
            items_key="items",
        )
        expect(self.page.get_by_role("button", name="Back to sources")).to_be_visible(timeout=60_000)
        grid = self.page.get_by_role("table", name="Tables")
        expect(grid).to_be_visible(timeout=60_000)

        def discovered() -> int | None:
            dd = self.page.locator('xpath=//dt[normalize-space()="Tables discovered"]/following-sibling::dd[1]')
            text = dd.first.inner_text().strip() if dd.count() else ""
            return int(text) if text.isdigit() else None

        def expected() -> int | None:
            counts = [c for c in (shown_count(self.page, "Tables"), discovered()) if c is not None]
            return max(counts) if counts else None

        def names() -> list[str]:
            return [t.strip() for t in grid.get_by_role("button").all_inner_texts() if "." in t]

        wait_table_loaded(
            self.page, grid, timeout=timeout, what="tables of the source", listing=listing, expected=expected
        )
        # One page of tables: the grid, the tab label and the request's answer must tell the same number.
        end = time.time() + agree_seconds
        while True:
            found, tab = names(), shown_count(self.page, "Tables")
            answered = None if not listing["seen"] or listing["more"] else listing["items"]
            agree = (tab is None or tab == len(found)) and (answered is None or answered == len(found))
            if agree or time.time() > end:
                break
            self.page.wait_for_timeout(500)
        if not agree and not found:
            raise RuntimeError(
                f"tables of source {source_id}: no table id (<database>.<table>) read from the grid, "
                f"tab label says {tab}, "
                f"the tables request answered {answered}, summary says {discovered()}"
            )
        if not agree:  # some tables are listed but the counts differ (a second page, or a stale label)
            _LIST_READS.append(
                {
                    "what": f"tables of source {source_id}",
                    "disagreement": {"grid": len(found), "tab": tab, "answer": answered},
                }
            )
        return found

    def table_detail(self, source_id: str, table_id: str) -> dict:
        """Opens a table page; returns its description, where the description came from, synonyms, and text."""
        self.open(source_id)
        grid = self.page.get_by_role("table", name="Tables")
        grid.get_by_role("button", name=table_id, exact=True).click()
        expect(self.page.get_by_text("Description source").first).to_be_visible(timeout=60_000)
        self.page.wait_for_timeout(1500)

        def value(term: str) -> str:
            dd = self.page.locator(f'xpath=//dt[normalize-space()="{term}"]/following-sibling::dd[1]')
            return dd.first.inner_text().strip() if dd.count() else ""

        return {
            "table": table_id,
            "description_source": value("Description source"),
            "description": value("Description"),
            "synonyms": value("Synonyms"),
            "glossary_terms": value("Glossary terms"),
            "text": self.page.locator("main").inner_text(),
        }

    def delete(self, source_id: str, timeout: int = 900) -> None:
        self.open(source_id)
        btn = self.page.get_by_role("button", name="Delete").first
        expect(btn).to_be_enabled(timeout=timeout * 1000)
        btn.click()
        modal = self.page.get_by_role("dialog")
        expect(modal).to_be_visible()
        box = modal.get_by_role("textbox")
        if box.count():
            box.first.fill(
                re.search(r'"([^"]+)"|“([^”]+)”', modal.inner_text()).group(1)
                if '"' in modal.inner_text()
                else "delete"
            )
        with api_write(self.page, f"delete source {source_id}", rf"/sources/{source_id}$", "DELETE"):
            modal.get_by_role("button", name="Delete").click()
        expect(modal).to_be_hidden(timeout=60_000)
        poll(lambda: not self.status_text(source_id) or None, timeout, 15, f"source {source_id} to disappear")


# ----------------------------------------------------------------------- ontology
class Ontology:
    def __init__(self, page: Page, namespace_id: str):
        self.page, self.ns = page, namespace_id

    def goto(self) -> None:
        self.page.goto(f"/namespaces/{self.ns}/ontology")
        expect(self.page.get_by_role("button", name="Start induction").first).to_be_visible(timeout=60_000)

    def start_induction(self, strategy: str, source_names: list[str], on_modal=None) -> None:
        """strategy: 'Table to Ontology' or 'Unstructured (Lexical Graph)'."""
        self.goto()
        self.page.get_by_role("button", name="Start induction").first.click()
        modal = self.page.get_by_role("dialog").filter(has_text="Induce Ontology")
        expect(modal).to_be_visible()
        if strategy != "Table to Ontology":
            choose_option(self.page, modal.get_by_text("Table to Ontology").first, re.compile(re.escape(strategy)))
        modal.get_by_text("Select data sources").first.click()
        for n in source_names:
            self.page.get_by_role("option", name=re.compile(re.escape(n))).first.click()
        self.page.keyboard.press("Escape")
        if on_modal:
            on_modal(self.page)
        start = modal.get_by_role("button", name="Start induction")
        expect(start).to_be_enabled()
        with api_write(self.page, f"start induction ({strategy})", rf"/namespaces/{UUID}/induce$"):
            start.click()
        expect(modal).to_be_hidden(timeout=60_000)

    def proposals(self) -> list[dict]:
        """Rows of the proposals tab: [{'text': ..., 'href': ...}]."""
        listing = goto_listing(
            self.page,
            f"/namespaces/{self.ns}/ontology",
            rf"/namespaces/{self.ns}/proposals/?$",
            "proposals list",
            items_key="proposals",
        )
        expect(self.page.get_by_role("button", name="Start induction").first).to_be_visible(timeout=60_000)
        tab = self.page.get_by_role("tab", name=re.compile("Proposals"))
        if tab.count():
            tab.first.click()
        # An unloaded list read as "no proposals" would make an old proposal look new: the
        # table must agree with the request's answer and with the "Proposals (n)" heading.
        table = self.page.get_by_role("table", name="Proposals")
        links = self.page.locator('a[href*="/ontology/proposals/"]')
        wait_table_loaded(
            self.page,
            table,
            what="proposals list",
            listing=listing,
            expected=lambda: shown_count(self.page, "Proposals"),
        )
        # Rows read must equal the heading's count, unless the table has a further page: then
        # the first page is what later code looks at (a new proposal is listed first).
        next_page = self.page.get_by_role("button", name="Next page")

        def more_pages() -> bool:
            return next_page.count() > 0 and next_page.first.is_enabled()

        end = time.time() + 30
        while time.time() < end:
            shown = shown_count(self.page, "Proposals")
            if shown is None or shown == links.count() or (links.count() >= 1 and more_pages()):
                break
            self.page.wait_for_timeout(500)
        out = []
        for a in links.all():
            row = a.locator("xpath=ancestor::tr[1]")
            text = row.inner_text() if row.count() else a.inner_text()
            out.append({"href": a.get_attribute("href"), "text": text.replace("\n", " | ")})
        shown = shown_count(self.page, "Proposals")
        if shown is not None and shown != len(out) and not (out and more_pages()):
            raise RuntimeError(f"proposals list: heading says {shown}, the table lists {len(out)}")
        return out

    def wait_proposal(self, timeout: int, known: set[str], on_tick=None) -> dict:
        """Waits for the induction just started to end in a proposal not in `known` (hrefs).

        The console opens the new proposal by itself when the job finishes while the page
        is open; the proposals tab is the fallback (checked every two minutes).
        """
        end = time.time() + timeout
        next_list = time.time() + 120
        while time.time() < end:
            m = re.search(rf"/namespaces/{UUID}/ontology/proposals/[^/?#]+", self.page.url)
            if m and m.group(0) not in known:
                return {"href": m.group(0), "text": "opened by the console"}
            body = self.page.locator("main").inner_text()
            if on_tick:
                on_tick([], " ".join(body.split())[:160])
            if re.search(r"Induction failed", body):
                return {"href": None, "text": "Induction failed: " + (flash_text(self.page) or body[:300])}
            if time.time() >= next_list and "Induction in progress" not in body:
                rows = [r for r in self.proposals() if r["href"] not in known]
                if rows:
                    return rows[0]
                next_list = time.time() + 120
            self.page.wait_for_timeout(10_000)
        raise TimeoutError(f"no proposal within {timeout}s")

    def open_proposal(self, href: str) -> str:
        self.page.goto(href)
        expect(self.page.get_by_role("button", name=re.compile("Accept proposal|Already accepted"))).to_be_visible(
            timeout=120_000
        )
        self.page.wait_for_timeout(3000)
        return self.page.locator("main").inner_text()

    def accept(self, timeout: int = 1800, on_dialog=None) -> str:
        """Accepts the open proposal. Returns the status text afterwards."""
        with api_write(self.page, "accept proposal", r"/proposals/[^/]+/accept$", timeout=180_000):
            self.page.get_by_role("button", name="Accept proposal").click()
            self.page.wait_for_timeout(1500)
            dialog = self.page.get_by_role("dialog")
            if dialog.count() and dialog.first.is_visible():
                if on_dialog:
                    on_dialog(self.page)
                dialog.get_by_role("button", name=re.compile(r"Accept|Repair & accept|Confirm")).first.click()

        def tick():
            text = self.page.locator("main").inner_text()
            if "Already accepted" in text or re.search(r"Accepted: now part of the live ontology", text):
                return "accepted"
            fl = flash_text(self.page)
            if re.search(r"fail|error", fl, re.I) and "Accepting" not in text:
                return "failed: " + fl
            return None

        return poll(tick, timeout, 10, "the proposal to be accepted")

    def explorer_text(self) -> str:
        self.page.goto(f"/namespaces/{self.ns}/ontology/graph")
        main = self.page.locator("main")
        # Wait for content rather than a fixed time: the page fills in after several requests.
        with contextlib.suppress(Exception):
            self.page.wait_for_load_state("networkidle", timeout=60_000)
        with contextlib.suppress(AssertionError):
            expect(main.get_by_text(re.compile(r"^\s*Loading")).first).to_be_hidden(timeout=60_000)
        self.page.wait_for_timeout(1500)
        return main.inner_text()


# ------------------------------------------------------------------------ metrics
class Metrics:
    def __init__(self, page: Page, namespace_id: str):
        self.page, self.ns = page, namespace_id

    def names(self) -> str:
        listing = goto_listing(
            self.page,
            f"/namespaces/{self.ns}/metrics",
            rf"/namespaces/{self.ns}/metrics/?$",
            "metrics list",
            items_key="metrics",
        )
        expect(self.page.get_by_role("button", name="Create metric")).to_be_visible(timeout=60_000)
        wait_table_loaded(
            self.page,
            self.page.get_by_role("table").or_(self.page.get_by_role("grid")),
            what="metrics list",
            listing=listing,
        )
        return self.page.locator("main").inner_text()

    def create(self, m: dict, source_name: str, table: str, expression: str, dialect: str | None, on_form=None) -> str:
        """Creates one metric from a questions.json definition. Returns the dialect label used."""
        self.page.goto(f"/namespaces/{self.ns}/metrics/create")
        expect(self.page.get_by_role("heading", name="Create metric")).to_be_visible(timeout=60_000)
        self.page.get_by_role("textbox", name="Name", exact=True).fill(m["name"])
        self.page.get_by_role("textbox", name="Display label (optional)").fill(m.get("label", ""))
        self.page.get_by_role("textbox", name="Description").fill(m["description"])
        choose_option(
            self.page,
            self.page.get_by_role("button", name=re.compile("^Data source")),
            re.compile(re.escape(source_name)),
        )
        table_button = self.page.get_by_role("button", name=re.compile("^Source table"))
        expect(table_button).to_be_enabled(timeout=60_000)
        choose_option(self.page, table_button, re.compile(rf"(^|[.\s]){re.escape(table)}(\s|$)"))
        dialect_button = self.page.get_by_role("button", name=re.compile("^Dialect")).first

        def shown() -> str:
            return dialect_button.inner_text().replace("Dialect", "").strip()

        # The form preselects a dialect (PostgreSQL for a JDBC source). If it is the wanted
        # one, the dropdown is not opened: its selected option reads "PostgreSQL\nSelected
        # PostgreSQL" and is not something to click.
        if dialect and not re.search(dialect, shown(), re.I):
            dialect_button.click()
            options = self.page.get_by_role("option")
            expect(options.first).to_be_visible(timeout=15_000)
            # An option's own label is its first line; a "Selected …" suffix may follow.
            labels = [(t.strip().splitlines() or [""])[0].strip() for t in options.all_inner_texts()]
            wanted = [i for i, label in enumerate(labels) if re.search(dialect, label, re.I)]
            if wanted:
                options.nth(wanted[0]).click()
            else:
                self.page.keyboard.press("Escape")
        used = shown()
        self.page.get_by_role("textbox", name="SQL Expression").first.fill(expression)
        syn = self.page.get_by_role("textbox", name="Synonyms")
        for word in m.get("synonyms", []):
            syn.fill(word)
            syn.press("Enter")
        if on_form:
            on_form(self.page)
        try:
            with api_write(self.page, f"create metric {m['name']}", rf"/namespaces/{UUID}/metrics/?$"):
                self.page.get_by_role("button", name="Create metric").last.click()
        except RuntimeError as e:
            why = flash_text(self.page) or self.page.locator("main").inner_text()[-400:]
            raise RuntimeError(f"metric '{m['name']}' was not created: {e}; console says: {why}") from e
        try:
            self.page.wait_for_url(lambda u: not u.endswith("/metrics/create"), timeout=60_000)
        except Exception as e:
            why = flash_text(self.page) or self.page.locator("main").inner_text()[-400:]
            raise RuntimeError(f"metric '{m['name']}' was not created: {why}") from e
        return used


# ---------------------------------------------------------------------- playground
class Playground:
    """The Playground chat. The tier, the namespace an answer was resolved in and the model
    are read from the console's own Rationale panel; the streamed response is kept as a
    second source when it can be read."""

    def __init__(self, page: Page):
        self.page = page
        self.finished: list[dict] = []
        page.on("requestfinished", self._on_finished)

    def _on_finished(self, request) -> None:
        if request.method != "POST" or not re.search(r"/invocations|/agentcore/serve", request.url):
            return
        try:
            resp = request.response()
            body = resp.text()
        except Exception:
            return
        result = None
        for line in body.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                line = line[5:].strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            stack = [obj]
            while stack:
                cur = stack.pop()
                if isinstance(cur, dict):
                    if "tier" in cur and ("synthesizedAnswer" in cur or "trace" in cur or "confidence" in cur):
                        result = cur
                    stack.extend(v for v in cur.values() if isinstance(v, (dict, list)))
                elif isinstance(cur, list):
                    stack.extend(v for v in cur if isinstance(v, (dict, list)))
        self.finished.append({"status": resp.status, "result": result})

    def open_for(self, namespace_name: str) -> None:
        """Opens the Playground and makes `namespace_name` the current namespace.

        The current namespace lives in page memory: a reload falls back to the first
        namespace, so the switch is made after the navigation and checked before every question.
        """
        self.page.goto("/playground")
        expect(self.page.get_by_role("heading", name="Playground")).to_be_visible()
        select_domain(self.page, namespace_name)
        expect(self.page.get_by_role("textbox", name="Query")).to_be_enabled(timeout=90_000)

    def new_chat(self) -> None:
        btn = self.page.get_by_role("button", name="New chat")
        if btn.count() and btn.first.is_enabled():
            btn.first.click()
            self.page.wait_for_timeout(2000)
            expect(self.page.get_by_role("textbox", name="Query")).to_be_enabled(timeout=60_000)

    def _rationale(self) -> dict:
        """Fields of the Rationale side panel of the latest answer."""
        self.page.get_by_role("button", name="Show trace").last.click(timeout=15_000)
        panel = self.page.locator(
            'xpath=//*[normalize-space()="Rationale"]/ancestor::*[.//*[normalize-space()="Resolution"]][1]'
        )
        panel.first.wait_for(timeout=20_000)
        self.page.wait_for_timeout(1000)
        text = panel.first.inner_text()
        lines = [x.strip() for x in text.split("\n") if x.strip()]

        def after(label: str) -> str:
            return lines[lines.index(label) + 1] if label in lines and lines.index(label) + 1 < len(lines) else ""

        return {
            "resolution": after("Resolution"),
            "namespace_id": after("Namespace"),
            "model": after("Model"),
            "latency": after("Latency"),
            "confidence": after("Confidence"),
            "text": text,
        }

    def ask(self, question: str, timeout: int, namespace_name: str, namespace_id: str) -> dict:
        """Sends one question; returns the answer text and what the console says about it."""
        current = current_domain(self.page)
        if current != namespace_name:
            raise RuntimeError(f"current namespace is '{current}', not '{namespace_name}': nothing asked")
        n_before = len(self.finished)
        trace_buttons = self.page.get_by_role("button", name="Show trace")
        shown_before = trace_buttons.count()
        self.page.get_by_role("textbox", name="Query").fill(question)
        self.page.get_by_role("button", name="Run query").click()
        end = time.time() + timeout
        while trace_buttons.count() <= shown_before:
            if time.time() > end:
                raise TimeoutError(f"no answer within {timeout}s: {flash_text(self.page)}")
            failed = [r for r in self.finished[n_before:] if r["status"] >= 400]
            if failed:
                raise RuntimeError(f"the runtime answered HTTP {failed[-1]['status']}")
            self.page.wait_for_timeout(1500)
        self.page.wait_for_timeout(1500)
        main_text = self.page.locator("main").inner_text()
        answer = main_text.rsplit(question, 1)[-1].replace("Show trace", "").strip()
        out = {"answer": answer, "tier": None, "tier_label": None}
        rat = self._rationale()
        out["tier_label"] = rat["resolution"]
        out["rationale"] = {k: rat[k] for k in ("resolution", "namespace_id", "model", "latency", "confidence")}
        out["execution_plan"] = rat["text"]
        m = re.search(r"Tier\s*([0-9.]+)", rat["resolution"])
        if m:
            out["tier"] = float(m.group(1))
        if rat["namespace_id"] and rat["namespace_id"] != namespace_id:
            raise RuntimeError(f"answer was resolved in namespace {rat['namespace_id']}, not {namespace_id}")
        net = [r for r in self.finished[n_before:] if r["result"]]
        if net:
            res = net[-1]["result"]
            out["response"] = {
                "tier": res.get("tier"),
                "queryUsed": res.get("queryUsed"),
                "sparqlGenerated": res.get("sparqlGenerated"),
                "resultRows": res.get("resultRows")[:20] if isinstance(res.get("resultRows"), list) else None,
                "sources": [
                    s.get("sourceName") or s.get("title") or s.get("documentName") or s.get("sourceId")
                    for s in (res.get("supportingContent") or [])
                    if isinstance(s, dict)
                ][:10],
            }
            if out["tier"] is None and res.get("tier") is not None:
                out["tier"] = res["tier"]
        return out


# -------------------------------------------------------------- answer checking
def load_questions(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))
