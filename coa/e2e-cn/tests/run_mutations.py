"""Mutation check for the rules the acceptance scripts rest on.

Each mutation removes one rule. A copy of e2e-cn is made in a temporary directory, the
mutation applied to one file of the copy, and the tests named for that file run against
the copy. A mutation that no test notices — or whose text is no longer found exactly once
— is a failure of this script.

    python3 e2e-cn/tests/run_mutations.py            (all; the list waits take about 15 min)
    python3 e2e-cn/tests/run_mutations.py judge      (one group: waits | judge | evidence | flows | gather | session)
    python3 e2e-cn/tests/run_mutations.py M2 J7      (only these)

On a shared host (HEAVY_RUN names its queue script) the whole check runs under that script's
memory cap: it starts itself again through tools/check/via-heavy-run.sh, once. Each run in a
copy has the repository's ten-minute limit for one test.

Groups:
  waits     lib/ui.py, against tests/test_table_wait.py (browser, simulated pages). `one-row-rule` waits
            as a simpler rule would: one body row, no "Loading", twice half a second apart.
  judge     lib/judge.py — the pass/fail rules of items 1, 5, 7, 9, 10 and the answer check —
            against the unit tests that replay recorded inputs.
  evidence  lib/evidence.py — attempts and the summary.
  flows     items/flows.py — the rerun branches driven on a stand-in console.
  gather    items/item10_security.py — the Lambda reads, against a stand-in client.
  session   lib/auth.py — the calls made with the console's session and the look for a token in the
            browser, against the simulated console of tests/test_sign_in.py (browser).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
REPOSITORY = HERE.parent.parent

# Each mutation is a short pytest run of its own, several hundred in all. On a shared host
# they belong under the queue script's memory cap (HEAVY_RUN), and one cap for the whole
# check is enough: the script starts itself again, once, through the helper that the
# repository's other entry points use, and every run below inherits it.
VIA_HEAVY_RUN = REPOSITORY / "tools" / "check" / "via-heavy-run.sh"
STARTED_AGAIN = "E2E_MUTATIONS_STARTED_AGAIN"
# What gives the copy the repository's ten-minute limit for one test: the setting, and the
# file that enforces it where the interpreter has no pytest-timeout.
TIME_LIMIT_FILES = ("pytest.ini", "conftest.py")

# (id, what it removes, text to find in the group's file, replacement)
WAITS = [
    ("M1", 'a "-" row counts as a row again', '_PLACEHOLDER_CELLS = {"", "-", "–", "—"}', '_PLACEHOLDER_CELLS = {""}'),
    (
        "M2",
        '"something says there are rows" is ignored',
        "must_have_rows = bool(known_items) or bool(shown)",
        "must_have_rows = False",
    ),
    (
        "M3",
        "every empty state accepted after 0.5 s",
        "needed = _EMPTY_STABLE_SECONDS[(kind, answered_empty)]",
        "needed = 0.5",
    ),
    (
        "M4",
        "a failed list request is not an error",
        '    if not 200 <= last["status"] < 300:',
        "    if False:",
    ),
    (
        "M5",
        "table_names: no table read while the counts disagree is not an error",
        "        if not agree and not found:\n            raise RuntimeError(",
        "        if False:\n            raise RuntimeError(",
    ),
    (
        "M6",
        'every answer treated as "answered empty"',
        "answered_empty = request_seen and known_items == 0",
        "answered_empty = True",
    ),
    (
        "M7",
        "the count the page shows is ignored",
        "shown = expected() if expected else None",
        "shown = None",
    ),
    (
        "M8",
        "the request's item count is ignored",
        'known_items = listing.get("items") if request_seen else None',
        "known_items = None",
    ),
    (
        "M9",
        "placeholder without a request: 3 s instead of 10 s",
        '("placeholder", False): 10.0',
        '("placeholder", False): 3.0',
    ),
    (
        "M10",
        "placeholder with an empty answer: 1 s instead of 3 s",
        '("placeholder", True): 3.0',
        '("placeholder", True): 1.0',
    ),
    (
        "M11",
        'data rows accepted while a "Loading" row is present',
        '            and table.first.get_by_text(re.compile(r"^\\s*Loading")).count() == 0\n        )\n        shown',
        "        )\n        shown",
    ),
    (
        "M12",
        "never-loaded returns False instead of raising",
        '    raise RuntimeError(\n        f"{what} did not finish loading within',
        '    return False\n    raise RuntimeError(\n        f"{what} did not finish loading within',
    ),
    (
        "M13",
        "table_names: no agreement loop",
        "            if agree or time.time() > end:\n                break",
        "            break",
    ),
    (
        "M14",
        "the page's own document is taken for the API answer",
        '            and resp.request.resource_type in ("fetch", "xhr")\n',
        "",
    ),
    (
        "M18",
        "an answer that is not JSON is taken for the list answer",
        '            and (resp.status >= 400 or "json" in (resp.headers.get("content-type") or "").lower())\n',
        "",
    ),
    (
        "M15",
        "an error row is an empty-state row",
        "                    if message and _ERROR_ROW.search(message_text):",
        "                    if False:",
    ),
    (
        "M19",
        "the first answer of a list asked more than once decides",
        "    last = answers[-1]",
        "    last = answers[0]",
    ),
    (
        "M20",
        "a list read does not wait for further answers",
        "            if (now - quiet_since) * 1000 >= SETTLE_QUIET_MS or (now - first) * 1000 >= SETTLE_MAX_MS:",
        "            if True:",
    ),
    (
        "M21",
        "an unreadable last answer is not replaced by an earlier readable one",
        "    if bodies[chosen] is None:",
        "    if False:",
    ),
    (
        "M22",
        "an answer with data before or after a refusal is not noticed",
        '    data_answer = any(200 <= a["status"] < 300 and a["items"] != 0 for a in answers)',
        "    data_answer = False",
    ),
    (
        "M23",
        "the response listener is never removed",
        '        page.remove_listener("response", keep)',
        "        pass",
    ),
    (
        "M24",
        "only the last answer is recorded in the list read",
        'record.update(api_response_seen=True, status=last["status"], path=last["path"], answers=answers)',
        'record.update(api_response_seen=True, status=last["status"], path=last["path"], answers=answers[-1:])',
    ),
    (
        "M17",
        "proposals: rows fewer than the heading is not an error",
        "        if shown is not None and shown != len(out) and not (out and more_pages()):",
        "        if False:",
    ),
    (
        "one-row-rule",
        "a simpler rule: one body row, no 'Loading', twice half a second apart",
        "            data, message, message_text = _body_rows(table)\n            if data:",
        "            data, message, message_text = _body_rows(table)\n"
        '            if table.first.locator("tbody tr").count() >= 1:',
    ),
]


JUDGE = [
    ("J1", "creation probe: 400 accepted again", "created == 403, res)", "created in (400, 403), res)"),
    (
        "J2",
        "the non-admin token check is dropped",
        "(\"the non-admin's console session reaches COA's API\", bool(reached), res)",
        "(\"the non-admin's console session reaches COA's API\", True, res)",
    ),
    (
        "J3",
        "unhealthy components are ignored",
        "(unhealthy if _UNHEALTHY.match(word) else not_judged).append",
        "not_judged.append",
    ),
    (
        "J4",
        "the top-level health status is not judged",
        "    if not isinstance(top, str) or top.strip().lower() not in _HEALTHY:",
        "    if False:",
    ),
    ("J5", "health: a non-200 answer is judged like a 200", "    if status_code != 200:", "    if False:"),
    (
        "J6",
        "health: a descriptive string counts as unhealthy again",
        "(unhealthy if _UNHEALTHY.match(word) else not_judged).append",
        "unhealthy.append",
    ),
    (
        "J7",
        "opened by address: no evidence of refusal needed",
        "bool(api_refused or denied) and not leaked and not answered_with_data,",
        "not leaked and not answered_with_data,",
    ),
    (
        "J8",
        "opened by address: a shown source name is ignored",
        "bool(api_refused or denied) and not leaked and not answered_with_data,",
        "bool(api_refused or denied) and not answered_with_data,",
    ),
    (
        "J9",
        "the namespace refusal ignores whether the namespace is listed",
        '                and res.get("GET namespaces/{id}/sources") in (403, 404)\n'
        '                and res.get("namespace listed") is False,\n',
        '                and res.get("GET namespaces/{id}/sources") in (403, 404),\n',
    ),
    ("J10", "Explorer check always true", "        bool(classes) and not missing,", "        True,"),
    (
        "J11",
        "Explorer check passes with no class to look for",
        "        bool(classes) and not missing,",
        "        not missing,",
    ),
    (
        "J12",
        "proposal: the heading's count is not compared",
        "    ok = bool(classes) and (m is None or int(m.group(1)) == len(classes))",
        "    ok = bool(classes)",
    ),
    (
        "J13",
        "proposal: no class is fine",
        "    ok = bool(classes) and (m is None or int(m.group(1)) == len(classes))",
        "    ok = True",
    ),
    (
        "J14",
        "class rows: the counts need not be numbers",
        'all(re.fullmatch(r"\\d+", x) for x in lines[i + 2 : i + 5])',
        "True",
    ),
    (
        "J15",
        "item 1: the summary is not reconciled with the stacks read as changed",
        '            diff["reported"] is not None and diff["reported"] == len(diff["changed"]),',
        '            diff["reported"] is not None,',
    ),
    (
        "J16",
        "item 1: the log need not cover every deployed stack",
        "            not missing,\n            missing or",
        "            True,\n            missing or",
    ),
    (
        "J17",
        "item 1: an unexpected change passes",
        '            diff["reported"] is not None and not unexpected,',
        '            diff["reported"] is not None,',
    ),
    (
        "J18",
        "item 1: a log without its summary line passes the difference check",
        '            diff["reported"] is not None and not unexpected,',
        "            not unexpected,",
    ),
    (
        "J18a",
        "item 1: an allowance for some resources of a stack covers the whole stack",
        "                whole = whole or not resource",
        "                whole = True",
    ),
    (
        "J18b",
        "item 1: a resource nobody named may differ in an expected stack",
        "        elif strangers:",
        "        elif False:",
    ),
    (
        "J18c",
        "item 1: an expected stack may differ outside its resources",
        "        elif other:",
        "        elif False:",
    ),
    (
        "J18d",
        "item 1: an expected stack in which no resource line was read passes",
        "        if not rows:",
        "        if False:",
    ),
    (
        "J18e",
        "item 1: resource entries for one stack do not add up",
        "                by_resource += [resource] if resource else []",
        "                by_resource = [resource] if resource else []",
    ),
    (
        "J18h",
        "item 1: a line under another heading is compared without its heading",
        "    return row[\"resource\"] if not section else f\"{section}: {row['type']} {row['resource']}\"",
        '    return row["resource"]',
    ),
    (
        "J18f",
        "item 9: a refusal by the console itself counts as an answer of COA",
        '    return not (isinstance(code, str) and code.startswith(("data_pages.", "auth.")))',
        "    return True",
    ),
    (
        "J18g",
        "item 9: a request the console answered 401 counts as having reached COA",
        "    if status in (None, 401):\n        return False\n    code = answer.get",
        "    if status is None:\n        return False\n    code = answer.get",
    ),
    ("J19", "item 10: read errors do not fail the item", "not read_errors, read_errors)", "True, read_errors)"),
    (
        "J20",
        "item 10: an unreadable policy status means not public",
        "    return None, error_code",
        "    return False, None",
    ),
    (
        "J21",
        "item 10: an unknown policy status is clean",
        "    return public is False and all(",
        "    return public is not True and all(",
    ),
    ("J22", "item 7: an empty metrics list is usable", "        if not metrics:\n", "        if False:\n"),
    (
        "J23",
        "item 7: list_metrics can carry the item",
        'MCP_CARRYING_TOOLS = ("describe_schema", "query")',
        'MCP_CARRYING_TOOLS = ("describe_schema", "query", "list_metrics")',
    ),
    ("J24", "item 7: a schema naming no class is usable", "        if not named:\n", "        if False:\n"),
    ("J25", "item 7: a failed call is judged by its text", '    if call.get("is_error"):', "    if False:"),
    (
        "J26",
        "item 7: a query answer without the figures is usable",
        '        if not verdict["ok"]:',
        "        if False:",
    ),
    (
        "J27",
        "item 7: a schema record cut short is 'not JSON' again",
        "        elif cut and re.search(r'\"classes\"\\s*:\\s*\\[', text):",
        "        elif False:",
    ),
    ("J28", "answers: a comma no longer guards a number", r"|(?<![A-Za-z0-9_.,\-/:]))", r"|(?<![A-Za-z0-9_.\-/:]))"),
    (
        "J29",
        "answers: list numbering counts as a number",
        "        if opens_line and len(m.group(0)) <= 2 and _LIST_MARK.match(text, m.end()):",
        "        if False:",
    ),
    (
        "J30",
        "answers: any number opening a line is list numbering",
        "        if opens_line and len(m.group(0)) <= 2 and _LIST_MARK.match(text, m.end()):",
        "        if opens_line and _LIST_MARK.match(text, m.end()):",
    ),
    (
        "J31",
        "item 10: any AccessDenied counts as 'the function-URL API is absent'",
        ' and _URL_API_ABSENT in (answer.get("message") or "")',
        "",
    ),
    (
        "J32",
        "item 10: the absent-API check passes whatever the functions answered",
        "            len(same) == len(reads) and bool(reads),",
        "            True,",
    ),
    (
        "J33",
        "item 10: with the API absent, other failed reads are not errors",
        '    read_errors += [error(r) for r in reads if not function_url_api_absent(r) and r.get("code")]',
        "    read_errors += []",
    ),
    (
        "J34",
        "item 10: a function URL found does not fail",
        "not urls, urls)], read_errors",
        "True, urls)], read_errors",
    ),
    (
        "J35",
        "item 10: an unexpected answer to the control call is not an error",
        '    if control.get("code") != "ResourceNotFoundException":',
        "    if False:",
    ),
    (
        "J36",
        "item 10: failed function-URL reads are dropped where the API exists",
        '    read_errors += [error(r) for r in reads if r.get("code") and r["code"] != "ResourceNotFoundException"]',
        "    read_errors += []",
    ),
    (
        "J37",
        "item 10: a policy for everyone is not flagged",
        "        if everyone and not condition_keys & _NARROWING_KEYS:",
        "        if False:",
    ),
    (
        "J38",
        "item 10: a narrowing condition does not excuse a policy for everyone",
        "        if everyone and not condition_keys & _NARROWING_KEYS:",
        "        if everyone:",
    ),
    (
        "J39",
        "item 10: lambda:InvokeFunctionUrl is not flagged",
        '        if "lambda:invokefunctionurl" in actions:',
        "        if False:",
    ),
    (
        "J40",
        "item 10: a lambda:FunctionUrlAuthType condition is not flagged",
        '        if "lambda:functionurlauthtype" in condition_keys:',
        "        if False:",
    ),
    (
        "J41",
        "item 10: Deny statements are judged like Allow",
        '        if not isinstance(st, dict) or st.get("Effect") != "Allow":',
        "        if not isinstance(st, dict):",
    ),
    (
        "J42",
        "item 10: the resource-policy check always passes",
        "        bool(rows) and not findings and not not_read,",
        "        True,",
    ),
    (
        "J43",
        "item 10: no function read is a clean result",
        "        bool(rows) and not findings and not not_read,",
        "        not findings and not not_read,",
    ),
    (
        "J47",
        "opened by address: data answered beside a refusal is ignored",
        "bool(api_refused or denied) and not leaked and not answered_with_data,",
        "bool(api_refused or denied) and not leaked,",
    ),
    (
        "M16",
        "the first array of the answer is the list",
        "    if len(arrays) == 1:\n        return len(next(iter(arrays.values()))), None",
        "    if arrays:\n        return len(next(iter(arrays.values()))), None",
    ),
    (
        "J44",
        "the function-URL refusal counts as 'absent' whatever its error code",
        'answer.get("code") == "AccessDeniedException" and _URL_API_ABSENT',
        "_URL_API_ABSENT",
    ),
    (
        "J45",
        "item 10: a function whose policy was not read is clean",
        "        bool(rows) and not findings and not not_read,",
        "        bool(rows) and not findings,",
    ),
    (
        "J46",
        "list answers: the route's own key is not looked at",
        "    if items_key in arrays:\n        return len(arrays[items_key]), None\n",
        "",
    ),
]

EVIDENCE = [
    (
        "E1",
        "an attempt is not recorded when it starts",
        '        self.write()\n        self.status, self.reason = NOT_RUN, "not started"',
        '        self.status, self.reason = NOT_RUN, "not started"',
    ),
    (
        "E2",
        "the summary is ok when any item passed",
        '"ok": all(r["status"] == PASS for r in rows) and',
        '"ok": any(r["status"] == PASS for r in rows) and',
    ),
    (
        "E3",
        "an expected item without a result is left out of the summary",
        "        if not path.exists():\n            rows.append(",
        "        if not path.exists():\n            continue\n            rows.append(",
    ),
    (
        "E4",
        "earlier attempts are forgotten",
        '        attempts = [a for a in self.history if a.get("attempt") != self.attempt] + [this]',
        "        attempts = [this]",
    ),
    (
        "E5",
        "an unfinished attempt reads like any other status",
        '        if r["status"] == STARTED:',
        "        if False:",
    ),
    (
        "E6",
        "a stand-alone item resets what the summary is about",
        '            expected = old.get("expected_items") or None',
        "            expected = None",
    ),
    (
        "E7",
        "a stand-alone item overwrites the deployment's address in the summary",
        '            base_url = old.get("base_url") or base_url',
        "            base_url = base_url",
    ),
    (
        "E8",
        "the summary has no attempt times",
        '                        "started": a.get("started"),',
        '                        "started": None,',
    ),
    (
        "E9",
        "a failing result outside the expected items does not count",
        ' and not [o for o in outside if o["status"] != PASS],',
        ",",
    ),
    (
        "E10",
        "an unreadable result outside the expected items is ignored",
        '            outside.append({"item": n, "status": "unreadable", "reason": "result.json could not be read"})',
        "            pass",
    ),
]

_RERUN_CHECK = "        classes, check = judge.proposal_lists_classes(label, text)\n"
_RERUN_STORE = '        state.set(done_key, {"href": done["href"], "classes": classes})'
_LANGUAGE_CHECK = '    it.check("namespace shows the chosen language", shows_language, f"looked for ({language})")\n'

FLOWS = [
    (
        "F1",
        "item 5 rerun: the class check is not made",
        _RERUN_CHECK + "        it.check(*check)\n" + _RERUN_STORE,
        _RERUN_CHECK + _RERUN_STORE,
    ),
    (
        "F2",
        "item 3: a namespace that fails its checks is handed on",
        "    if not (active and shows_language):\n        raise AssertionError(",
        "    if False:\n        raise AssertionError(",
    ),
    (
        "F3",
        "item 3: the language shown is not judged",
        _LANGUAGE_CHECK + "    if not (active and shows_language):",
        "    if not active:",
    ),
    (
        "F4",
        "item 7: a sign-in is tried although nothing named the client to sign in at",
        '    if not ep["mcp_client_id"]:',
        "    if False:",
    ),
]

GATHER = [
    (
        "G1",
        "item 10 gathering: a failed policy read counts as 'no policy'",
        '            if code == "ResourceNotFoundException":  # the function has no resource policy',
        "            if True:",
    ),
    (
        "G2",
        "item 10 gathering: no control call, the first function stands in",
        "    return url_configs(control_name), [url_configs(f) for f in functions]",
        "    return url_configs(functions[0]), [url_configs(f) for f in functions]",
    ),
    (
        "G3",
        "item 10 gathering: a failed URL read is recorded as an empty answer",
        '            return {"function": function, "code": err["Code"], "message": err.get("Message", ""), "urls": []}',
        '            return {"function": function, "code": None, "message": None, "urls": []}',
    ),
]

# The calls made with the console's session (the browser holds no token).
SESSION = [
    (
        "S1",
        "a session request may go to any address",
        '    if not target.startswith(cfg.browser_url + "/"):',
        "    if False:",
    ),
    (
        "S2",
        "a session request never carries the data pages' header",
        "  if (marked) headers[header] = '1';",
        "",
    ),
    (
        "S3",
        "the header is sent even when the check asks for a request without it",
        "  if (marked) headers[header] = '1';",
        "  headers[header] = '1';",
    ),
    ("S4", "the request is made without the session cookie", "credentials: 'same-origin'", "credentials: 'omit'"),
    (
        "S5",
        "the answer of the runtime is not read from its event stream",
        '        if line.startswith("data: "):',
        "        if False:",
    ),
    (
        "S6",
        "a token in the page's storage is not seen",
        "              if (token.test(store.getItem(key) || '')) found.push(name + ':' + key);",
        "",
    ),
    (
        "S7",
        "a token in a cookie a script can read is not seen",
        "            if (token.test(part)) found.push('cookie:' + part.split('=')[0].trim());",
        "",
    ),
    (
        "S8",
        "anything of three dotted parts counts as a token",
        r'_TOKEN_SHAPED = r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}"',
        '_TOKEN_SHAPED = r"."',
    ),
]
_SESSION_TESTS = [
    "test_sign_in.py::test_a_check_beside_the_page_is_made_by_the_signed_in_page_with_its_session_and_no_token",
    "test_sign_in.py::test_a_request_that_changes_something_carries_the_data_pages_header_unless_told_not_to",
    "test_sign_in.py::test_without_a_console_session_the_same_request_is_refused",
    "test_sign_in.py::test_a_session_request_never_leaves_the_consoles_address",
    "test_sign_in.py::test_a_token_a_script_could_read_is_found",
]

# group -> (file the mutations apply to, test files that must notice them, mutations)
GROUPS = {
    "waits": ("lib/ui.py", ["test_table_wait.py"], WAITS),
    "judge": ("lib/judge.py", ["test_judge.py", "test_answer_check.py", "test_item01_diff.py"], JUDGE),
    "evidence": ("lib/evidence.py", ["test_evidence.py"], EVIDENCE),
    "flows": ("items/flows.py", ["test_flows_judgements.py"], FLOWS),
    "gather": ("items/item10_security.py", ["test_item10_gather.py"], GATHER),
    "session": ("lib/auth.py", _SESSION_TESTS, SESSION),
}


def under_the_cap() -> None:
    """Start this script again through the queue script's helper, once, when HEAVY_RUN is set."""
    if not os.environ.get("HEAVY_RUN") or os.environ.get(STARTED_AGAIN):
        return
    os.environ[STARTED_AGAIN] = "1"
    sys.stdout.flush()
    os.execv(VIA_HEAVY_RUN, [str(VIA_HEAVY_RUN), sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]])


def copy_for_a_mutation(tmp: str) -> Path:
    """A copy of e2e-cn to mutate and test, with the repository's time limit for one test."""
    copy = Path(tmp) / "e2e-cn"
    shutil.copytree(HERE, copy, ignore=shutil.ignore_patterns("evidence", "__pycache__", ".pytest_cache"))
    for name in TIME_LIMIT_FILES:
        shutil.copy(REPOSITORY / name, copy / name)
    return copy


def main() -> int:
    wanted = set(sys.argv[1:])
    survivors, missing = [], []
    for group, (target, tests, mutations) in GROUPS.items():
        source = (HERE / target).read_text(encoding="utf-8")
        for ident, what, old, new in mutations:
            if wanted and ident not in wanted and group not in wanted:
                continue
            if source.count(old) != 1:
                missing.append(ident)
                print(
                    f"{ident}: NOT APPLIED — the text to mutate occurs {source.count(old)} times in {target}",
                    flush=True,
                )
                continue
            with tempfile.TemporaryDirectory(prefix="e2e-mut-") as tmp:
                copy = copy_for_a_mutation(tmp)
                (copy / target).write_text(source.replace(old, new), encoding="utf-8")
                loads = subprocess.run([sys.executable, "-m", "py_compile", str(copy / target)], capture_output=True)
                if loads.returncode != 0:  # a mutation that breaks the file proves nothing
                    missing.append(ident)
                    print(f"{ident}: NOT VALID — the mutated {target} does not compile", flush=True)
                    continue
                r = subprocess.run(
                    [sys.executable, "-m", "pytest", *[str(copy / "tests" / t) for t in tests], "-q", "-x"]
                    + ["-p", "no:cacheprovider"],
                    capture_output=True,
                    text=True,
                    cwd=copy,
                )
            failed = [ln.split("::")[-1].split(" ")[0] for ln in r.stdout.splitlines() if ln.startswith("FAILED")]
            if r.returncode == 0:
                survivors.append(ident)
                print(f"{ident}: SURVIVES — {what}", flush=True)
            else:
                print(f"{ident}: caught by {failed[0] if failed else 'an error at collection'} — {what}", flush=True)
    print(f"survivors: {survivors or 'none'}; not applied: {missing or 'none'}")
    return 1 if survivors or missing else 0


if __name__ == "__main__":
    under_the_cap()
    sys.exit(main())
