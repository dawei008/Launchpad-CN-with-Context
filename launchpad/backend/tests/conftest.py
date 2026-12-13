import os
import tempfile
from pathlib import Path

# Isolate tests from data/launchpad.db BEFORE any app import binds the engine.
_TEST_DB = os.path.join(tempfile.mkdtemp(prefix="launchpad-test-"), "test.db")
os.environ["LAUNCHPAD_DATABASE_URL"] = f"sqlite:///{_TEST_DB}"
# The cookie-signing secret is generated on first use and persisted 0600; the
# suite keeps it beside the temp ledger so it never touches data/session_secret.
os.environ["LAUNCHPAD_SESSION_SECRET_FILE"] = os.path.join(
    os.path.dirname(_TEST_DB), "session_secret"
)

# Most tests exercise the console with no password configured, and TestClient's
# peer address is the literal "testclient" rather than a loopback IP — so the
# open-console guard would refuse them all. The suite accepts an open console on
# purpose; test_open_console.py clears this to assert the guard itself.
os.environ["LAUNCHPAD_ALLOW_OPEN_CONSOLE"] = "true"

# The online-evaluation scheduler is a hub daemon; tests drive its tick()
# directly instead of racing a thread that would query Logs Insights.
os.environ["LAUNCHPAD_ONLINE_EVAL_ENABLED"] = "0"

# There is no unnamed environment: `Settings.env_name` has no default and the process does
# not start without LAUNCHPAD_ENV_NAME (app/core/config.py, app/core/naming.py). The suite
# runs as the environment `t1`, so every fixed name it sees ends in `-t1`.
SUITE_ENV_NAME = "t1"
os.environ["LAUNCHPAD_ENV_NAME"] = SUITE_ENV_NAME

# The installed-preset auto-repair sweep is a hub daemon too; tests drive
# `auto_repair.AutoRepairScheduler.run_due()` with a fake clock and launcher instead of
# racing a thread that would claim repair jobs behind the test's back.
os.environ["LAUNCHPAD_SYSTEM_PRESETS_AUTO_REPAIR"] = "0"

# The evaluation worker's scenario replay / judge retries wait 5 s then 15 s after a
# transient upstream error; the hermetic suite retries at once —
# the backoff tests inject their own wait list / sleep seam.
os.environ["LAUNCHPAD_EVAL_TRANSIENT_RETRY_BACKOFF_SECONDS"] = "0"

# The suite must never reach AWS, and a test that does must fail LOUDLY on every
# host, not only on a credential-less CI runner. Before any client import, strip every
# credential source botocore would otherwise resolve from the developer's / EC2 host's
# environment: the profile variables, static keys, the container / web-identity
# providers, the shared files (pointed at paths that do not exist) and the instance
# metadata endpoint. A leaked client call then raises `NoCredentialsError` at the first
# request (with a key present it would instead sign and send the request to the real
# endpoint and "pass" on a 403 or a real answer). Obviously-fake static keys are
# deliberately NOT substituted — they would turn the loud failure back into a signed
# request against a real endpoint. Tests that exercise credential plumbing set the
# variables they need themselves (`monkeypatch.setenv`). The region variables are left as
# the host has them: no credential resolves either way, and the hosts' gate already runs
# `env -u AWS_REGION make verify`.
for _var in (
    "AWS_PROFILE",
    "AWS_DEFAULT_PROFILE",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_ROLE_ARN",
):
    os.environ.pop(_var, None)
os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
os.environ["AWS_SHARED_CREDENTIALS_FILE"] = str(Path(_TEST_DB).with_name("no-aws-credentials"))
os.environ["AWS_CONFIG_FILE"] = str(Path(_TEST_DB).with_name("no-aws-config"))

# Nothing is built in — no model provider, no model, no role default: a real environment
# gets them from an administrator (Settings → Model Providers) and from its env file. The
# suite runs as an environment where that has been done: the model gateway `modelgw`
# (`tests/model_fixtures.py`) is registered, the hub holds its key as the exported host
# variable, and the env file chooses the model of each role. The hermetic suite never
# contacts the gateway (its host does not resolve); the placeholder only makes the provider
# "configured" — and replaces a real key the host may export under the same name. The
# values are spelled out here because they must be in the environment before the first
# `Settings` is built; `model_fixtures.SUITE_ROLE_ENV` is checked against them below.
os.environ["LAUNCHPAD_MODELGW_API_KEY"] = "hermetic-placeholder-not-a-key"
_SUITE_ROLE_ENV = {
    "LAUNCHPAD_AGENT_DEFAULT_MODEL_ID": "modelgw.glm-5.3",
    "LAUNCHPAD_EVAL_JUDGE_MODEL_ID": "modelgw.glm-5.3",
    "LAUNCHPAD_EVAL_FAILURE_DETECTION_MODEL_ID": "modelgw.kimi-k3",
    "LAUNCHPAD_EVAL_ACTOR_MODEL_ID": "modelgw.glm-5.3",
    "LAUNCHPAD_PROMPT_OPT_DEFAULT_MODEL_ID": "modelgw.glm-5.3",
    "LAUNCHPAD_MEMORY_EXTRACT_MODEL_ID": "modelgw.glm-5.3",
}
os.environ.update(_SUITE_ROLE_ENV)

# Isolate configuration reads before db/main bind settings or seed the default
# workspace. Host YAML may select another Region or Docker execution in production.
# Tests that exercise YAML precedence still repoint this late-bound path themselves.
import app.core.config as config_mod  # noqa: E402

config_mod.CONFIG_FILE = Path(_TEST_DB).with_name("launchpad.yaml")
# API happy paths require a bootstrapped default workspace. Supply only a small,
# explicit fake baseline; feature tests replace the resource map they exercise.
config_mod.CONFIG_FILE.write_text(
    "account_id: '111122223333'\n"
    "resources:\n"
    "  execution_role_arn: arn:aws:iam::111122223333:role/launchpad-test-execution\n"
    "  artifacts_bucket: launchpad-artifacts-test\n",
    encoding="utf-8",
)
config_mod.get_settings.cache_clear()

# Model credential names carry the environment name (`app/core/model_credential_names.py`):
# under the suite's environment they are `launchpad-<provider>-t1`, …. `REAL_CREDENTIAL_ENV`
# is the product function, kept under this name for the tests of its refusal.
import app.core.model_credential_names as _credential_names  # noqa: E402

MODEL_CREDENTIAL_TEST_ENV = SUITE_ENV_NAME
REAL_CREDENTIAL_ENV = _credential_names.credential_env

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import event, text  # noqa: E402

from app.core.db import (  # noqa: E402
    CHANNEL_RECORD_TRIGGERS,
    Base,
    _seed_default_workspace,
    engine,
)
from app.main import create_app  # noqa: E402
from app.schemas import model_catalog as _model_catalog  # noqa: E402
from app.services import model_registry as _model_registry  # noqa: E402
from app.services.workspace import WorkspaceContext  # noqa: E402
from tests import collection_order as _collection_order  # noqa: E402
from tests import model_fixtures as _model_fixtures  # noqa: E402
from tests import route_tables as _route_tables  # noqa: E402

assert _model_fixtures.SUITE_ROLE_ENV == _SUITE_ROLE_ENV, "conftest and model_fixtures disagree"

# One event loop serves the real backend; a test that reads from several threads puts
# several loops on one app. FastAPI builds a router's table of routes at the first request
# that reaches it, unlocked: two such first requests at once leave one of them matched
# against half a table, and `GET /api/agents` answers the router's 404. The suite builds
# those tables one thread at a time (tests/route_tables.py).
_route_tables.serialize()

# The suite's model gateway, in the places a process keeps its catalog:
#  * the snapshot a reader gets before anything was published (a test that builds no app) —
#    the product's `EMPTY_CATALOG`, replaced by the gateway's rows;
#  * the ledger: every app start publishes what the ledger holds
#    (`model_registry.publish_from_ledger`), and `clean_tables` empties it after each test, so
#    the start writes the gateway's rows first when no provider is registered;
#  * a reload from a ledger `clean_tables` has emptied (the holder's 30 s stamp check, a
#    registry write of a test that built no app): an empty registry reads as the gateway's.
# `@pytest.mark.empty_registry` turns all of it off for one test (a fresh environment).
REAL_EMPTY_CATALOG = _model_catalog.EMPTY_CATALOG
REAL_PUBLISH_FROM_LEDGER = _model_registry.publish_from_ledger
REAL_LOAD_CATALOG = _model_registry.load_catalog
from app.evaluation import judge_calibration as _judge_calibration  # noqa: E402

REAL_JUDGE_CALIBRATIONS = _judge_calibration.entries
_model_catalog.EMPTY_CATALOG = _model_fixtures.suite_catalog()


def _suite_publish_from_ledger(db=None):
    _model_fixtures.seed_suite_registry(db)
    return REAL_PUBLISH_FROM_LEDGER(db)


def _suite_load_catalog(db):
    catalog = REAL_LOAD_CATALOG(db)
    if catalog.providers or not _model_fixtures.suite_gateway_enabled:
        return catalog
    return _model_fixtures.suite_catalog()


_model_registry.publish_from_ledger = _suite_publish_from_ledger
_model_registry.load_catalog = _suite_load_catalog
# importing `app.main` built the app once and published the (empty) ledger
_model_catalog.reset()


@event.listens_for(engine, "connect")
def _no_fsync_for_the_hermetic_ledger(dbapi_connection, _record):
    """The temp ledger needs no durability across an OS crash, yet SQLite's default
    `synchronous=FULL` fsyncs every commit — and the job-shaped suites (the bootstrap and
    deploy pipelines log every stage message with its own commit) spend most of their wall
    time in that fsync (one 13-stage workspace graph path takes 8.8 s with it, 1.3 s without).
    Per connection because the file engine uses NullPool. Journal mode is untouched: the
    product's `delete` mode stays what the restart / restore tests observe."""
    dbapi_connection.execute("PRAGMA synchronous=OFF")


def ws_ctx(resources: dict | None = None, **fields) -> WorkspaceContext:
    """A workspace context for tests that call a service directly.

    Services take the environment as an argument, so a test supplies the
    resource map here instead of monkeypatching `get_settings` on the module.
    """
    return WorkspaceContext(
        account_id=fields.pop("account_id", "111122223333"),
        region=fields.pop("region", "us-west-2"),
        resources=dict(resources or {}),
        **fields,
    )


@pytest.fixture
def workspace() -> WorkspaceContext:
    return ws_ctx()


def set_default_resources(resources: dict) -> None:
    """Put a resource map on the `default` workspace row.

    The row — not settings — is what a request's context reads, so an API test
    that needs a bootstrapped environment writes it here. Call this AFTER the app
    exists: `init_db` mirrors settings onto the row at startup and would overwrite
    it. The autouse table wipe re-seeds the row, so nothing leaks between tests.
    """
    from app.core.db import SessionLocal
    from app.models.ledger import Workspace

    db = SessionLocal()
    try:
        row = db.get(Workspace, "default")
        row.resources = dict(resources)
        db.commit()
    finally:
        db.close()


def settle_deploy_jobs(agent_id: str, status: str = "succeeded") -> None:
    """Mark every deploy job (and Deployment) of ``agent_id`` terminal.

    ``DELETE /api/agents/{id}`` refuses (409 ``agent.deploy_in_progress``)
    while a deploy job is ``queued`` / ``running``. Tests that stub the deploy launch
    leave the job ``queued`` forever; a test that simulates "the deploy finished" calls
    this before deleting the agent.
    """
    from app.core.db import SessionLocal
    from app.models.ledger import Deployment, Job

    db = SessionLocal()
    try:
        for dep in db.query(Deployment).filter(Deployment.agent_id == agent_id).all():
            dep.status = status
            if dep.job_id:
                job = db.get(Job, dep.job_id)
                if job is not None:
                    job.status = status
        db.commit()
    finally:
        db.close()


@pytest.fixture
def administrator_reads_the_account(monkeypatch):
    """For a test that uses the administrator as its UNRESTRICTED reader of the spans log —
    the contrast to a member's provenance rules, or simply a reader that asks the telemetry
    store nothing. That reading is the open console's alone
    (`routers/observability.reads_the_account`: sign-in off); an administrator who signs in
    reads this environment's telemetry (`tests/test_administrator_scope.py`). The fixture
    gives the administrator of the test the open console's reading."""
    import app.routers.observability as obs_router
    from app.routers.auth import require_identity

    monkeypatch.setattr(obs_router, "reads_the_account",
                        lambda request: require_identity(request).is_admin)


def adopt_gateway(gateway_id: str, workspace_id: str = "default") -> None:
    """Record `gateway_id` as a gateway of the workspace, as an administrator's
    `POST /api/governance/gateways/{id}/manage` does (`services/gateway_ownership.py`): a
    test that works on a gateway other than the workspace's own says so here. Call it
    AFTER the app exists, like `set_default_resources`."""
    from app.core.db import SessionLocal
    from app.models.ledger import ManagedGateway

    db = SessionLocal()
    try:
        exists = db.query(ManagedGateway).filter(
            ManagedGateway.workspace_id == workspace_id,
            ManagedGateway.gateway_id == gateway_id).first()
        if exists is None:
            db.add(ManagedGateway(workspace_id=workspace_id, gateway_id=gateway_id,
                                  created_by_name="test-admin"))
            db.commit()
    finally:
        db.close()


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app())


@pytest.fixture(autouse=True)
def hermetic_build_root(monkeypatch, tmp_path):
    """`deployer/build_dirs.BUILD_ROOT` (the `data/builds/<agent>` scratch the
    package stage assembles in, the delete route removes and the startup sweep trims) points at
    a per-test temp dir, so neither `create_app(resume_jobs=True)` nor a teardown test can
    touch the checkout's own `data/builds`."""
    from app.deployer import build_dirs

    monkeypatch.setattr(build_dirs, "BUILD_ROOT", tmp_path / "builds")


@pytest.fixture(autouse=True)
def reset_engine_simulation_limits():
    """The per-user engine-simulation window and the attach / detach in-flight set are
    in-process state, like the login guard."""
    from app.routers import policy_engines as policy_engines_router
    from app.services import policy_engines

    policy_engines_router.reset_engine_simulation_limits()
    policy_engines.reset_busy()
    yield
    policy_engines_router.reset_engine_simulation_limits()
    policy_engines.reset_busy()


@pytest.fixture(autouse=True)
def reset_login_guard():
    """The sign-in lockout / per-peer windows are in-process state; every
    TestClient shares the `testclient` peer, so wrong-password probes in one test
    must never throttle the next. Reset before AND after."""
    from app.services import login_guard

    login_guard.reset()
    yield
    login_guard.reset()


@pytest.fixture(autouse=True)
def settle_token_revocations(monkeypatch):
    """Ending a session has the refresh tokens it kept revoked at the identity provider on
    a worker thread (`services/token_revocation.py`). Let that finish against THIS test's
    provider — before monkeypatch puts the real network calls back — and never leave the
    periodic pass over lapsed sign-ins running into the next test's ledger."""
    yield
    from app.services import token_revocation

    token_revocation.drain()
    token_revocation.sweep.stop()
    token_revocation.reset()
    # … nor the pass that asks the provider about its registration page
    from app.services import idp_applications

    idp_applications.watch.stop()


@pytest.fixture(autouse=True)
def evaluation_job_watch(monkeypatch):
    """Every evaluation run the test queues and every in-process job it submits, recorded
    (`tests/eval_job_guard.py`); `pytest_runtest_call` below waits for them."""
    from tests import eval_job_guard

    return eval_job_guard.watch(monkeypatch)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    """A test is over when the evaluation runs it started are. The hub runs a run on a queue
    thread and an in-process job is a daemon thread, so a test may return — it asserted on
    the 201 — while they are still going; left alone they run on into later tests of the
    same pytest worker, with this test's stand-ins gone. The wait comes here, right after the
    test function and before any fixture is torn down; a run or job that has not ended by
    then fails the test that started it."""
    outcome = yield
    watch = getattr(item, "funcargs", {}).get("evaluation_job_watch")
    if watch is None:
        return
    problems = watch.settle()
    if problems and outcome.excinfo is None:
        outcome.force_exception(pytest.fail.Exception("\n".join(problems), pytrace=False))


@pytest.fixture(autouse=True)
def clean_tables():
    yield
    with engine.begin() as conn:
        # A chat channel's binding record is append-only in the ledger itself
        # (`core/db.CHANNEL_RECORD_TRIGGERS`). This wipe between tests is the one thing
        # that empties it: the trigger that refuses a delete is taken off for the wipe
        # and put back in the same transaction.
        conn.execute(text("DROP TRIGGER IF EXISTS channel_binding_events_no_delete"))
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())
        for ddl in CHANNEL_RECORD_TRIGGERS:
            conn.execute(text(ddl))
    # The wipe takes the `default` workspace with it, and the request boundary
    # resolves every workspace-scoped route against it. Tests that build no app
    # (so never run init_db) would otherwise see a ledger with no workspace at
    # all, which a real process cannot have.
    _seed_default_workspace(engine)


@pytest.fixture(autouse=True)
def isolated_config_file(tmp_path, monkeypatch):
    # merge_workspace_resources mirrors default-workspace keys into
    # config/launchpad.yaml via bootstrap.write_config — a hermetic test must
    # never write the developer's real file. bootstrap imports CONFIG_FILE by
    # value, so its own binding is the one to repoint.
    from app.services import bootstrap

    monkeypatch.setattr(bootstrap, "CONFIG_FILE", tmp_path / "launchpad-test.yaml")


@pytest.fixture(autouse=True)
def hermetic_replay_memory_settle(monkeypatch):
    """When a job that replayed ends, the hub deletes what its sessions left in the agent's
    memory and schedules the same delete again 2 and 10 minutes later on real timers
    (`services/replay_memory`). The suite never wants a timer that fires into a later test:
    nothing is scheduled. `tests/evaluation/test_replay_partition.py` puts the delays back
    with a recording scheduler."""
    from app.services import replay_memory

    monkeypatch.setattr(replay_memory, "_later", lambda delay, fn: None)


@pytest.fixture(autouse=True)
def hermetic_git_host_probe(monkeypatch):
    """Before a clone the git import asks whether the repository's host accepts a
    connection (`skill_ingest._host_answers` → `_connects`: a TCP connection to the
    address the public-address check judged). The suite names real hosts and stands in
    for git itself, so every address answers here; `tests/test_skill_ingest_git.py` puts
    the real function back for the tests about the probe."""
    from app.services import skill_ingest

    monkeypatch.setattr(skill_ingest, "_connects", lambda address, port: True)


@pytest.fixture(autouse=True)
def hermetic_registry_search(monkeypatch):
    """The catalogue search embeds the query and the records on the active embedding row
    (`services/registry_search.py`) — an HTTP call to the model gateway. The suite has no
    gateway: the embedder cannot be built, so a search answers its literal matches and
    says `embedding_unavailable`. `tests/test_registry_semantic_search.py` puts a stand-in
    embedder there."""
    from app.services import registry_search

    def no_gateway():
        raise RuntimeError("no embedding endpoint in the hermetic suite")

    monkeypatch.setattr(registry_search, "_embedder", no_gateway)
    registry_search.reset_cache()


@pytest.fixture(autouse=True)
def hermetic_login_grants(monkeypatch):
    """A grant by login name is sent to COA's entry (`services/login_grants.py`) — an HTTPS
    call. The suite has no entry: the call fails as an unreachable one would, and the count
    of calls starts empty. `tests/coa_delegation/test_grant_by_login.py` puts a stand-in
    entry there."""
    from app.services import login_grants

    def no_entry(*_args, **_kwargs):
        raise OSError("no data service entry in the hermetic suite")

    monkeypatch.setattr(login_grants, "_send", no_entry)
    login_grants.reset()


@pytest.fixture(autouse=True)
def hermetic_kb_retirement(monkeypatch):
    """The backend's start hands the storage of retired knowledge bases to a daemon thread
    that talks to S3 and OpenSearch; the suite never starts it (`tests/test_kb_retirement.py`
    drives the steps directly)."""
    from app.services import kb_retirement

    monkeypatch.setattr(kb_retirement, "_SPAWN", lambda target: None)


@pytest.fixture(autouse=True)
def reset_feature_backends():
    """No memory/registry backend is registered in this build; a test that
    installs a fake must not leak it into the next one. Reset before AND after: some
    module registers a backend as an import-time side effect, so a test asserting
    `feature.unavailable` can see a leftover backend if it happens to run first in a
    fresh process, before any post-test reset has ever run."""
    from app.routers import registry as registry_router
    from app.services import (
        memory_backend,
        model_registry,
        policy_backend,
        policy_cedar,
        policy_store,
        registry_backend,
    )

    def reset() -> None:
        memory_backend.set_backend(None)
        registry_backend.set_backend(None)
        # the Cedar engine slot, the per-workspace compiled-set cache and the
        # publish listeners are process-level too.
        policy_backend.set_backend(None)
        policy_cedar.invalidate()
        policy_store.clear_change_listeners()
        # The attachables catalogue is a process-level TTL cache; a test that warmed it
        # would otherwise hand the next test a 200 off the cache even with the backend
        # cleared.
        registry_router._attachables_cache.clear()
        # `create_app()` installs the embedding guard and the preset-snapshot
        # warning producer into process-level slots of the model registry.
        model_registry.set_embedding_guard(None)
        model_registry.clear_warning_producers()

    reset()
    yield
    reset()


@pytest.fixture(autouse=True)
def hermetic_policy_audit(monkeypatch):
    """`create_app()` installs the CloudWatch decisions sink, whose default
    client factory resolves the decision's workspace through the funnel. No hermetic test
    may build that `logs` client, so the factory is replaced by a recorder and the slot is
    emptied before AND after (the sink thread is process-level). Returns the recorder:
    `.calls` holds every `put_log_events` kwargs the sink shipped."""
    from unittest.mock import MagicMock

    from app.services import policy_audit, policy_store

    recorder = MagicMock(name="hermetic-logs")
    recorder.calls = []
    recorder.put_log_events.side_effect = lambda **kw: recorder.calls.append(kw) or {}
    monkeypatch.setattr(policy_audit, "_default_logs_client", lambda _ws: recorder)
    policy_audit.install(None)
    policy_store.reset_record_counter()
    yield recorder
    policy_audit.install(None)
    policy_store.reset_record_counter()


@pytest.fixture(autouse=True)
def hermetic_log_retention(monkeypatch):
    """the deploy stage ends by setting the runtime log group's retention
    through the workspace's funnel `logs` client. A stage test that stubs only the control
    client (StubRuntimeControl, `_client_router`) must never build a real one, so the step
    is replaced by a recorder; `tests/test_log_retention.py` exercises the real function
    with a stub logs client. Returns the runtime ids the stages asked for."""
    from app.deployer import log_retention

    asked: list[str] = []

    def record(ctx, runtime_id):
        asked.append(runtime_id)
        return f"log-group retention: hermetic stub ({runtime_id})"

    monkeypatch.setattr(log_retention, "apply_runtime_log_retention", record)
    return asked


@pytest.fixture(autouse=True)
def hermetic_gateway_log_delivery(monkeypatch):
    """the attach step, its check and the gateway's page ask CloudWatch Logs whether
    AgentCore delivers application logs for the gateway (`gateway_log_delivery`). A test
    that stubs the control plane only must never build a real logs client, so the suite
    answers "no delivery source"; `tests/policy_principal/test_gateway_application_logs.py`
    puts its own client behind the reader."""
    from app.services import gateway_log_delivery

    class NoDeliveries:
        def describe_delivery_sources(self, **_kw):
            return {"deliverySources": []}

        def describe_deliveries(self, **_kw):
            return {"deliveries": []}

    monkeypatch.setattr(gateway_log_delivery, "_logs_client", lambda _ctx: NoDeliveries())


@pytest.fixture(autouse=True)
def memory_access_world(monkeypatch):
    """An agent deployed with memory on gets a security role on the memory index and an
    entry as a sender of extraction messages, and an account's delete removes the person's
    memory (`services/memory_access.py`, `person_memory.py`): calls to the index as its
    administrator, to S3 and one `iam:GetRole` for the role's id. The suite never makes
    them: every test gets a security API and a bucket of its own, a role id derived from
    the role's name, and runtimes that use their agent's own role. A test that asserts on
    them takes this fixture."""
    import hashlib
    from types import SimpleNamespace

    from app.services import memory_access
    from tests.memory_fakes import FakeS3, SecurityApi

    world = SimpleNamespace(opensearch=SecurityApi(), s3=FakeS3())
    world.role_id = lambda name: "AROA" + hashlib.sha256(name.encode()).hexdigest()[:17].upper()
    monkeypatch.setattr(memory_access, "_opensearch", lambda _ws: world.opensearch)
    monkeypatch.setattr(memory_access, "_s3", lambda _ws: world.s3)
    monkeypatch.setattr(memory_access, "_role_id", lambda _iam, name: world.role_id(name))

    # which role an agent's runtime uses is AgentCore's to say: its own, unless a test
    # puts another ARN (or an exception, for a read that fails) under the agent's id
    world.runtime_roles = {}

    def runtime_role(workspace, agent):
        from app.services import agent_iam

        value = world.runtime_roles.get(agent.id)
        if isinstance(value, Exception):
            raise value
        return value or workspace.arn(
            "iam", f"role/{agent_iam.role_name_for(agent.name, agent.id)}", region="")

    monkeypatch.setattr(memory_access, "_runtime_role", runtime_role, raising=False)
    return world


@pytest.fixture(autouse=True)
def reset_aws_client_cache():
    # Tests that stub aws_clients.get_session still populate the module-level
    # client cache; a fake cached under a real key must not leak across tests.
    from app.services import aws_clients

    yield
    aws_clients.reset_cache()


_REGROUPED = pytest.StashKey[bool]()


def pytest_report_header(config):
    if config.stash.get(_REGROUPED, False):
        return ("arguments regrouped: each directory's files are collected together "
                "(tests/collection_order.py)")
    return None


def pytest_configure(config):
    # A file of a directory named between two files of one of its subdirectories leaves the
    # second without that subdirectory's conftest fixtures (tests/collection_order.py). The
    # arguments of one directory are collected together; an xdist worker is handed the
    # command line as it was typed and regroups it the same way here.
    if not config.getoption("pyargs", False):
        order = _collection_order.grouped(config.args, config.invocation_params.dir)
        if order != list(config.args):
            config.args[:] = order
            config.stash[_REGROUPED] = True
    config.addinivalue_line(
        "markers",
        "litellm(registry=False): give this test a second model provider the way an "
        "administrator adds it (the `litellm` provider of tests/model_fixtures.py), next to "
        "the suite's gateway. Snapshot path by default; registry path with the `client` "
        "fixture or registry=True.",
    )
    config.addinivalue_line(
        "markers",
        "empty_registry: run this test as a fresh environment — no model provider, no "
        "model: the suite's gateway (tests/model_fixtures.py) is neither published nor "
        "written to the ledger. The role defaults of the suite environment still name its "
        "models, as an env file written before the gateway was registered would.",
    )
    config.addinivalue_line(
        "markers",
        "committed_judge_calibrations: answer judge-calibration questions from the index "
        "this build ships (app/evaluation/judge_calibrations.json) instead of the suite's "
        "stand-in, under which every chat model of the suite's catalog counts as calibrated.",
    )


@pytest.fixture
def unset_model_roles(monkeypatch):
    """The suite environment without its role defaults: models are registered, but no role
    has one — what an environment looks like between "the gateway was registered" and "the
    administrator chose the roles". Settings are rebuilt, and rebuilt again afterwards."""
    for name in _SUITE_ROLE_ENV:
        monkeypatch.delenv(name, raising=False)
    config_mod.get_settings.cache_clear()
    yield
    monkeypatch.undo()
    config_mod.get_settings.cache_clear()


@pytest.fixture
def guide_model_roles(monkeypatch):
    """The suite environment as the install guide leaves a new one: models are registered
    and the `agent_default` role has one — no other chat role was chosen, so each follows
    it (`model_roles.value`)."""
    for name in _SUITE_ROLE_ENV:
        if name != "LAUNCHPAD_AGENT_DEFAULT_MODEL_ID":
            monkeypatch.delenv(name, raising=False)
    config_mod.get_settings.cache_clear()
    yield
    monkeypatch.undo()
    config_mod.get_settings.cache_clear()


@pytest.fixture(autouse=True)
def empty_registry_marker(request, monkeypatch):
    """`@pytest.mark.empty_registry`: nothing is registered for this test."""
    if request.node.get_closest_marker("empty_registry") is None:
        yield
        return
    monkeypatch.setattr(_model_fixtures, "suite_gateway_enabled", False)
    monkeypatch.setattr(_model_catalog, "EMPTY_CATALOG", REAL_EMPTY_CATALOG)
    _model_catalog.reset()
    yield
    _model_catalog.reset()


@pytest.fixture(autouse=True)
def litellm_marker(
    request,
    reset_aws_client_cache,
    reset_engine_simulation_limits,
    reset_feature_backends,
    reset_login_guard,
    reset_model_registry_slots,
    reset_model_role_overrides,
):
    """The suite's ledger holds one provider (the gateway). Tests that need a second one
    opt in with `@pytest.mark.litellm` (module-level `pytestmark` or per test): the provider
    + its four rows are published into the holder, or — when the test builds the app
    (`client`) or says `registry=True` — registered through the admin path next to the
    gateway. The holder is reset afterwards.

    This fixture may build the app, which fills the process-global slots (probe hooks,
    feature backends …) the `reset_*` autouse fixtures empty before each test — so it names
    them as arguments: they must have run BEFORE the app is built, whatever the fixture
    names sort to."""
    marker = request.node.get_closest_marker("litellm")
    # a fresh environment has no second provider either
    if marker is None or request.node.get_closest_marker("empty_registry") is not None:
        yield
        return
    from app.schemas import model_catalog
    from tests import model_fixtures

    registry = bool(marker.kwargs.get("registry")) or "client" in request.fixturenames
    if registry:
        if "client" in request.fixturenames:
            request.getfixturevalue("client")  # create_app → init_db + the suite's gateway
        model_fixtures.register_litellm()
    else:
        model_fixtures.publish_litellm()
    yield
    model_catalog.reset()


def _suite_judge_calibrations() -> list[dict]:
    """The committed index plus a stand-in entry for every chat model of the catalog the
    test published — the suite's gateway models are no more "calibrated" than they are
    real, and a test about the `judge` role should not have to say so each time."""
    from app.evaluation import judge_calibration

    fingerprint = judge_calibration.current_fingerprint()

    def tier(name: str) -> dict:
        return {"record": name, "generated_at": "2026-12-01T00:00:00+00:00", "pairs": 0,
                "reps": 3, "kappa": {}}

    stand_ins = [{"fingerprint": fingerprint, "model": model_id,
                  "tiers": {"easy": tier("suite"), "hard": tier("suite-hard")},
                  "below_bar": []}
                 for model_id, row in _model_catalog.current().models.items()
                 if row.kind == _model_catalog.MODEL_KIND_CHAT]
    return [*REAL_JUDGE_CALIBRATIONS(), *stand_ins]


@pytest.fixture(autouse=True)
def suite_judge_calibrations(request, monkeypatch):
    """`@pytest.mark.committed_judge_calibrations` turns the stand-in off for one test."""
    if request.node.get_closest_marker("committed_judge_calibrations") is None:
        from app.evaluation import judge_calibration

        monkeypatch.setattr(judge_calibration, "entries", _suite_judge_calibrations)
    yield


@pytest.fixture(autouse=True)
def reset_model_role_overrides():
    # the model-role override snapshot is process-global (`services/model_roles`),
    # while `clean_tables` wipes the `platform_settings` rows after every test — drop the
    # snapshot before AND after so a role set in one test never leaks into the next.
    from app.services import model_roles

    model_roles.reset_overrides()
    yield
    model_roles.reset_overrides()


@pytest.fixture(autouse=True)
def reset_model_registry_slots():
    # the probe-hooks and embedding-guard slots are process-global
    # (`app.main` registers `ModelProbeHooks()` at import; `test_model_probe.py` sets
    # fakes), so a test asserting the empty slot (`require_probe_hooks` → 501) fails
    # whenever a sibling on the same xdist worker has imported the app first. Reset
    # BEFORE and after every test; the per-file `_hermetic` after-resets stay.
    from app.services import model_registry

    model_registry.set_probe_hooks(None)
    model_registry.set_embedding_guard(None)
    yield
    model_registry.set_probe_hooks(None)
    model_registry.set_embedding_guard(None)


@pytest.fixture(autouse=True)
def forget_test_deploy_methods():
    """a test that registers a fake deploy method (``pipeline.register_method`` in
    test_deploy_cancel / test_pipeline / test_spec_snapshots / …) must not leak it into a later
    test on the same xdist worker — test_method_capabilities asserts the four built-in methods
    exactly, and a leaked method turns it red purely on scheduling. Snapshot the registry before the
    test and drop every name it added afterwards (the built-ins are never touched)."""
    from app.deployer import pipeline as _pipeline

    before_methods = set(_pipeline._METHODS)
    before_caps = set(_pipeline._CAPABILITIES)
    yield
    for name in set(_pipeline._METHODS) - before_methods:
        _pipeline._METHODS.pop(name, None)
    for name in set(_pipeline._CAPABILITIES) - before_caps:
        _pipeline._CAPABILITIES.pop(name, None)
