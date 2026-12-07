"""Asking COA's authorizer Lambda whether a user may call an API operation (api-auth.md section 3, steps 2-3).

In the China deployment the API's methods are ``AWS_IAM`` and API Gateway asks no authorizer. The entry invokes
the stock authorizer function itself, with the event API Gateway would have sent, and reads the policy it returns.
Results are never cached: the stock API does not cache them either, and handlers rely on per-request values in the
context.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, quote

import aiohttp
from yarl import URL

from .proxying import read_up_to
from .sigv4 import CredentialSource, sign_request

logger = logging.getLogger(__name__)

LAMBDA_SIGNING_NAME = "lambda"
_FUNCTION_ARN_RE = re.compile(
    r"^arn:(?P<partition>aws[a-z-]*):lambda:(?P<region>[a-z0-9-]+):(?P<account>\d{12}):function:"
    r"[A-Za-z0-9_-]{1,64}(?::[A-Za-z0-9_$-]{1,128})?$"
)
_MAX_RESPONSE_BYTES = 256 * 1024


class AuthorizerUnavailableError(Exception):
    """The invocation itself failed (network, permissions, a function error, an unreadable answer)."""


@dataclass(frozen=True, slots=True)
class FunctionArn:
    """The authorizer function, with the partition and account every ``methodArn`` needs."""

    arn: str
    partition: str
    region: str
    account: str

    @classmethod
    def parse(cls, value: str) -> FunctionArn | None:
        """Parse a Lambda function ARN (qualifier allowed); ``None`` if it is not one."""
        match = _FUNCTION_ARN_RE.fullmatch(value.strip())
        if match is None:
            return None
        return cls(value.strip(), match["partition"], match["region"], match["account"])


@dataclass(frozen=True, slots=True)
class AuthorizerQuestion:
    """What the authorizer is asked: an API operation, as API Gateway would describe it."""

    http_method: str
    resource: str
    path: str  # the request path below the stage, percent-escapes as received
    path_parameters: Mapping[str, str]
    query_string: str = ""


@dataclass(frozen=True, slots=True)
class AuthorizerAnswer:
    """The authorizer's decision. ``principal_id`` and ``context`` are only meaningful when ``allowed``."""

    allowed: bool
    principal_id: str = ""
    context: Any = None
    latency_ms: int = 0


def method_arn(*, function: FunctionArn, region: str, api_id: str, stage: str, method: str, path: str) -> str:
    """``arn:<p>:execute-api:<region>:<account>:<api-id>/<stage>/<METHOD>/<path>``.

    Partition and account come from the authorizer function's ARN: the API's invoke URL has neither.
    """
    return f"arn:{function.partition}:execute-api:{region}:{function.account}:{api_id}/{stage}/{method.upper()}{path}"


def authorizer_event(question: AuthorizerQuestion, *, arn: str, authorization: str) -> dict[str, Any]:
    """The REQUEST-authorizer event for ``question``; ``authorization`` is the user's header value, verbatim."""
    query: dict[str, str] | None = None
    if question.query_string:
        # API Gateway's form: decoded names and values, the last value of a repeated name.
        query = dict(parse_qsl(question.query_string, keep_blank_values=True)) or None
    return {
        "type": "REQUEST",
        "methodArn": arn,
        "httpMethod": question.http_method.upper(),
        "resource": question.resource,
        "path": question.path,
        "pathParameters": dict(question.path_parameters) or None,
        "queryStringParameters": query,
        "headers": {"Authorization": authorization},
    }


def read_policy(document: Any, arn: str) -> AuthorizerAnswer:
    """Whether the authorizer's answer is an allow for ``arn``, the method it was asked about.

    Allowed means: one statement, ``Allow``, ``execute-api:Invoke``, a non-empty string ``principalId`` - and
    a ``Resource`` that covers ``arn``, with no ``Condition``.

    The last two are stricter than docs/cn/interfaces/api-auth.md section 3 step 3, which looks at effect and
    action only. API Gateway evaluates the returned policy against the method ARN, so an Allow for another
    API, stage or method does not let its request through there; the entry does the part of that evaluation
    it can do exactly (``*`` and ``?`` wildcards) and refuses what it cannot evaluate (a condition).
    """
    if not isinstance(document, dict):
        return AuthorizerAnswer(False)
    principal = document.get("principalId")
    policy = document.get("policyDocument")
    statements = policy.get("Statement") if isinstance(policy, dict) else None
    if not isinstance(principal, str) or not principal or not isinstance(statements, list) or len(statements) != 1:
        return AuthorizerAnswer(False)
    statement = statements[0]
    if not isinstance(statement, dict):
        return AuthorizerAnswer(False)
    if statement.get("Effect") != "Allow" or statement.get("Action") != "execute-api:Invoke":
        return AuthorizerAnswer(False)
    if "Condition" in statement or "NotResource" in statement:
        return AuthorizerAnswer(False)
    resources = statement.get("Resource")
    if isinstance(resources, str):
        resources = [resources]
    if not isinstance(resources, list) or not any(_covers(resource, arn) for resource in resources):
        return AuthorizerAnswer(False)
    return AuthorizerAnswer(True, principal, document.get("context"))


def _covers(pattern: object, arn: str) -> bool:
    """Whether an IAM resource pattern (``*``: any run of characters, ``?``: any one) matches ``arn`` whole."""
    if not isinstance(pattern, str) or not pattern:
        return False
    expression = "".join(".*" if char == "*" else "." if char == "?" else re.escape(char) for char in pattern)
    return re.fullmatch(expression, arn, flags=re.DOTALL) is not None


class AuthorizerClient:
    """Invokes the authorizer function (``lambda:InvokeFunction``, ``RequestResponse``) with the entry's role."""

    def __init__(
        self,
        *,
        session: aiohttp.ClientSession,
        credentials: Callable[[], CredentialSource],
        endpoint: str,
        region: str,
        timeout_seconds: float,
    ) -> None:
        """Create the client; ``endpoint`` is the Lambda service endpoint of ``region``."""
        self._session = session
        self._credentials = credentials
        self._endpoint = endpoint.rstrip("/")
        self._region = region
        self._timeout = aiohttp.ClientTimeout(total=timeout_seconds, connect=5)

    async def ask(self, function: FunctionArn, event: Mapping[str, Any]) -> AuthorizerAnswer:
        """Invoke the authorizer with ``event``; raise ``AuthorizerUnavailableError`` if no decision came back."""
        loop = asyncio.get_running_loop()
        body = json.dumps(event, separators=(",", ":")).encode("utf-8")
        url = f"{self._endpoint}/2015-03-31/functions/{quote(function.arn, safe='')}/invocations"
        frozen = await loop.run_in_executor(None, self._credentials().get_frozen_credentials)
        headers = sign_request(
            method="POST",
            url=url,
            headers={"Content-Type": "application/json", "X-Amz-Invocation-Type": "RequestResponse"},
            body=body,
            credentials=frozen,
            region=self._region,
            service=LAMBDA_SIGNING_NAME,
        )
        started = loop.time()
        try:
            async with self._session.post(
                URL(url, encoded=True), data=body, headers=headers, timeout=self._timeout, allow_redirects=False
            ) as response:
                payload = await read_up_to(response.content, _MAX_RESPONSE_BYTES)
                status, function_error = response.status, response.headers.get("X-Amz-Function-Error")
        except (TimeoutError, aiohttp.ClientError) as exc:
            logger.error("authorizer_invocation_failed", extra={"fields": {"error": type(exc).__name__}})
            raise AuthorizerUnavailableError from exc
        latency = int((loop.time() - started) * 1000)
        if status != 200 or function_error or len(payload) > _MAX_RESPONSE_BYTES:
            # The payload of a failed invocation can quote the event (the user's token): status and kind only.
            logger.error(
                "authorizer_invocation_failed",
                extra={"fields": {"status": status, "function_error": bool(function_error)}},
            )
            raise AuthorizerUnavailableError
        try:
            document = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            logger.error("authorizer_answer_unreadable", extra={"fields": {"error": type(exc).__name__}})
            raise AuthorizerUnavailableError from exc
        answer = read_policy(document, str(event.get("methodArn", "")))
        return AuthorizerAnswer(answer.allowed, answer.principal_id, answer.context, latency)


def default_lambda_endpoint(region: str) -> str:
    """The Lambda endpoint of ``region``, from botocore's endpoint rules (partition-aware)."""
    import botocore.session

    client = botocore.session.get_session().create_client(
        "lambda",
        region_name=region,
        aws_access_key_id="unused",
        aws_secret_access_key="unused",  # noqa: S106 - endpoint resolution only, nothing is signed with it
    )
    return client.meta.endpoint_url.rstrip("/")
