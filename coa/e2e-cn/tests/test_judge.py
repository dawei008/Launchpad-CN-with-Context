"""The items' judgements on recorded inputs (lib/judge.py): no browser, no network.

Fixtures under tests/fixtures are recorded outputs of the acceptance tool: an MCP client's
calls (six runs) and the text of proposal pages.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib import judge

FIXTURES = Path(__file__).resolve().parent / "fixtures"
QUESTIONS = json.loads((FIXTURES.parent.parent / "sample-data" / "questions.json").read_text(encoding="utf-8"))
G_EN_3 = next(q for q in QUESTIONS["questions"] if q["id"] == "g-en-3")


def ok_of(checks):
    return [ok for _name, ok, _detail in checks]


# ------------------------------------------------------------------ item 7
def _call(tool, text, is_error=False):
    return {"tool": tool, "text": text, "is_error": is_error}


RECORDED = sorted((FIXTURES / "mcp").glob("*.json"))


def _judged(path):
    out = json.loads(path.read_text(encoding="utf-8"))
    return {c["tool"]: judge.mcp_call_content(c, G_EN_3) for c in out["calls"]}


def test_six_recorded_outputs_are_there():
    assert [p.stem for p in RECORDED] == [
        "tier2-figures-1",
        "tier2-figures-2",
        "tier2-figures-3",
        "tier2-figures-4",
        "tier2-figures-5",
        "tier3-cut-short",
    ]


@pytest.mark.parametrize("path", RECORDED, ids=lambda p: p.stem)
def test_replay_recorded_mcp_outputs(path):
    """The records were cut at 4000 characters; the schema is longer. A class named in the
    cut text is still a class named, and the item passes on a call that can carry it."""
    judged = _judged(path)
    assert judged["describe_schema"][0] is True, judged["describe_schema"]
    assert "cut short" in judged["describe_schema"][1]
    assert judged["list_metrics"][0] is True  # real metrics in every record; it still cannot carry the item
    check, notes = judge.mcp_item(judged)
    assert check[1] is True
    assert "describe_schema" in notes["tool calls with usable content"]


def test_replay_query_verdicts():
    """Five records answer through Tier 2 with the figures; `tier3-cut-short` is a Tier 3
    answer cut short, without them."""
    verdicts = {p.stem: _judged(p)["query"][0] for p in RECORDED}
    assert verdicts == {
        "tier2-figures-1": True,
        "tier2-figures-2": True,
        "tier2-figures-3": True,
        "tier2-figures-4": True,
        "tier2-figures-5": True,
        "tier3-cut-short": False,
    }


def test_untruncated_schema_is_judged_as_json():
    schema = {"classes": [{"uri": "http://coa.amazon.com/x#Orders", "label": "orders"}, {"uri": "u2"}]}
    long_text = json.dumps(schema) + " " * 9000
    assert judge.mcp_call_content(_call("describe_schema", long_text)) == (True, "names class 'orders', 2 in all")


def test_content_that_does_not_count():
    assert judge.mcp_call_content(_call("describe_schema", json.dumps({"classes": []})))[0] is False
    assert judge.mcp_call_content(_call("describe_schema", json.dumps({"classes": [{}]})))[0] is False
    assert judge.mcp_call_content(_call("describe_schema", "I cannot help with that."))[0] is False
    assert judge.mcp_call_content(_call("describe_schema", '{"classes": ['))[0] is False  # cut before any class
    assert judge.mcp_call_content(_call("list_metrics", json.dumps({"metrics": []})))[0] is False
    assert judge.mcp_call_content(_call("list_metrics", json.dumps({"other": 1})))[0] is False
    assert (
        judge.mcp_call_content(_call("query", json.dumps({"answer": "No data available."}), False), G_EN_3)[0] is False
    )
    assert (
        judge.mcp_call_content(_call("query", "PAID 16, PENDING 2, CANCELLED 2", False), G_EN_3)[0] is False
    )  # not JSON
    assert (
        judge.mcp_call_content(_call("query", json.dumps({"rows": "PAID 16 PENDING 2 CANCELLED 2"})), None)[0] is False
    )
    failed = judge.mcp_call_content(_call("query", json.dumps({"rows": "PAID 16 PENDING 2 CANCELLED 2"}), True), G_EN_3)
    assert failed[0] is False and failed[1].startswith("the call failed")


def test_query_with_the_reference_figures_counts():
    answer = {
        "resultRows": [{"status": "PAID", "n": 16}, {"status": "PENDING", "n": 2}, {"status": "CANCELLED", "n": 2}]
    }
    assert judge.mcp_call_content(_call("query", json.dumps(answer)), G_EN_3)[0] is True


def test_metrics_alone_or_nothing_cannot_carry_item_7():
    only_metrics = {
        "describe_schema": (False, "no class is named in the answer"),
        "list_metrics": (True, "2 metric(s)"),
        "query": (False, "the call failed"),
    }
    check, notes = judge.mcp_item(only_metrics)
    assert check[1] is False
    assert notes["tool calls with usable content"] == "list_metrics"
    assert set(notes["tool calls without usable content"]) == {"describe_schema", "query"}
    assert judge.mcp_item({"query": (True, "figures")})[0][1] is True
    assert judge.mcp_item({})[0][1] is False


# ------------------------------------------------------------------ item 9
HEALTH_OK = {
    "status": "ok",
    "dynamodb": "ok",
    "neptuneKg": "ok",
    "opensearch": "ok",
    "ontologyInduction": {"graphStore": "ok", "vectorStore": "ok", "bedrockEmbeddings": "ok", "descriptionLlm": "ok"},
}


def test_health_all_ok():
    check, not_judged = judge.health_check(200, HEALTH_OK)
    assert check[1] is True and not_judged == []


def test_health_one_component_degraded_is_named():
    answer = json.loads(json.dumps(HEALTH_OK))
    answer["status"] = "degraded"
    answer["ontologyInduction"]["vectorStore"] = "error"
    h = judge.health(200, answer)
    assert h["ok"] is False
    assert h["unhealthy"] == ["status='degraded'", "ontologyInduction.vectorStore=error"]


def test_health_component_unhealthy_while_the_top_says_ok():
    answer = json.loads(json.dumps(HEALTH_OK))
    answer["neptuneKg"] = "error: timeout after 15s"
    assert judge.health_check(200, answer)[0][1] is False


def test_health_descriptive_fields_are_not_judged():
    """A version, a timestamp or a name is not a status: recorded, not unhealthy."""
    answer = dict(HEALTH_OK, version="0.3.11", checkedAt="2026-11-28T18:40:00Z", region="cn-northwest-1", latencyMs=42)
    check, not_judged = judge.health_check(200, answer)
    assert check[1] is True
    assert not_judged == ["version=0.3.11", "checkedAt=2026-11-28T18:40:00Z", "region=cn-northwest-1", "latencyMs=42"]


def test_health_needs_a_top_level_status_and_a_200():
    assert judge.health_check(200, {"dynamodb": "ok"})[0][1] is False
    assert judge.health_check(200, dict(HEALTH_OK, status="fine, mostly"))[0][1] is False
    assert judge.health_check(200, {})[0][1] is False
    assert judge.health_check(200, "ok")[0][1] is False
    assert judge.health_check(503, HEALTH_OK)[0][1] is False
    assert judge.health_check(200, dict(HEALTH_OK, ready=False))[0][1] is False


NON_ADMIN_STATUS_CODES = {  # the status codes a user without any grant gets, probe by probe
    "GET namespaces": 200,
    "namespace listed": False,
    "GET namespaces/{id}": 403,
    "GET namespaces/{id}/sources": 403,
    "POST namespaces (create, valid body)": 403,
    "GET roles": 200,
    "GET grants": 403,
}


def test_non_admin_api_on_the_recorded_answers():
    assert ok_of(judge.non_admin_api("token", NON_ADMIN_STATUS_CODES, True)) == [True, True, True]


@pytest.mark.parametrize(
    ("status", "answer", "reached"),
    [
        (200, {"namespaces": []}, True),
        (403, {"message": "User is not authorized to access this resource"}, True),  # COA's own refusal
        (403, None, True),
        (404, {"error": "NamespaceNotFoundError"}, True),
        (401, {"code": "auth.required"}, False),  # no session the console vouches for
        (401, {"message": "Unauthorized"}, False),
        (401, None, False),
        (None, None, False),
        (403, {"code": "data_pages.no_identity", "message": "…"}, False),  # the console refused, COA was not asked
        (403, {"code": "data_pages.cross_site"}, False),
        (503, {"code": "data_pages.unavailable"}, False),
        (403, {"code": 7}, True),
    ],
)
def test_a_refusal_of_the_console_itself_is_not_an_answer_of_coa(status, answer, reached):
    assert judge.reached_coa(status, answer) is reached


def test_non_admin_without_a_token_is_a_failed_check():
    assert ok_of(judge.non_admin_api(None, {}, True)) == [False]
    assert ok_of(judge.non_admin_api("", {}, True)) == [False]


@pytest.mark.parametrize("status", [400, 401, 404, 409, 200, 201, 500, None])
def test_creation_probe_accepts_only_403(status):
    res = dict(NON_ADMIN_STATUS_CODES, **{"POST namespaces (create, valid body)": status})
    assert ok_of(judge.non_admin_api("token", res, True))[1] is False


@pytest.mark.parametrize(
    "change",
    [
        {"GET namespaces/{id}": 200},
        {"GET namespaces/{id}/sources": 200},
        {"namespace listed": True},
        {"namespace listed": None},
    ],
)
def test_namespace_refusal_needs_every_part(change):
    assert ok_of(judge.non_admin_api("token", dict(NON_ADMIN_STATUS_CODES, **change), True))[2] is False


def test_namespace_refusal_is_not_checked_without_a_namespace():
    assert len(judge.non_admin_api("token", NON_ADMIN_STATUS_CODES, False)) == 2


SEEN_403 = {"seen": True, "status": 403, "items": None}
NOT_SEEN = {"seen": False, "status": None, "items": None}


def test_opened_by_address_needs_evidence_of_refusal():
    assert judge.opened_by_address(SEEN_403, "Sources", ["e2e-r5-glue"])[1] is True
    assert judge.opened_by_address(NOT_SEEN, "You do not have access to this namespace.", [])[1] is True
    # nothing rendered, no request seen: not evidence
    assert judge.opened_by_address(NOT_SEEN, "", ["e2e-r5-glue"])[1] is False
    assert judge.opened_by_address(NOT_SEEN, "Sources Loading sources", [])[1] is False
    # the page's request was answered with data
    assert judge.opened_by_address({"seen": True, "status": 200, "items": 2}, "Sources", [])[1] is False


def test_opened_by_address_fails_when_a_source_name_is_shown():
    assert judge.opened_by_address(SEEN_403, "Sources e2e-r5-glue Approved", ["e2e-r5-glue"])[1] is False


# ------------------------------------------------------------------ item 5
@pytest.mark.parametrize(
    ("name", "count"),
    [("structured.txt", 6), ("zh-structured.txt", 3), ("documents.txt", 7)],
)
def test_recorded_proposal_pages(name, count):
    text = (FIXTURES / "proposals" / name).read_text(encoding="utf-8")
    classes, check = judge.proposal_lists_classes("structured", text)
    assert len(classes) == count and check[1] is True


def test_proposal_without_classes_or_with_a_wrong_count_fails():
    assert judge.proposal_lists_classes("x", "Proposed classes (0 classes)\nNo classes.")[1][1] is False
    assert judge.proposal_lists_classes("x", "Loading…")[1][1] is False
    text = (FIXTURES / "proposals" / "documents.txt").read_text(encoding="utf-8")
    assert judge.proposal_lists_classes("x", text.replace("Proposed classes (7", "Proposed classes (8"))[1][1] is False


def test_class_rows_need_numeric_counts():
    table = "Proposed classes (1 classes)\nClass\nOrigin\nRelationships\nAttributes\nMatches\norders\nNovel\n2\n5\n0\n"
    assert judge.proposal_classes(table) == ["orders"]
    assert judge.proposal_classes(table.replace("\n5\n", "\nfive\n")) == []


def test_explorer_must_name_every_class():
    classes = ["customers", "orders", "products"]
    assert judge.explorer_names_classes(classes, "Classes\nCustomers\nOrders\nProducts\n")[1] is True
    missing = judge.explorer_names_classes(classes, "Classes\nCustomers\nOrders\n" + "x" * 500)
    assert missing[1] is False and missing[2]["not found in the Explorer"] == ["products"]
    assert judge.explorer_names_classes([], "Classes\nCustomers\n" + "x" * 500)[1] is False  # nothing to look for


# ------------------------------------------------------------------ item 10
FOUR = {"BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True}


def test_policy_status_reading():
    assert judge.policy_status(False, None) == (False, None)
    assert judge.policy_status(True, None) == (True, None)
    assert judge.policy_status(None, "NoSuchBucketPolicy") == (False, None)
    assert judge.policy_status(None, "AccessDenied") == (None, "AccessDenied")


def test_bucket_is_clean_only_when_everything_is_known_good():
    assert judge.bucket_ok(FOUR, False) is True
    assert judge.bucket_ok(FOUR, True) is False
    assert judge.bucket_ok(FOUR, None) is False  # policy status unreadable: not clean
    assert judge.bucket_ok(dict(FOUR, BlockPublicPolicy=False), False) is False
    assert judge.bucket_ok({"error": "NoSuchPublicAccessBlockConfiguration"}, False) is False


def test_a_failed_read_fails_the_item():
    assert judge.reads_succeeded([])[1] is True
    assert judge.reads_succeeded(["s3:GetBucketLocation b: AccessDenied"])[1] is False


# ------------------------------------------------------------------ item 10: function URLs
# The three answers of lambda:ListFunctionUrlConfigs, as recorded:
#  - cn-northwest-1: the same refusal for every function, for a name
#    that does not exist, and as account administrator — the operation is not in the region;
#  - a region with the API, function without a URL: an empty list; unknown function: 404;
#  - a region with the API, function with a public URL.
ABSENT = {
    "code": "AccessDeniedException",
    "message": "Unable to determine service/operation name to be authorized",
    "urls": [],
}
NOT_FOUND = {
    "code": "ResourceNotFoundException",
    "message": "Function not found: arn:aws:lambda:us-east-1:<ACCOUNT_ID>:function:coa-e2e-no-such-function",
    "urls": [],
}
NO_URL = {"code": None, "message": None, "urls": []}
PUBLIC_URL = {
    "code": None,
    "message": None,
    "urls": [{"FunctionUrl": "https://abc.lambda-url.us-east-1.on.aws/", "AuthType": "NONE"}],
}


def _reads(*answers):
    return [dict(a, function=f"coa-dev-fn{i}") for i, a in enumerate(answers)]


def test_region_without_the_function_url_api():
    checks, errors = judge.function_urls(dict(ABSENT, function="control"), _reads(ABSENT, ABSENT, ABSENT))
    assert errors == []  # not failed reads
    assert len(checks) == 1 and checks[0][1] is True
    assert checks[0][0].startswith("Lambda function-URL API is not available in this region")
    assert checks[0][2]["functions refused the same way"] == 3  # and not "no function URL": that is not known


def test_the_refusal_counts_as_absent_only_with_the_control():
    """The same words for the functions while the control is found/not found the normal way:
    then the API exists and the refusals are failed reads."""
    checks, errors = judge.function_urls(dict(NOT_FOUND, function="control"), _reads(ABSENT, NO_URL))
    assert checks[0][0] == "no Lambda function URL on the deployment's functions" and checks[0][1] is True
    assert len(errors) == 1 and "coa-dev-fn0" in errors[0]


def test_a_real_permission_refusal_is_a_read_error():
    denied = {"code": "AccessDeniedException", "message": "User: arn… is not authorized to perform", "urls": []}
    checks, errors = judge.function_urls(dict(denied, function="control"), _reads(denied, denied))
    assert checks[0][0].startswith("no Lambda function URL")
    assert len(errors) == 3  # the control and both functions


def test_absent_api_but_a_function_answers_differently():
    checks, errors = judge.function_urls(dict(ABSENT, function="control"), _reads(ABSENT, NO_URL))
    assert checks[0][1] is False  # not every function was refused the same way
    throttled = {"code": "TooManyRequestsException", "message": "Rate exceeded", "urls": []}
    checks, errors = judge.function_urls(dict(ABSENT, function="control"), _reads(ABSENT, throttled))
    assert checks[0][1] is False and len(errors) == 1


def test_absent_api_with_no_function_is_not_a_pass():
    assert judge.function_urls(dict(ABSENT, function="control"), [])[0][0][1] is False


def test_region_with_the_function_url_api_judges_the_urls_it_reads():
    checks, errors = judge.function_urls(dict(NOT_FOUND, function="control"), _reads(NO_URL, NO_URL))
    assert (checks[0][1], errors) == (True, [])
    checks, errors = judge.function_urls(dict(NOT_FOUND, function="control"), _reads(NO_URL, PUBLIC_URL))
    assert checks[0][1] is False and checks[0][2] == [{"function": "coa-dev-fn1", "auth": "NONE"}]
    assert errors == []


# ------------------------------------------------------------------ item 10: resource policies
def _policy(*statements):
    return {"Version": "2012-10-17", "Id": "default", "Statement": list(statements)}


APIGW = {  # what an API Gateway integration adds
    "Sid": "apigw",
    "Effect": "Allow",
    "Principal": {"Service": "apigateway.amazonaws.com"},
    "Action": "lambda:InvokeFunction",
    "Resource": "arn:aws-cn:lambda:cn-northwest-1:<ACCOUNT_ID>:function:coa-dev-api",
    "Condition": {"ArnLike": {"AWS:SourceArn": "arn:aws-cn:execute-api:cn-northwest-1:<ACCOUNT_ID>:abc/*/*/*"}},
}
PUBLIC_URL_STATEMENT = {  # what a function URL with AuthType NONE adds
    "Sid": "FunctionURLAllowPublicAccess",
    "Effect": "Allow",
    "Principal": "*",
    "Action": "lambda:InvokeFunctionUrl",
    "Resource": "arn:aws:lambda:us-east-1:<ACCOUNT_ID>:function:f",
    "Condition": {"StringEquals": {"lambda:FunctionUrlAuthType": "NONE"}},
}


def test_ordinary_policies_are_not_flagged():
    assert judge.resource_policy_findings("f", None) == []
    assert judge.resource_policy_findings("f", _policy(APIGW)) == []
    everyone_narrowed = dict(APIGW, Principal="*", Condition={"StringEquals": {"aws:PrincipalOrgID": "o-abc"}})
    assert judge.resource_policy_findings("f", _policy(everyone_narrowed)) == []
    deny = dict(PUBLIC_URL_STATEMENT, Effect="Deny")
    assert judge.resource_policy_findings("f", _policy(deny)) == []


def test_function_url_statement_is_flagged_three_ways():
    found = judge.resource_policy_findings("f", _policy(APIGW, PUBLIC_URL_STATEMENT))
    assert len(found) == 1 and found[0]["sid"] == "FunctionURLAllowPublicAccess"
    assert found[0]["why"] == [
        "principal * without a narrowing condition",
        "action lambda:InvokeFunctionUrl",
        "condition on lambda:FunctionUrlAuthType",
    ]


@pytest.mark.parametrize(
    ("statement", "why"),
    [
        (dict(APIGW, Principal="*", Condition={}), "principal * without a narrowing condition"),
        (dict(APIGW, Principal={"AWS": "*"}, Condition={}), "principal * without a narrowing condition"),
        (dict(APIGW, Principal={"AWS": ["*"]}, Condition={"Bool": {"aws:SecureTransport": "true"}}), "principal *"),
        (dict(APIGW, Action=["lambda:InvokeFunction", "lambda:InvokeFunctionUrl"]), "action lambda:InvokeFunctionUrl"),
        (
            dict(APIGW, Condition={"StringEquals": {"lambda:FunctionUrlAuthType": "AWS_IAM"}}),
            "condition on lambda:FunctionUrlAuthType",
        ),
    ],
)
def test_each_rule_alone(statement, why):
    found = judge.resource_policy_findings("f", _policy(statement))
    assert len(found) == 1 and any(w.startswith(why) for w in found[0]["why"])


def test_a_single_statement_object_is_read_too():
    assert len(judge.resource_policy_findings("f", {"Statement": PUBLIC_URL_STATEMENT})) == 1


def test_resource_policies_check():
    rows = [{"function": f"f{i}", "policy": None} for i in range(40)] + [
        {"function": f"g{i}", "policy": _policy(APIGW)} for i in range(11)
    ]
    check = judge.resource_policies(rows)
    assert check[1] is True
    assert check[2] == "51 functions: 40 without a resource policy, 11 with one"
    bad = judge.resource_policies(rows + [{"function": "h", "policy": _policy(PUBLIC_URL_STATEMENT)}])
    assert bad[1] is False and bad[2][0]["function"] == "h"
    assert judge.resource_policies([])[1] is False  # no function read is not a clean result


def test_the_refusal_must_be_an_access_denied():
    """The phrase alone, under another error code, is not "the API is absent"."""
    other = dict(ABSENT, code="ValidationException")
    assert judge.function_url_api_absent(dict(ABSENT)) is True
    assert judge.function_url_api_absent(other) is False
    checks, errors = judge.function_urls(dict(other, function="control"), _reads(other))
    assert checks[0][0].startswith("no Lambda function URL") and len(errors) == 2


def test_a_function_whose_policy_was_not_read_is_named_and_not_clean():
    rows = [
        {"function": "a", "policy": None},
        {"function": "b", "policy": _policy(APIGW)},
        {"function": "c", "read_error": "AccessDeniedException"},
    ]
    check = judge.resource_policies(rows)
    assert check[1] is False
    assert check[2] == [{"function": "c", "not read": "AccessDeniedException"}]
    assert judge.resource_policies(rows[:2])[2] == "2 functions: 1 without a resource policy, 1 with one"


# ------------------------------------------------------------------ list answers
def test_count_items_of_the_real_answer_shapes():
    """`GET /namespaces` answers {"namespaces": [...]} (list_handler.py), sources and tables
    {"items": [...]}, proposals {"proposals": [...]}, metrics {"metrics": [...]}."""
    assert judge.count_items({"namespaces": [{"namespaceId": "a"}, {"namespaceId": "b"}]}, "namespaces") == (2, None)
    assert judge.count_items({"namespaces": [], "nextToken": "t"}, "namespaces") == (0, None)
    assert judge.count_items({"items": [1, 2, 3], "skippedAssets": 0}, "items") == (3, None)
    assert judge.count_items([1, 2], "items") == (2, None)
    assert judge.count_items({"errors": [], "items": [1]}, "items") == (1, None)
    assert judge.count_items({"only": [1, 2]}, "namespaces") == (2, None)  # the only array stands in


def test_count_items_unknown_says_why():
    count, why = judge.count_items({"errors": [], "rows": [1]}, "items")
    assert count is None and "several arrays (['errors', 'rows'])" in why
    count, why = judge.count_items({"count": 3}, "items")
    assert count is None and "has no array" in why
    count, why = judge.count_items("ok", "items")
    assert count is None and "not a JSON object or array" in why


# ------------------------------------------------------------------ refusals and data answers
def test_a_refusal_after_or_before_data_is_not_a_refusal():
    """The page's last request was refused, but one of its requests was answered with data."""
    mixed = {"seen": True, "status": 403, "items": None, "data_answer": True}
    assert judge.opened_by_address(mixed, "Sources", [])[1] is False
    # even when the page shows its denied state: data did come back
    assert judge.opened_by_address(mixed, "You do not have access to this namespace.", [])[1] is False
    clean = {"seen": True, "status": 403, "items": None, "data_answer": False}
    assert judge.opened_by_address(clean, "Sources", [])[1] is True
    # a 2xx with rows and a denied-looking page: not refused either
    rows = {"seen": True, "status": 200, "items": 2, "data_answer": True}
    assert judge.opened_by_address(rows, "Access denied", [])[1] is False


# ---------------------------------------------------------------- query trace history


def _listing(items=None, **answer):
    body = {"items": items, "scope": "namespace", "statusCode": 200, **answer} if items is not None else answer
    return {"http_status": 200, "answer": body, "text": ""}


ASKED = ["What is the total amount of PAID orders?", "已支付订单的总金额是多少？"]


def test_the_history_holds_what_was_asked():
    items = [{"question": "已支付订单的总金额是多少？"}, {"question": "  what is the TOTAL amount of paid orders? "}]

    checks, facts = judge.trace_history_listing(_listing(items), ASKED)

    assert [ok for _name, ok, _detail in checks] == [True, True]
    assert facts == {"asked": 2, "found": 2, "scope": "namespace"}


@pytest.mark.parametrize(
    ("call", "passed"),
    [
        (_listing([]), [True, False]),  # it answers, and nothing asked is there
        (_listing([{"question": "another question"}]), [True, False]),
        (_listing(error="QueryTraceHistoryDisabled", statusCode=404), [False, False]),  # the switch is off
        (_listing(error="DataSourceUnavailableError", statusCode=502), [False, False]),
        ({"http_status": 502, "answer": None, "text": "<html>Bad Gateway"}, [False, False]),
        ({"http_status": None, "answer": None, "text": "ConnectError"}, [False, False]),
        ({"http_status": 200, "answer": {"items": "none"}, "text": ""}, [False, False]),
    ],
)
def test_a_history_that_is_off_unreadable_or_without_the_questions_does_not_pass(call, passed):
    checks, _facts = judge.trace_history_listing(call, ASKED)

    assert [ok for _name, ok, _detail in checks] == passed


def test_a_question_found_does_not_carry_a_history_that_did_not_answer():
    call = {"http_status": 500, "answer": {"items": [{"question": ASKED[0]}]}, "text": ""}

    assert [ok for _n, ok, _d in judge.trace_history_listing(call, ASKED)[0]] == [False, False]


@pytest.mark.parametrize(
    ("call", "refused"),
    [
        (_listing(error="AccessDeniedError", statusCode=403), True),  # not admitted to the namespace
        (_listing(error="NamespaceNotFoundError", statusCode=404), True),
        ({"http_status": 403, "answer": None, "text": "Forbidden"}, True),
        (_listing([], scope="own"), True),  # admitted, may see only its own: an empty list
        (_listing([], scope="namespace"), False),  # the scope of a manager
        (_listing([{"question": ASKED[0]}], scope="own"), False),  # records came back
        (_listing([{"question": ASKED[0]}]), False),
        (_listing(error="DataSourceUnavailableError", statusCode=502), False),  # no answer is not a refusal
        ({"http_status": 200, "answer": None, "text": "<html>"}, False),
        ({"http_status": None, "answer": None, "text": "ConnectError"}, False),
    ],
)
def test_the_user_without_a_grant_gets_no_record_of_the_administrators_namespace(call, refused):
    name, ok, _detail = judge.trace_history_refused(call)

    assert ok is refused and name == "non-admin gets no query trace of the admin's namespace"
