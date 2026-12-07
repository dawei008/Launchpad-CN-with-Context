"""The judgements of the acceptance items, as pure functions over recorded inputs.

No browser, no network, no AWS: each function takes what an item observed (a status
code, an answer, a page's text) and returns what it concludes. The items only gather the
inputs and emit the checks these functions return, so that every pass/fail rule can be
replayed on recorded evidence and is held by a unit test (tests/test_judge.py; the
mutations in tests/run_mutations.py).

A "check" here is a tuple ``(name, ok, detail)`` as taken by ``Item.check``.
"""

from __future__ import annotations

import contextlib
import json
import re
from typing import Any

Check = tuple[str, bool, Any]

# ----------------------------------------------------------------------- answers
# A number that stands by itself: not part of an identifier or code ("P100", "Tent 2P"),
# of a date or time ("2025-01-08", "4:51"), of a path or version ("v1.2", "a/3"). The guards
# name ASCII characters only, so a number next to Chinese text ("超过5%") still counts. A
# comma is a guard too: after "RMB25" was refused, ",278" must not be read as 278. A currency
# code may be glued on either side ("RMB25,278", "14746.5USD").
_CURRENCY = ("RMB", "CNY", "USD")
_NUM = re.compile(
    r"(?:"
    + "|".join(rf"(?<={c})" for c in _CURRENCY)
    + r"|(?<![A-Za-z0-9_.,\-/:]))"
    + r"-?\d[\d,]*(?:\.\d+)?"
    + r"(?:(?="
    + "|".join(_CURRENCY)
    + r")|(?![A-Za-z0-9_/:]|-\d|\.\d))"
)
_LIST_MARK = re.compile(r"[.)]\s")


def numbers_in(text: str) -> list[float]:
    """The numbers an answer states, as whole tokens.

    Left out: digits inside identifiers, dates and times (see ``_NUM``), and the numbering
    of a list — a number of one or two digits that opens a line and is followed by "." or
    ")" and a space. An expected "2" is therefore not satisfied by "2. PENDING" or by
    "Alpine Tent 2P", while "1980. That is the total" still states 1980.
    """
    out = []
    for m in _NUM.finditer(text):
        line_start = text.rfind("\n", 0, m.start()) + 1
        opens_line = not text[line_start : m.start()].strip()
        if opens_line and len(m.group(0)) <= 2 and _LIST_MARK.match(text, m.end()):
            continue
        with contextlib.suppress(ValueError):
            out.append(float(m.group(0).replace(",", "")))
    return out


def check_answer(spec: dict, text: str) -> dict:
    """Compares an answer with a question spec from questions.json."""
    found = numbers_in(text)
    missing_numbers = [n for n in spec.get("numbers", []) if not any(abs(f - n) <= 0.011 for f in found)]
    missing_text = []
    for c in spec.get("contains", []):
        alts = c if isinstance(c, list) else [c]
        if not any(a.lower() in text.lower() for a in alts):
            missing_text.append(c)
    return {
        "ok": not missing_numbers and not missing_text,
        "missing_numbers": missing_numbers,
        "missing_text": missing_text,
    }


# ------------------------------------------------------------------- list answers
def count_items(body: Any, items_key: str | None = None) -> tuple[int | None, str | None]:
    """How many entries a list answer carries: ``(count, why_unknown)``.

    The array under ``items_key`` (the route's own key in the API model: ``namespaces``,
    ``items``, ``proposals``, ``metrics``) if it is there, else the answer itself if it is
    an array, else the only array in the object. Otherwise the count is unknown — never 0
    by guessing — and the second value says why.
    """
    if isinstance(body, list):
        return len(body), None
    if not isinstance(body, dict):
        return None, f"the answer is not a JSON object or array but {type(body).__name__}"
    arrays = {k: v for k, v in body.items() if isinstance(v, list)}
    if items_key in arrays:
        return len(arrays[items_key]), None
    if len(arrays) == 1:
        return len(next(iter(arrays.values()))), None
    if not arrays:
        return None, f"the answer has no array (keys: {sorted(body)[:8]}); expected one under {items_key!r}"
    return None, f"the answer has several arrays ({sorted(arrays)}) and none under {items_key!r}"


# ------------------------------------------------------------------------ item 1
def parse_diff_log(text: str) -> dict:
    """Reads a `cdk diff` log two independent ways, so that one can be checked against the other.

    - ``stacks``: every stack the log has a section for (a line ``Stack <name>``; anything
      after the name on that line is ignored, so a decorated line is still a stack).
    - ``changed``: the stacks whose section does not say "There were no differences".
    - ``reported``: N of the summary line ``Number of stacks with differences: N``; None
      when the log has no such line (an incomplete log).

    And, for each changed stack, what its section says differs:

    - ``resources``: the lines that say what differs (``[~] <type> <rest>``), under whatever
      heading: ``{"change": "~", "type": ..., "resource": "<rest>", "section": "<heading>"}``.
      Under ``Resources`` the rest is ``<path> <logical id>``; under ``Template`` the one
      line is ``Description Description: <old> to <new>``.
    - ``sections``: the headings of its section other than ``Resources`` (the template's own
      description, IAM statements, parameters, outputs, ...).
    - ``unread``: those of them under which no such line was read (a table of IAM
      statements, for one): a difference this reading cannot name.
    - ``omitted``: the changes `cdk diff` says it left out as "likely mangled non-ASCII
      characters", with the stack whose section the notice follows.
    """
    names, changed, resources, sections, omitted = [], [], {}, {}, []
    lines = text.splitlines()
    current, heading = None, "Resources"
    for i, line in enumerate(lines):
        m = re.match(r"^Stack (\S+)", line)
        if m:
            current, heading = m.group(1), "Resources"
            names.append(current)
            following = next((x for x in lines[i + 1 : i + 4] if x.strip()), "")
            if "There were no differences" not in following:
                changed.append(current)
                resources.setdefault(current, [])
                sections.setdefault(current, [])
            continue
        left_out = re.match(r"^Omitted (\d+) changes because they are likely mangled non-ASCII", line)
        if left_out:
            omitted.append({"after stack": current, "changes": int(left_out.group(1))})
            continue
        if "Number of stacks with differences" in line:
            current = None
        if current not in resources:
            continue
        row = re.match(r"^\[([~+-])\] (\S+) (.+)$", line)
        if row:
            found = {"change": row.group(1), "type": row.group(2), "resource": row.group(3).strip()}
            resources[current].append(found if heading == "Resources" else {**found, "section": heading})
        elif re.fullmatch(r"[A-Z][A-Za-z ]*", line):
            heading = line
            if line != "Resources":
                sections[current].append(line)
    unread = {
        stack: [h for h in headings if not any(r.get("section") == h for r in resources[stack])]
        for stack, headings in sections.items()
    }
    m = re.search(r"Number of stacks with differences: (\d+)", text)
    return {
        "stacks": sorted(set(names)),
        "changed": sorted(set(changed)),
        "reported": int(m.group(1)) if m else None,
        "resources": resources,
        "sections": sections,
        "unread": unread,
        "omitted": omitted,
    }


def difference_text(row: dict) -> str:
    """What an allowance is compared with: ``<path> <logical id>`` for a resource, and
    ``<heading>: <type> <rest>`` for a line under another heading, e.g.
    ``Template: Description Description: <old> to <new>``."""
    section = row.get("section")
    return row["resource"] if not section else f"{section}: {row['type']} {row['resource']}"


def unexpected_changes(diff: dict, allowed: list[str]) -> dict:
    """The changed stacks that ``allowed`` does not cover, each with the reason.

    An entry of ``allowed`` is ``<stack regex>`` (the stack may differ in any way) or
    ``<stack regex>=<regex>``: every line that says what differs in the stack has to match the
    second regex (``difference_text``: a resource's ``<path> <logical id>``, or
    ``<heading>: <type> <rest>`` for a line under another heading), and there may be no
    heading under which nothing was read.
    """
    unexpected = {}
    for stack in diff["changed"]:
        whole, by_resource = False, []
        for entry in allowed:
            pattern, _, resource = entry.partition("=")
            if re.search(pattern, stack):
                whole = whole or not resource
                by_resource += [resource] if resource else []
        if whole:
            continue
        if not by_resource:
            unexpected[stack] = "not named as a stack that may differ"
            continue
        rows = (diff.get("resources") or {}).get(stack) or []
        other = (diff.get("unread") or {}).get(stack) or []
        texts = [difference_text(r) for r in rows]
        strangers = [t for t in texts if not any(re.search(a, t) for a in by_resource)]
        if not rows:
            unexpected[stack] = "no line saying what differs was read in its section"
        elif other:
            unexpected[stack] = f"differs under a heading whose lines were not read: {', '.join(other)}"
        elif strangers:
            unexpected[stack] = f"not expected to differ: {', '.join(strangers)}"
    return unexpected


def second_deployment(diff: dict, deployed: list[str], allowed: list[str]) -> list[Check]:
    """Item 1's three checks on a diff log: the two readings agree, the log covers every
    deployed stack, and nothing changed that was not expected to (``allowed``: see
    ``unexpected_changes``)."""
    unexpected = unexpected_changes(diff, allowed)
    missing = sorted(set(deployed) - set(diff["stacks"]))
    differing = {s: [difference_text(r) for r in rows] for s, rows in (diff.get("resources") or {}).items()}
    return [
        (
            "cdk diff log: the summary's number of stacks with differences equals the stacks read as changed",
            diff["reported"] is not None and diff["reported"] == len(diff["changed"]),
            {"summary line says": diff["reported"], "read as changed": diff["changed"]},
        ),
        (
            "cdk diff log covers every deployed stack",
            not missing,
            missing or f"{len(diff['stacks'])} stacks in the log, {len(deployed)} deployed",
        ),
        (
            "cdk diff after deployment: no unexpected difference",
            diff["reported"] is not None and not unexpected,
            {"changed": diff["changed"], "unexpected": unexpected, "resources that differ": differing},
        ),
    ]


# ------------------------------------------------------------------------ item 5
def proposal_classes(text: str) -> list[str]:
    """Class names in the "Proposed classes" table of a proposal page's text.

    The table reads, one cell per line: header ``Class, Origin, Relationships, Attributes,
    Matches``, then for every class its name, its origin and three counts.
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    start = next((i for i, ln in enumerate(lines) if ln.startswith("Proposed classes")), None)
    if start is None:
        return []
    try:
        i = lines.index("Matches", start) + 1
    except ValueError:
        return []
    names = []
    while i + 4 < len(lines) and all(re.fullmatch(r"\d+", x) for x in lines[i + 2 : i + 5]):
        names.append(lines[i])
        i += 5
    return names


def proposal_lists_classes(label: str, text: str) -> tuple[list[str], Check]:
    """The classes of a proposal page and the check that it lists some, consistently with
    the count in its own heading ("Proposed classes (n")."""
    classes = proposal_classes(text)
    m = re.search(r"Proposed classes \((\d+)", text)
    ok = bool(classes) and (m is None or int(m.group(1)) == len(classes))
    detail = {"classes read": classes, "heading": m.group(0) if m else "no 'Proposed classes (n' heading"}
    return classes, (f"{label}: proposal lists classes", ok, detail)


def explorer_names_classes(classes: list[str], explorer_text: str) -> Check:
    """Every class of the accepted proposal must be named in the Explorer's text."""
    missing = [c for c in classes if c.lower() not in explorer_text.lower()]
    return (
        "the Explorer lists the classes of the accepted proposal",
        bool(classes) and not missing,
        {
            "classes of the proposal": classes,
            "not found in the Explorer": missing,
            "explorer text": " ".join(explorer_text.split())[:300],
        },
    )


# ------------------------------------------------------------------------ item 7
MCP_CARRYING_TOOLS = ("describe_schema", "query")  # an empty or a metrics-only answer cannot carry the item


def mcp_call_content(call: dict, query_spec: dict | None = None) -> tuple[bool, str]:
    """Whether one MCP tool call returned the content the tool is for, and why (not).

    Judged on ``call["text"]`` as given — the item passes the untruncated answer. A record
    that was cut (evidence that holds only the start of an answer) is still read as far as it goes:
    for ``describe_schema`` a class named in the cut text is a class named.
    """
    if call.get("is_error"):
        return False, "the call failed: " + (call.get("exception") or call.get("text") or "")[:200]
    text = call.get("text") or ""
    tool = call.get("tool")
    try:
        body = json.loads(text)
        cut = False
    except ValueError:
        body, cut = None, text.lstrip().startswith(("{", "["))
    if tool == "describe_schema":
        if body is not None:
            classes = body.get("classes") if isinstance(body, dict) else None
            named = [c.get("label") or c.get("uri") for c in classes or [] if isinstance(c, dict)]
            named = [n for n in named if n]
        elif cut and re.search(r'"classes"\s*:\s*\[', text):
            # the first label after each class's uri, as far as the record goes
            named = re.findall(r'"uri"\s*:\s*"[^"]+"\s*,\s*"label"\s*:\s*"([^"]+)"', text)[:1]
        else:
            return False, "the answer is not JSON: " + text[:120]
        if not named:
            return False, "no class is named in the answer"
        return True, f"names class {named[0]!r}" + (
            " (read from a record cut short)" if cut else f", {len(named)} in all"
        )
    if tool == "list_metrics":
        metrics = body.get("metrics") if isinstance(body, dict) else None
        if not isinstance(metrics, list):
            return False, "no 'metrics' list in the answer"
        if not metrics:
            return False, "the metrics list is empty"
        return (
            True,
            f"{len(metrics)} metric(s): {metrics[0].get('name') if isinstance(metrics[0], dict) else metrics[0]}",
        )
    if tool == "query":
        if body is None and not cut:
            return False, "the answer is not JSON: " + text[:120]
        verdict = check_answer(query_spec or {}, text)
        if not query_spec or not (query_spec.get("numbers") or query_spec.get("contains")):
            return False, "no reference to compare the answer with"
        if not verdict["ok"]:
            where = " (in a record cut short)" if cut else ""
            return False, f"the reference figures are not in the answer{where}: {verdict}"
        return True, "the answer has the reference figures of question " + str(query_spec.get("id"))
    if body is None:
        return False, "the answer is not JSON: " + text[:120]
    return bool(body), "non-empty JSON answer" if body else "empty answer"


def mcp_item(judged: dict[str, tuple[bool, str]]) -> tuple[Check, dict]:
    """Item 7's pass rule: at least one call that can carry the item (``describe_schema``
    naming a class, or ``query`` with the reference figures) returned usable content.
    ``list_metrics`` is reported but cannot carry the item by itself."""
    usable = [tool for tool, (ok, _why) in judged.items() if ok]
    carrying = [tool for tool in usable if tool in MCP_CARRYING_TOOLS]
    check = (
        "at least one of describe_schema / query returns usable content",
        bool(carrying),
        {tool: why for tool, (_ok, why) in judged.items()},
    )
    notes = {
        "tool calls with usable content": ", ".join(usable) or "none",
        "tool calls without usable content": {tool: why for tool, (ok, why) in judged.items() if not ok},
    }
    return check, notes


# ------------------------------------------------------------------------ item 9
_HEALTHY = {"ok", "healthy", "up", "available", "operational"}
_UNHEALTHY = re.compile(
    r"^(degraded|unhealthy|down|unavailable|unreachable|failed|failing|failure|error|timeout|timed out|unknown|"
    r"not configured|disabled)\b",
    re.I,
)


def health(status_code: int, answer: Any) -> dict:
    """Judges a system-health answer: ``{"ok", "unhealthy", "not_judged"}``.

    Only status values are judged: the top-level ``status`` (anything but a healthy word is
    unhealthy, and so is its absence), and every other string leaf that is a healthy word
    or reads like a status ("degraded", "error: …", "down"). A descriptive string — a
    version, a timestamp, a name — is listed under ``not_judged``, never as unhealthy.
    """
    if status_code != 200:
        return {"ok": False, "unhealthy": [f"HTTP {status_code}"], "not_judged": []}
    if not isinstance(answer, dict) or not answer:
        return {"ok": False, "unhealthy": ["answer=<empty or not an object>"], "not_judged": []}
    unhealthy, not_judged = [], []
    top = answer.get("status")
    if not isinstance(top, str) or top.strip().lower() not in _HEALTHY:
        unhealthy.append(f"status={top!r}")

    def walk(value: Any, path: str) -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                walk(v, f"{path}.{k}" if path else str(k))
        elif isinstance(value, str):
            word = value.strip()
            if word.lower() in _HEALTHY:
                return
            (unhealthy if _UNHEALTHY.match(word) else not_judged).append(f"{path}={value}")
        elif isinstance(value, bool):
            if not value:
                unhealthy.append(f"{path}=false")
        elif value is not None:
            not_judged.append(f"{path}={value}")

    walk({k: v for k, v in answer.items() if k != "status"}, "")
    return {"ok": not unhealthy, "unhealthy": unhealthy, "not_judged": not_judged}


def health_check(status_code: int, answer: Any) -> tuple[Check, list[str]]:
    """Item 9's health check and the fields it did not judge."""
    h = health(status_code, answer)
    check = (
        "system health as reported to the administrator: status ok and every component ok",
        h["ok"],
        h["unhealthy"] or answer,
    )
    return check, h["not_judged"]


def reached_coa(status: int | None, answer: object) -> bool:
    """Whether a request made with a console session got as far as COA. The console answers for
    itself before COA is asked: 401 without a session it vouches for, and its own refusals, which
    carry a code of its own (``data_pages.no_identity``, ``data_pages.cross_site``, ``auth.…``).
    Any other answer, COA's own 403 included, came from COA."""
    if status in (None, 401):
        return False
    code = answer.get("code") if isinstance(answer, dict) else None
    return not (isinstance(code, str) and code.startswith(("data_pages.", "auth.")))


def non_admin_api(reached: bool, res: dict, has_namespace: bool) -> list[Check]:
    """Item 9's direct API checks as the non-admin. ``res`` holds the status codes gathered;
    ``reached`` says whether the non-admin's console session got its requests as far as COA
    (a session the console did not vouch for answers 401 before COA is asked)."""
    checks: list[Check] = [("the non-admin's console session reaches COA's API", bool(reached), res)]
    if not reached:
        return checks
    created = res.get("POST namespaces (create, valid body)")
    checks.append(
        ("API refuses namespace creation by the non-admin with 403 (valid request body)", created == 403, res)
    )
    if has_namespace:
        checks.append(
            (
                "API refuses the non-admin on the admin's namespace (403/404)",
                res.get("GET namespaces/{id}") in (403, 404)
                and res.get("GET namespaces/{id}/sources") in (403, 404)
                and res.get("namespace listed") is False,
                res,
            )
        )
    return checks


_DENIED = re.compile(
    r"not authori[sz]ed|access denied|forbidden|permission|do not have access|not found|unavailable", re.I
)


def opened_by_address(opened: dict, body: str, source_names: list[str]) -> Check:
    """Item 9: a non-admin opening the admin's namespace by its address must be refused.

    Evidence of refusal is required — the API answering 401/403/404 to the request the
    page made, or the page showing its denied state — and no source name may be shown. A
    page that simply has not rendered anything is not evidence.
    """
    # Refused means: the page's last matching request was refused, and none of its matching
    # requests was answered with data (a 2xx that is not an empty list) before or after.
    api_refused = bool(opened.get("seen")) and opened.get("status") in (401, 403, 404) and not opened.get("data_answer")
    answered_with_data = bool(opened.get("data_answer"))
    denied = _DENIED.search(body)
    leaked = [n for n in source_names if n in body]
    return (
        "non-admin opening the namespace by its address is refused (API 401/403/404, or the page's denied state)",
        bool(api_refused or denied) and not leaked and not answered_with_data,
        {
            "API request the page made": opened,
            "denied state on the page": denied.group(0) if denied else None,
            "source names shown": leaked,
            "page text": " ".join(body.split())[:300],
        },
    )


# ----------------------------------------------------------------------- item 10
_BLOCKS = ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")


def policy_status(is_public: bool | None, error_code: str | None) -> tuple[bool | None, str | None]:
    """What a bucket's policy-status read means: ``(public, read_error)``.

    Only "there is no bucket policy" means "not public by policy"; any other failed read
    leaves the answer unknown (None) and is a read error.
    """
    if error_code is None:
        return bool(is_public), None
    if error_code == "NoSuchBucketPolicy":
        return False, None
    return None, error_code


def bucket_ok(block: dict, public: bool | None) -> bool:
    """A bucket is clean when all four public-access blocks are set and its policy is known
    not to be public (unknown is not clean)."""
    return public is False and all(block.get(k) is True for k in _BLOCKS)


_URL_API_ABSENT = "Unable to determine service/operation name"


def function_url_api_absent(answer: dict) -> bool:
    """Whether an answer to a function-URL call is the one a region without that API gives:
    ``AccessDeniedException`` saying the operation could not be determined (as in
    cn-northwest-1), which is not a statement about anyone's permissions."""
    return answer.get("code") == "AccessDeniedException" and _URL_API_ABSENT in (answer.get("message") or "")


def function_urls(control: dict, reads: list[dict]) -> tuple[list[Check], list[str]]:
    """Item 10's reading of ``lambda:ListFunctionUrlConfigs``: ``(checks, read_errors)``.

    ``control`` is the answer to the call on a function name that does not exist; ``reads``
    one answer per function of the deployment. An answer is ``{"function", "code",
    "message", "urls"}`` with ``code`` None when the call succeeded.

    - The API exists (the control gets ``ResourceNotFoundException``): any URL found fails
      "no Lambda function URL"; any other failed read is a read error.
    - The API does not exist in this region: recognised only when the control itself gets
      the "unable to determine" refusal. That is then its own check, with the evidence —
      not a failed read, and not "no function URL": that cannot be known this way, and the
      resource policies are what is inspected instead (:func:`resource_policy_findings`).
      A function answered differently from the control is a read error.
    - Any other answer to the control (a real permission refusal, throttling) is a read
      error, and so is every failed read of a function.
    """
    read_errors: list[str] = []

    def error(answer: dict) -> str:
        return f"lambda:ListFunctionUrlConfigs {answer.get('function')}: {answer.get('code')}: {answer.get('message')}"

    if function_url_api_absent(control):
        same = [r for r in reads if function_url_api_absent(r)]
        read_errors += [error(r) for r in reads if not function_url_api_absent(r) and r.get("code")]
        answered = [r["function"] for r in reads if not r.get("code")]
        check = (
            "Lambda function-URL API is not available in this region: a function that does not exist "
            "gets the same refusal as every function of the deployment",
            len(same) == len(reads) and bool(reads),
            {
                "control call (non-existent function)": control,
                "functions refused the same way": len(same),
                "functions": len(reads),
                "functions that answered although the control was refused": answered,
            },
        )
        return [check], read_errors
    urls = [{"function": r["function"], "auth": u.get("AuthType")} for r in reads for u in r.get("urls") or []]
    if control.get("code") != "ResourceNotFoundException":
        read_errors.append("control call on a non-existent function: " + error(control))
    read_errors += [error(r) for r in reads if r.get("code") and r["code"] != "ResourceNotFoundException"]
    return [("no Lambda function URL on the deployment's functions", not urls, urls)], read_errors


_NARROWING_KEYS = {
    "aws:sourcearn",
    "aws:sourceaccount",
    "aws:principalorgid",
    "aws:principalarn",
    "aws:principalaccount",
    "aws:sourcevpc",
    "aws:sourcevpce",
}


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else [value]


def resource_policy_findings(function: str, policy: dict | None) -> list[dict]:
    """What in a Lambda function's resource policy opens it to everyone or to a function URL.

    For Lambda resource policies only (the document ``lambda:GetPolicy`` returns): the
    rules name Lambda's own action and condition key, and "narrowing" is judged by the
    keys Lambda permissions use. Do not reuse it for IAM, S3 or other policies.

    Flagged, for ``Allow`` statements: a principal ``*`` (or AWS ``*``) without a condition
    that narrows the caller (source ARN or account, principal ARN, account or organisation,
    source VPC or endpoint); the action ``lambda:InvokeFunctionUrl``; a condition on
    ``lambda:FunctionUrlAuthType``. ``policy`` None means the function has no resource
    policy, which is fine.
    """
    findings = []
    for st in _as_list((policy or {}).get("Statement") or []):
        if not isinstance(st, dict) or st.get("Effect") != "Allow":
            continue
        principal = st.get("Principal")
        everyone = principal == "*" or (isinstance(principal, dict) and "*" in _as_list(principal.get("AWS")))
        condition_keys = {
            key.lower()
            for operator in (st.get("Condition") or {}).values()
            if isinstance(operator, dict)
            for key in operator
        }
        actions = [a.lower() for a in _as_list(st.get("Action") or []) if isinstance(a, str)]
        why = []
        if everyone and not condition_keys & _NARROWING_KEYS:
            why.append("principal * without a narrowing condition")
        if "lambda:invokefunctionurl" in actions:
            why.append("action lambda:InvokeFunctionUrl")
        if "lambda:functionurlauthtype" in condition_keys:
            why.append("condition on lambda:FunctionUrlAuthType")
        if why:
            findings.append({"function": function, "sid": st.get("Sid"), "why": why})
    return findings


def resource_policies(rows: list[dict]) -> Check:
    """Item 10: no function's resource policy may open it to everyone or to a function URL.

    ``rows``: one per function, ``{"function", "policy"}`` with ``policy`` None for a
    function without a resource policy, or ``{"function", "read_error"}`` when the policy
    could not be read. A function whose policy was not read is not clean: it is named in
    the detail as "not read" and fails the check.
    """
    not_read = [{"function": r["function"], "not read": r["read_error"]} for r in rows if r.get("read_error")]
    read = [r for r in rows if not r.get("read_error")]
    findings = [f for r in read for f in resource_policy_findings(r["function"], r.get("policy"))]
    with_policy = sum(1 for r in read if r.get("policy"))
    count = f"{len(rows)} functions: {len(read) - with_policy} without a resource policy, {with_policy} with one"
    if not_read:
        count += f", {len(not_read)} not read"
    return (
        "no function resource policy opens a function to everyone or to a function URL",
        bool(rows) and not findings and not not_read,
        (findings + not_read) or count,
    )


def reads_succeeded(read_errors: list[str]) -> Check:
    return ("every read succeeded (an unreadable resource is not counted as clean)", not read_errors, read_errors)


# ---------------------------------------------------------------- query trace history
# Every query serve resolves is recorded and can be listed (docs/cn/interfaces/query-trace-history.md).
# The deployment is judged by what the two read actions answer, not by the flag in
# runtime-config.json: the flag goes away when the switch is fixed to on.


def _question_key(text: object) -> str:
    return " ".join(str(text or "").split()).casefold()[:60]


def trace_history_listing(call: dict, asked: list[str]) -> tuple[list[Check], dict]:
    """Items 6 and 12, as a manager of the namespace: the history answers, and it holds what was just asked.

    ``call`` is what ``auth.session_serve_action`` returned for ``listQueryTraces``; ``asked`` the questions
    this attempt put to the Playground. Two checks, and the facts worth showing beside them.
    """
    answer = call.get("answer")
    error = answer.get("error") if isinstance(answer, dict) else None
    items = answer.get("items") if isinstance(answer, dict) else None
    answered = call.get("http_status") == 200 and isinstance(items, list) and not error
    said = {
        "http_status": call.get("http_status"),
        "error": error,
        "scope": answer.get("scope") if isinstance(answer, dict) else None,
        "records": len(items) if isinstance(items, list) else None,
    }
    if not isinstance(answer, dict):
        said["unreadable answer"] = call.get("text", "")
    recorded = {_question_key(i.get("question")) for i in (items or []) if isinstance(i, dict)}
    found = [q for q in asked if _question_key(q) in recorded]
    checks = [
        ("query trace history is on: listQueryTraces answers for the run's namespace", answered, said),
        (
            "a question asked in this item is in the query trace history",
            answered and bool(found),
            {"asked": len(asked), "found in the history": len(found)},
        ),
    ]
    return checks, {"asked": len(asked), "found": len(found), "scope": said["scope"]}


def trace_history_refused(call: dict) -> Check:
    """Item 9, as the user without any grant: no record of the administrator's namespace comes back.

    A refusal is an HTTP 401/403/404, an error object with one of those codes, or the empty
    list of a caller who may see only their own records. Anything else fails: records, the
    scope of a manager, or an answer that cannot be read.
    """
    answer = call.get("answer")
    status = call.get("http_status")
    said = {"http_status": status}
    if status in (401, 403, 404):
        return ("non-admin gets no query trace of the admin's namespace", True, said)
    if not isinstance(answer, dict):
        said["unreadable answer"] = call.get("text", "")
        return ("non-admin gets no query trace of the admin's namespace", False, said)
    items = answer.get("items")
    said.update(
        error=answer.get("error"),
        status_code=answer.get("statusCode"),
        scope=answer.get("scope"),
        records=len(items) if isinstance(items, list) else None,
    )
    if isinstance(answer.get("error"), str):
        refused = answer.get("statusCode") in (401, 403, 404)
    else:
        refused = items == [] and answer.get("scope") == "own"
    return ("non-admin gets no query trace of the admin's namespace", refused, said)
