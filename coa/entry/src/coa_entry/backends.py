"""Backends that appear after the entry is deployed, read from SSM at run time (interfaces/entry-contract.md).

The entry is deployed in phase 1; the private API and the two runtimes exist only after phase 2 has written their
addresses to three parameters. Until a parameter exists its path prefix answers 503.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from urllib.parse import urlsplit

from .authorizer import FunctionArn

logger = logging.getLogger(__name__)

API_INVOKE_URL = "api-invoke-url"
SERVE_RUNTIME_ARN = "serve-runtime-arn"
MCP_RUNTIME_ARN = "mcp-runtime-arn"
# IAM-authenticated API and downloads by ticket (docs/cn/interfaces/api-auth.md section 7.4).
AUTHORIZER_FUNCTION_ARN = "authorizer-function-arn"
DOWNLOAD_BUCKET_PREFIX = "download-bucket-"
DOWNLOAD_STORES = ("ontology", "metric")

_EXECUTE_API_HOST_RE = re.compile(
    # <api-id>.execute-api.<region>.<the partition's DNS suffix>; the VPC-endpoint form has ".vpce." after the
    # region and a host label that is not an API id. The suffix is not spelled out: it differs per partition.
    r"^(?P<api_id>[a-z0-9]{6,32})\.execute-api\.(?P<region>[a-z0-9-]+)\.(?!vpce\.)[a-z0-9-]+(?:\.[a-z0-9-]+)+$"
)
_STAGE_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")

_RUNTIME_ARN_RE = re.compile(r"^arn:[a-z0-9-]+:bedrock-agentcore:(?P<region>[a-z0-9-]+):\d{12}:runtime/[A-Za-z0-9_-]+$")

ParameterReader = Callable[[list[str]], Mapping[str, str]]
"""Blocking function: names -> values of the parameters that exist (missing names are simply absent)."""


@dataclass(frozen=True, slots=True)
class Backends:
    """One consistent view of the registered backends. ``None`` means "not registered (yet)"."""

    api_invoke_url: str | None = None
    serve_runtime_arn: str | None = None
    mcp_runtime_arn: str | None = None
    ca_certificate_pem: str | None = None
    # Only read in entry-iam mode; ``None`` otherwise.
    authorizer: FunctionArn | None = None
    api_gateway: ApiGateway | None = None
    download_buckets: Mapping[str, str] = MappingProxyType({})


@dataclass(frozen=True, slots=True)
class ApiGateway:
    """What the entry needs to know about the private API beyond its URL: the parts of a ``methodArn``."""

    api_id: str
    stage: str


class BackendRegistry:
    """Keeps ``Backends`` current by re-reading the parameters periodically."""

    def __init__(
        self,
        *,
        reader: ParameterReader,
        prefix: str | None,
        region: str,
        ca_certificate_parameter: str | None = None,
        refresh_seconds: float = 60.0,
        allow_insecure: bool = False,
        api_auth: bool = False,
    ) -> None:
        """Create a registry; nothing is read until ``refresh`` or ``run`` is called."""
        self._reader = reader
        self._prefix = prefix
        self._region = region
        self._ca_parameter = ca_certificate_parameter
        self._refresh_seconds = refresh_seconds
        self._allow_insecure = allow_insecure
        self._api_auth = api_auth
        self._current = Backends()

    @property
    def current(self) -> Backends:
        """The latest successfully read view."""
        return self._current

    def parameter_name(self, leaf: str) -> str:
        """Full name of a backend parameter, for messages."""
        return f"{self._prefix}/{leaf}" if self._prefix else f"<ENTRY_SSM_PREFIX unset>/{leaf}"

    async def refresh(self) -> None:
        """Read the parameters once. A failed read keeps the previous view; a missing parameter clears its value."""
        leaves = [API_INVOKE_URL, SERVE_RUNTIME_ARN, MCP_RUNTIME_ARN]
        if self._api_auth:
            leaves += [AUTHORIZER_FUNCTION_ARN]
            leaves += [DOWNLOAD_BUCKET_PREFIX + store for store in DOWNLOAD_STORES]
        names = [self.parameter_name(leaf) for leaf in leaves]
        if not self._prefix:
            names = []
        if self._ca_parameter:
            names.append(self._ca_parameter)
        if not names:
            return
        try:
            values = await asyncio.get_running_loop().run_in_executor(None, self._reader, names)
        except Exception as exc:  # noqa: BLE001 - keep serving with the last known view
            logger.warning("backend_parameters_unreadable", extra={"fields": {"error": type(exc).__name__}})
            return
        api_url = self._api_url(values.get(self.parameter_name(API_INVOKE_URL)))
        updated = Backends(
            api_invoke_url=api_url,
            authorizer=self._authorizer(values.get(self.parameter_name(AUTHORIZER_FUNCTION_ARN))),
            api_gateway=self._api_gateway(api_url),
            download_buckets=MappingProxyType(
                {
                    store: bucket
                    for store in DOWNLOAD_STORES
                    if (bucket := self._bucket(store, values.get(self.parameter_name(DOWNLOAD_BUCKET_PREFIX + store))))
                }
            ),
            serve_runtime_arn=self._runtime_arn(SERVE_RUNTIME_ARN, values.get(self.parameter_name(SERVE_RUNTIME_ARN))),
            mcp_runtime_arn=self._runtime_arn(MCP_RUNTIME_ARN, values.get(self.parameter_name(MCP_RUNTIME_ARN))),
            ca_certificate_pem=_certificate(values.get(self._ca_parameter)) if self._ca_parameter else None,
        )
        if updated != self._current:
            logger.info(
                "backends_changed",
                extra={
                    "fields": {
                        "api": updated.api_invoke_url is not None,
                        "serve": updated.serve_runtime_arn is not None,
                        "mcp": updated.mcp_runtime_arn is not None,
                        "ca": updated.ca_certificate_pem is not None,
                        "authorizer": updated.authorizer is not None,
                        "api_gateway": updated.api_gateway is not None,
                        "download_stores": sorted(updated.download_buckets),
                    }
                },
            )
        self._current = updated

    async def run(self) -> None:
        """Refresh forever; cancel the task to stop."""
        while True:
            await self.refresh()
            await asyncio.sleep(self._refresh_seconds)

    def _api_url(self, value: str | None) -> str | None:
        if not value:
            return None
        value = value.strip().rstrip("/")
        parts = urlsplit(value)
        scheme_ok = parts.scheme == "https" or (parts.scheme == "http" and self._allow_insecure)
        if not scheme_ok or not parts.hostname or parts.query or parts.fragment or parts.username:
            logger.error("backend_parameter_invalid", extra={"fields": {"parameter": API_INVOKE_URL}})
            return None
        return value

    def _authorizer(self, value: str | None) -> FunctionArn | None:
        if not self._api_auth or not value:
            return None
        function = FunctionArn.parse(value)
        if function is None or function.region != self._region:
            logger.error("backend_parameter_invalid", extra={"fields": {"parameter": AUTHORIZER_FUNCTION_ARN}})
            return None
        return function

    def _api_gateway(self, api_url: str | None) -> ApiGateway | None:
        """API id and stage, from the invoke URL: ``https://<api-id>.execute-api.<region>.<suffix>/<stage>``.

        Only that form is accepted (the ``execute-api`` interface endpoint must have private DNS enabled). The
        VPC-endpoint host form carries no API id, and nothing is guessed: with any other URL the entry has no
        API in this mode and says so in the log, naming the parameter.
        """
        if not self._api_auth or api_url is None:
            return None
        parts = urlsplit(api_url)
        stage = parts.path.strip("/")
        match = _EXECUTE_API_HOST_RE.fullmatch((parts.hostname or "").lower())
        if match is None or not _STAGE_RE.fullmatch(stage) or match["region"] != self._region:
            logger.error(
                "backend_parameter_invalid",
                extra={
                    "fields": {
                        "parameter": self.parameter_name(API_INVOKE_URL),
                        "reason": "entry-iam mode needs https://<api-id>.execute-api.<this region>.<suffix>/<stage> "
                        "(private DNS enabled on the execute-api interface endpoint)",
                    }
                },
            )
            return None
        return ApiGateway(match["api_id"], stage)

    def _bucket(self, store: str, value: str | None) -> str | None:
        if not self._api_auth or not value:
            return None
        value = value.strip()
        if not _BUCKET_RE.fullmatch(value):
            logger.error("backend_parameter_invalid", extra={"fields": {"parameter": DOWNLOAD_BUCKET_PREFIX + store}})
            return None
        return value

    def _runtime_arn(self, leaf: str, value: str | None) -> str | None:
        if not value:
            return None
        value = value.strip()
        match = _RUNTIME_ARN_RE.fullmatch(value)
        if not match or match.group("region") != self._region:
            logger.error("backend_parameter_invalid", extra={"fields": {"parameter": leaf}})
            return None
        return value


def _certificate(value: str | None) -> str | None:
    if not value:
        return None
    text = value.strip()
    # Only a certificate is ever published; anything that looks like key material is refused outright.
    if "PRIVATE KEY" in text or not text.startswith("-----BEGIN CERTIFICATE-----"):
        logger.error("backend_parameter_invalid", extra={"fields": {"parameter": "ca-certificate"}})
        return None
    return text + "\n"


def ssm_reader(region: str) -> ParameterReader:
    """A ``ParameterReader`` backed by AWS Systems Manager (``ssm:GetParameters``).

    The client is created on first use, so a start without usable credentials does not stop the entry from
    serving what needs none; the failed read is logged by the registry and retried at the next refresh.
    """
    client = None

    def read(names: list[str]) -> dict[str, str]:
        nonlocal client
        if client is None:
            import boto3  # imported here so tests and tools need no AWS configuration

            client = boto3.client("ssm", region_name=region)
        response = client.get_parameters(Names=names)
        return {item["Name"]: item["Value"] for item in response.get("Parameters", [])}

    return read
