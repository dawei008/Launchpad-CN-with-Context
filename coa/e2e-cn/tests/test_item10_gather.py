"""Item 10's Lambda reads against a stand-in client (no AWS): what is asked, and how a
failed read is recorded."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from items.item10_security import gather_function_urls, gather_resource_policies
from lib import judge

ABSENT_MESSAGE = "Unable to determine service/operation name to be authorized"


def _error(code, message, operation):
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


class FakeLambda:
    """Answers per function name; an exception instance is raised, anything else returned."""

    def __init__(self, urls=None, policies=None, default_url=None):
        self.urls, self.policies, self.default_url = urls or {}, policies or {}, default_url
        self.url_calls, self.policy_calls = [], []

    def list_function_url_configs(self, FunctionName):  # noqa: N803  (boto3's parameter name)
        self.url_calls.append(FunctionName)
        answer = self.urls.get(FunctionName, self.default_url)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def get_policy(self, FunctionName):  # noqa: N803
        self.policy_calls.append(FunctionName)
        answer = self.policies[FunctionName]
        if isinstance(answer, Exception):
            raise answer
        return answer


CONTROL = "coa-e2e-no-such-function-r6"
NOT_FOUND = _error("ResourceNotFoundException", "Function not found", "ListFunctionUrlConfigs")
REFUSED = _error("AccessDeniedException", ABSENT_MESSAGE, "ListFunctionUrlConfigs")


def test_the_control_is_its_own_call_on_the_name_given():
    lam = FakeLambda(urls={CONTROL: NOT_FOUND}, default_url={"FunctionUrlConfigs": []})
    control, reads = gather_function_urls(lam, ["coa-dev-a", "coa-dev-b"], CONTROL)
    assert lam.url_calls == [CONTROL, "coa-dev-a", "coa-dev-b"]
    assert control == {
        "function": CONTROL,
        "code": "ResourceNotFoundException",
        "message": "Function not found",
        "urls": [],
    }
    assert [r["function"] for r in reads] == ["coa-dev-a", "coa-dev-b"] and all(r["code"] is None for r in reads)
    assert judge.function_urls(control, reads) == (
        [("no Lambda function URL on the deployment's functions", True, [])],
        [],
    )


def test_the_control_may_not_be_a_function_of_the_deployment():
    with pytest.raises(ValueError, match="is a function of the deployment"):
        gather_function_urls(FakeLambda(default_url={"FunctionUrlConfigs": []}), ["coa-dev-a"], "coa-dev-a")


def test_region_without_the_api_as_gathered():
    """Every call, the control included, is refused the same way."""
    lam = FakeLambda(default_url=REFUSED)
    control, reads = gather_function_urls(lam, ["coa-dev-a", "coa-dev-b"], CONTROL)
    assert control["code"] == "AccessDeniedException" and control["message"] == ABSENT_MESSAGE
    checks, errors = judge.function_urls(control, reads)
    assert checks[0][1] is True and checks[0][0].startswith("Lambda function-URL API is not available") and errors == []


def test_a_url_found_and_a_failed_read_are_both_kept():
    public = {"FunctionUrlConfigs": [{"FunctionUrl": "https://x.lambda-url.us-east-1.on.aws/", "AuthType": "NONE"}]}
    throttled = _error("TooManyRequestsException", "Rate exceeded", "ListFunctionUrlConfigs")
    lam = FakeLambda(urls={CONTROL: NOT_FOUND, "coa-dev-a": public, "coa-dev-b": throttled})
    control, reads = gather_function_urls(lam, ["coa-dev-a", "coa-dev-b"], CONTROL)
    assert reads[0]["urls"][0]["AuthType"] == "NONE"
    assert (reads[1]["code"], reads[1]["message"]) == ("TooManyRequestsException", "Rate exceeded")
    checks, errors = judge.function_urls(control, reads)
    assert checks[0][1] is False and len(errors) == 1


POLICY = {
    "Version": "2012-10-17",
    "Statement": [{"Sid": "s", "Effect": "Allow", "Principal": "*", "Action": "lambda:InvokeFunctionUrl"}],
}


def test_policies_as_gathered():
    lam = FakeLambda(
        policies={
            "coa-dev-a": _error("ResourceNotFoundException", "The resource you requested does not exist.", "GetPolicy"),
            "coa-dev-b": {"Policy": json.dumps(POLICY), "RevisionId": "r"},
            "coa-dev-c": _error("AccessDeniedException", "not authorized to perform: lambda:GetPolicy", "GetPolicy"),
        }
    )
    rows, errors = gather_resource_policies(lam, ["coa-dev-a", "coa-dev-b", "coa-dev-c"])
    assert lam.policy_calls == ["coa-dev-a", "coa-dev-b", "coa-dev-c"]
    assert rows == [
        {"function": "coa-dev-a", "policy": None},  # no resource policy: fine
        {"function": "coa-dev-b", "policy": POLICY},
        {"function": "coa-dev-c", "read_error": "AccessDeniedException"},  # not "no policy"
    ]
    assert errors == ["lambda:GetPolicy coa-dev-c: AccessDeniedException"]
    check = judge.resource_policies(rows)
    assert check[1] is False
    assert {"function": "coa-dev-c", "not read": "AccessDeniedException"} in check[2]
    assert any(f.get("sid") == "s" for f in check[2])
