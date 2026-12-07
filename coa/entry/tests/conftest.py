from __future__ import annotations

import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from coa_entry.app import create_app  # noqa: E402
from coa_entry.config import load_config  # noqa: E402

from .fakes import (  # noqa: E402
    CLIENT_ID,
    CONSOLE_AUDIENCE,
    CONSOLE_PARTY,
    ISSUER,
    MCP_ARN,
    REGION,
    SERVE_ARN,
    FakeAgentCore,
    FakeUpstream,
    SigningKey,
    StaticCredentials,
)


class AdmitsEveryone:
    """A user gate for the API and downloads that admits whatever is presented (see ``make_world``)."""

    async def admit(self, authorization: str | None, peer: str) -> dict[str, Any]:  # noqa: ARG002
        return {}


SSM_PREFIX = "/coa/dev/entry"
CA_PARAMETER = f"{SSM_PREFIX}/ca-certificate"
PUBLIC_ORIGIN = "https://203.0.113.10:8443"


@pytest.fixture(scope="session")
def signing_key() -> SigningKey:
    return SigningKey("key-1")


@pytest.fixture(scope="session")
def other_key() -> SigningKey:
    """A key the identity provider does not publish (an attacker's)."""
    return SigningKey("key-1")


def address_rule_left_replaced() -> bool:
    """Whether the listener's "inside the VPC" rule is not the real one; puts the real one back if so."""
    import coa_entry.networks
    import coa_entry.server

    if coa_entry.server.is_internal_address is coa_entry.networks.is_internal_address:
        return False
    coa_entry.server.is_internal_address = coa_entry.networks.is_internal_address
    return True


@pytest.fixture(autouse=True)
def _the_address_rule_is_put_back_after_every_test() -> Iterator[None]:
    """Some tests replace which addresses count as inside the VPC (the siege tests: only the health check's).

    Tests of the guard depend on the real rule, in particular the one about the slots kept for callers inside
    the network. A replacement that outlived its test would fail one of those much later and far from its
    cause; this fails the test that left it, and restores the rule so that only that test fails. It is set
    up before, and so torn down after, any fixture of a test module - by then ``monkeypatch`` has undone its
    own replacements.
    """
    if address_rule_left_replaced():
        pytest.fail("the listener's address rule was already replaced when this test began (set outside the tests?)")
    yield
    if address_rule_left_replaced():
        pytest.fail("this test left coa_entry.server.is_internal_address replaced")


@dataclass
class World:
    """The entry in front of a fake API, a fake identity provider and a fake AgentCore data plane."""

    client: TestClient
    api: FakeUpstream
    idp: FakeUpstream
    agentcore: FakeAgentCore
    parameters: dict[str, str]
    parameter_reads: list[list[str]] = field(default_factory=list)
    site_dir: Path | None = None
    registry: Any = None
    listener: Any = None
    listen_port: int | None = None
    ca_pem: str | None = None  # set when the guarded listener serves TLS
    # entry-iam mode (docs/cn/interfaces/api-auth.md): the authorizer Lambda, the IAM API and an S3 client.
    authorizer: Any = None
    iam_api: Any = None
    s3: Any = None
    body_budgets: Any = None  # the app's body budgets by name
    app: Any = None
    stop: Any = None  # guarded worlds: stop the listener and clean the app up, as the process does at SIGTERM

    @property
    def api_body_budget(self) -> Any:
        return self.body_budgets["api"]

    @property
    def agentcore_body_budget(self) -> Any:
        return self.body_budgets["agentcore"]

    @property
    def port(self) -> int:
        if self.listen_port is not None:
            return self.listen_port
        assert self.client.server is not None
        return self.client.server.port  # type: ignore[return-value]

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"


WorldFactory = Callable[..., Awaitable[World]]


@pytest.fixture
async def make_world(tmp_path: Path, signing_key: SigningKey) -> AsyncIterator[WorldFactory]:
    cleanups: list[Callable[[], Awaitable[None]]] = []

    async def factory(
        *,
        env: dict[str, str] | None = None,
        parameters: dict[str, str] | None = None,
        site: dict[str, bytes] | None = None,
        register_backends: bool = True,
        guarded: bool = False,
        tls: bool = False,
        iam: bool = False,
        real_gate: bool = False,
        clock: Callable[[], float] | None = None,
        s3_wrap: Callable[[Any], Any] | None = None,
    ) -> World:
        api = FakeUpstream()
        idp = FakeUpstream(jwks={"keys": [signing_key.jwk()]})
        agentcore = FakeAgentCore()
        api_url, idp_url, agentcore_url = await api.start(), await idp.start(), await agentcore.start()
        cleanups.extend([api.stop, idp.stop, agentcore.stop])

        site_dir = tmp_path / "site"
        if site is not None:
            for name, content in site.items():
                target = site_dir / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)

        stored: dict[str, str] = {}
        if register_backends:
            stored = {
                f"{SSM_PREFIX}/api-invoke-url": f"{api_url}/prod",
                f"{SSM_PREFIX}/serve-runtime-arn": SERVE_ARN,
                f"{SSM_PREFIX}/mcp-runtime-arn": MCP_ARN,
            }
        stored.update(parameters or {})
        reads: list[list[str]] = []

        def reader(names: list[str]) -> dict[str, str]:
            reads.append(list(names))
            return {name: stored[name] for name in names if name in stored}

        variables = {
            "ENTRY_PUBLIC_ORIGIN": PUBLIC_ORIGIN,
            "AWS_REGION": REGION,
            "ENTRY_ALLOW_PLAINTEXT": "true",
            "ENTRY_ALLOW_INSECURE_BACKENDS": "true",
            "ENTRY_SSM_PREFIX": SSM_PREFIX,
            "ENTRY_CA_CERTIFICATE_PARAMETER": CA_PARAMETER,
            "ENTRY_IDP_ORIGIN": idp_url,
            "ENTRY_OIDC_ISSUER": ISSUER,
            "ENTRY_OIDC_MCP_AUDIENCES": CLIENT_ID,
            "ENTRY_OIDC_CONSOLE_AUDIENCE": CONSOLE_AUDIENCE,
            "ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES": CONSOLE_PARTY,
            # The tests' own address stands for the console host's.
            "ENTRY_OIDC_CONSOLE_ADDRESSES": "127.0.0.1",
            "ENTRY_OIDC_JWKS_URI": f"{idp_url}/idp/realms/platform/protocol/openid-connect/certs",
            "ENTRY_OIDC_USERINFO_URL": f"{idp_url}/idp/realms/platform/protocol/openid-connect/userinfo",
            "ENTRY_AGENTCORE_ENDPOINT": agentcore_url,
        }
        if site is not None:
            variables["ENTRY_SITE_LOCAL_DIR"] = str(site_dir)
        authorizer = iam_api = s3 = lambda_url = None
        if iam:
            from coa_entry.api_routes import ApiRouteTable

            from .fakes_iam import API_HOST, AUTHORIZER_ARN, STAGE, FakeAuthorizerLambda, FakeIamApi

            authorizer = FakeAuthorizerLambda()
            iam_api = FakeIamApi(routes=list(ApiRouteTable.load().routes))
            lambda_url, iam_api_url = await authorizer.start(), await iam_api.start()
            cleanups.extend([authorizer.stop, iam_api.stop])
            s3 = moto_s3()
            for bucket in DOWNLOAD_BUCKETS.values():
                s3.create_bucket(Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": REGION})
            variables["ENTRY_API_AUTH"] = "entry-iam"
            # The invoke URL is the API's own host name, as a deployment writes it; the request is sent to the
            # local fake instead (which checks that it was built and signed for that host).
            variables["ENTRY_API_CONNECT_URL"] = iam_api_url
            if register_backends:
                stored.update(
                    {
                        f"{SSM_PREFIX}/api-invoke-url": f"http://{API_HOST}/{STAGE}",
                        f"{SSM_PREFIX}/authorizer-function-arn": AUTHORIZER_ARN,
                        **{f"{SSM_PREFIX}/download-bucket-{store}": name for store, name in DOWNLOAD_BUCKETS.items()},
                    }
                )
                stored.update(parameters or {})
        # "{idp}" in a test's own value stands for the address of the fake identity provider.
        variables.update({name: value.replace("{idp}", idp_url) for name, value in (env or {}).items()})
        variables = {name: value for name, value in variables.items() if value != ""}

        app = create_app(
            load_config(variables),
            parameter_reader=reader,
            credentials=StaticCredentials,
            agentcore_endpoint=variables.get("ENTRY_AGENTCORE_ENDPOINT", agentcore_url),
            lambda_endpoint=lambda_url,
            s3_client=(lambda: s3_wrap(s3) if s3_wrap else s3) if s3 is not None else None,
            **({"clock": clock} if clock is not None else {}),
            # The tests of the API and of downloads name their users by a word ("Bearer alice") that the
            # stand-in authorizer function knows: they are about what happens once a user is admitted. Who is
            # admitted is tested with the real gate (``real_gate=True``, and every world without ``iam``).
            **({"api_user_gate": AdmitsEveryone()} if iam and not real_gate else {}),
        )
        from coa_entry.app import BODY_BUDGETS_KEY, MAX_HEADER_BYTES, REGISTRY_KEY

        site_path = site_dir if site is not None else None
        if guarded:
            # The production listener (server.py): connection caps and read deadlines included.
            from aiohttp import web
            from coa_entry.server import listening_socket, start_listener

            config = load_config(variables)
            runner = web.AppRunner(
                app,
                handler_cancellation=True,
                access_log=None,
                max_line_size=MAX_HEADER_BYTES,
                max_field_size=MAX_HEADER_BYTES,
                keepalive_timeout=config.keepalive_timeout_seconds,
                shutdown_timeout=config.shutdown_timeout_seconds,
            )
            await runner.setup()
            sock = listening_socket("127.0.0.1", 0)
            ca_pem = None
            ssl_context = None
            if tls:
                from coa_entry.tls import context_from_pem

                from .certs import make_ca_and_leaf

                ca_pem, leaf_pem, key_pem = make_ca_and_leaf()
                ssl_context = context_from_pem(leaf_pem, key_pem)
            listener = await start_listener(runner, sock, ssl_context=ssl_context, limits=config.limits)

            stopped = False

            async def stop() -> None:
                nonlocal stopped
                if stopped:
                    return
                stopped = True
                await listener.close()
                await runner.shutdown()
                await runner.cleanup()

            cleanups.insert(0, stop)
            return World(
                None,  # type: ignore[arg-type]
                api,
                idp,
                agentcore,
                stored,
                reads,
                site_path,
                app[REGISTRY_KEY],
                app=app,
                stop=stop,
                listener=listener,
                listen_port=sock.getsockname()[1],
                ca_pem=ca_pem,
                authorizer=authorizer,
                iam_api=iam_api,
                s3=s3,
                body_budgets=app[BODY_BUDGETS_KEY],
            )
        # The same request-header limits as the production listener (__main__.py).
        server = TestServer(app)
        await server.start_server(max_line_size=MAX_HEADER_BYTES, max_field_size=MAX_HEADER_BYTES)
        client = TestClient(server)
        cleanups.insert(0, client.close)
        return World(
            client,
            api,
            idp,
            agentcore,
            stored,
            reads,
            site_path,
            app[REGISTRY_KEY],
            authorizer=authorizer,
            iam_api=iam_api,
            s3=s3,
            body_budgets=app[BODY_BUDGETS_KEY],
        )

    yield factory
    for cleanup in cleanups:
        await cleanup()


DOWNLOAD_BUCKETS = {"ontology": "coa-dev-ontology-artifacts", "metric": "coa-dev-metric-osi"}


@pytest.fixture
def moto_aws() -> Iterator[None]:
    """AWS as moto implements it, for the S3 side of download tickets (no network, no credentials)."""
    from moto import mock_aws

    with (
        mock.patch.dict(
            os.environ,
            {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_DEFAULT_REGION": REGION},  # noqa: S106
        ),
        mock_aws(),
    ):
        yield


def moto_s3() -> Any:
    import boto3
    from botocore.config import Config

    return boto3.client("s3", region_name=REGION, config=Config(retries={"total_max_attempts": 1, "mode": "standard"}))


@pytest.fixture
async def iam_world(moto_aws: None, make_world: WorldFactory) -> World:
    """The entry in entry-iam mode in front of the authorizer Lambda, the IAM API and S3."""
    return await make_world(iam=True, site={"index.html": b"<!doctype html><title>COA</title>"})


@pytest.fixture
async def world(make_world: WorldFactory) -> World:
    return await make_world(site={"index.html": b"<!doctype html><title>COA</title>"})
