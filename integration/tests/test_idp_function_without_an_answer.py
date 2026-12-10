"""身份源的管理函数调了、应答没回来（读超时）：只读的动作再问一次，别的动作说清先看函数的日志。

1.0.9 的验收和攒申请的脚本各遇到一次：函数几秒就做完了，操作机上的调用等满 300 秒读超时。
调用方分不清函数做没做：开户、停用、改限额这些动作不自动重发（重发等于做两遍），
报错里要说出函数可能已经做完、日志在哪；查一个账户这样只读的动作重发无害，再问一次。
"""

from __future__ import annotations

import io
import json
from typing import Any

import pytest

from coa_wiring import coa
from lpcoa_acceptance.aws import AwsError, Directory

FUNCTION = "coa3-v3-idp-init"
LOG_GROUP = f"/aws/lambda/{FUNCTION}"


class ReadTimeoutError(Exception):
    """和 botocore 的同名：客户端等满 read_timeout 没有读到应答。"""


class _Lambda:
    """先按 ``failures`` 抛几次，再照常作答；记下每次的动作。"""

    def __init__(self, *failures: Exception, answer: dict[str, Any] | None = None) -> None:
        self.failures = list(failures)
        self.answer = answer if answer is not None else {"username": "u1", "enabled": True}
        self.actions: list[str] = []

    def invoke(self, *, FunctionName: str, Payload: bytes) -> dict[str, Any]:  # noqa: N803
        self.actions.append(json.loads(Payload)["action"])
        if self.failures:
            raise self.failures.pop(0)
        return {"Payload": io.BytesIO(json.dumps(self.answer).encode())}


def _directory(client: _Lambda) -> Directory:
    return Directory(
        lambda_=client,
        secrets=None,
        function=FUNCTION,
        user_secret_prefix="coa3-v3-idp/users/",
        initial_admin_secret="coa3-v3-idp/initial-admin-password",
    )


def _timeout() -> ReadTimeoutError:
    return ReadTimeoutError(f'Read timeout on endpoint URL: "https://lambda/functions/{FUNCTION}/invocations"')


class TestTheAcceptanceDriver:
    def test_a_read_is_asked_once_more_and_answers(self) -> None:
        client = _Lambda(_timeout())

        assert _directory(client).get_user("u1@example.com") == {"username": "u1", "enabled": True}
        assert client.actions == ["get-user", "get-user"]

    def test_a_read_without_an_answer_twice_says_where_to_look(self) -> None:
        client = _Lambda(_timeout(), _timeout())

        with pytest.raises(AwsError) as error:
            _directory(client).get_account("u1")

        assert client.actions == ["get-user", "get-user"]
        assert "没有拿到应答" in str(error.value) and LOG_GROUP in str(error.value)

    @pytest.mark.parametrize(
        ("call", "action"),
        [
            (lambda d: d.disable_user("u1@example.com"), "disable-user"),
            (lambda d: d.delete_user("u1@example.com"), "delete-user"),
            (lambda d: d.delete_account("u1"), "delete-user"),
            (lambda d: d.add_user("u1@example.com"), "add-user"),
        ],
        ids=["disable", "delete-by-email", "delete-by-login", "add"],
    )
    def test_a_change_is_not_sent_again_and_the_error_says_it_may_have_been_done(self, call, action) -> None:
        client = _Lambda(_timeout())

        with pytest.raises(AwsError) as error:
            call(_directory(client))

        assert client.actions == [action]
        text = str(error.value)
        assert "函数可能已经做完" in text and LOG_GROUP in text and action in text

    def test_an_error_the_function_answered_is_not_a_missing_answer(self) -> None:
        client = _Answering()

        with pytest.raises(AwsError) as error:
            _directory(client).get_user("u1@example.com")

        assert client.actions == ["get-user"]
        assert "no such user" in str(error.value) and "没有拿到应答" not in str(error.value)


class _Answering(_Lambda):
    """作答了，答的是函数自己的报错。"""

    def invoke(self, *, FunctionName: str, Payload: bytes) -> dict[str, Any]:  # noqa: N803
        self.actions.append(json.loads(Payload)["action"])
        return {"FunctionError": "Unhandled", "Payload": io.BytesIO(b'{"errorMessage": "no such user"}')}


class TestTheWiringTool:
    def test_a_change_without_an_answer_says_it_may_have_been_done_and_where_the_log_is(self) -> None:
        client = _Lambda(_timeout())

        with pytest.raises(coa.CoaError) as error:
            coa.Initializer(client, FUNCTION, "launchpad").enable()

        assert client.actions == ["enable-service-identity"]
        assert error.value.uncertain is True
        assert "可能已经生效" in str(error.value) and LOG_GROUP in str(error.value)
