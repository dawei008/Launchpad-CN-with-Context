"""FastAPI application factory."""

import logging
from typing import Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

import app.deployer.byoc  # noqa: F401 — registers the byoc (bring your own code) method
import app.deployer.harness_local  # noqa: F401 — registers the self-built harness method (方式B)
import app.deployer.zip_runtime  # noqa: F401 — registers the zip_runtime method
from app.core.config import BUILTIN_ADMIN_USERNAME, admin_password_problem, get_settings
from app.core.db import SessionLocal, init_db
from app.core.display_time import DisplayTimeJSONResponse
from app.core.errors import register_error_handlers
from app.core.logging import configure_logging
from app.core.route_policy import enforce_route_policy
from app.core.version import PRODUCT_VERSION
from app.deployer import build_dirs
from app.deployer.pipeline import install_shutdown_hook, resume_pending_jobs
from app.evaluation.engine import set_engine
from app.evaluation.executor import set_job_runner, set_runtime_executor
from app.evaluation.online_routers import router as online_eval_router
from app.evaluation.online_scheduler import start_online_scheduler
from app.evaluation.pipeline_routers import router as eval_pipelines_router
from app.evaluation.pipeline_routers import (
    sweep_interrupted_from_sessions_jobs,
    sweep_interrupted_pipelines,
)
from app.evaluation.plan.assets import resume_operations as resume_evaluation_assets
from app.evaluation.plan.generation import sweep_interrupted as sweep_interrupted_plan_generations
from app.evaluation.plan.routers import PlanBodyCap
from app.evaluation.plan.routers import router as eval_plan_router
from app.evaluation.routers import router as evaluation_router
from app.evaluation.runtime_executor import RuntimeExecutor, inprocess_job_runner
from app.evaluation.service import resume_interrupted_runs, sweep_token_files
from app.evaluation.strands_engine import StrandsEngine
from app.optimization.canary_routers import router as runtime_canaries_router
from app.optimization.canary_service import (
    clear_stale_running_actions as clear_stale_canary_actions,
)
from app.optimization.legacy_experiments import count_legacy_experiment_rows
from app.routers.account_applications import router as account_applications_router
from app.routers.agent_skills import router as agent_skills_router
from app.routers.agents import router as agents_router
from app.routers.announcements import router as announcements_router
from app.routers.api_access import public_router as api_access_public_router
from app.routers.api_access import router as api_access_router
from app.routers.auth import OPEN_CONSOLE_REMEDY, auth_middleware
from app.routers.auth import enabled as auth_enabled
from app.routers.auth import router as auth_router
from app.routers.capabilities import router as capabilities_router
from app.routers.channels import public_router as channels_public_router
from app.routers.channels import router as channels_router
from app.routers.chat import router as chat_router
from app.routers.data_grants import router as data_grants_router
from app.routers.data_pages import router as data_pages_router
from app.routers.governance import router as governance_router
from app.routers.identity import router as identity_router
from app.routers.memory import router as memory_router
from app.routers.memory_resources import router as memory_resources_router
from app.routers.model_providers import router as model_providers_router
from app.routers.model_roles import router as model_roles_router
from app.routers.observability import router as observability_router
from app.routers.observability import traces_router as chat_traces_router
from app.routers.overview import router as overview_router
from app.routers.policy_engines import router as policy_engines_router
from app.routers.public_api import router as public_router
from app.routers.registry import router as registry_router
from app.routers.system_agents import router as system_agents_router
from app.routers.tools import router as tools_router
from app.routers.users import router as users_router
from app.routers.videos import router as videos_router
from app.routers.workspaces import router as workspaces_router
from app.services import (
    build_info,
    byoc_uploads,
    chat_turns,
    embedding_guard,
    kb_retirement,
    memory_backend,
    model_registry,
    model_roles,
    policy_audit,
    policy_backend,
    policy_enforcement,
    registry_backend,
)
from app.services.attachment_body import AttachmentBodyCap
from app.services.memory_selfhosted import SelfHostedMemoryBackend
from app.services.model_probe import ModelProbeHooks
from app.services.policy_cedar import CedarEngine
from app.services.registry_local import LocalRegistryBackend
from app.services.snapshots import backfill_baselines as backfill_snapshot_baselines
from app.system_agents import auto_repair as system_agents_auto_repair
from app.system_agents import service as system_agents_service

API_DESCRIPTION = """AgentCore Launchpad — enterprise agent platform.

The `/v1` endpoints are the **public surface for programs** (a person's access
credential in `Authorization: Bearer`; sync + SSE streaming invoke). `/api/*` endpoints
back the console UI and share the same invoke chain, so behavior is identical across both
entrances.
"""


async def hsts(request, call_next):
    response = await call_next(request)
    response.headers.setdefault(
        "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
    )
    return response


def _health_route(started: dict[str, Any]):
    """`GET /api/health` for a process that was started on the build `started`."""

    async def health() -> dict[str, Any]:
        settings = get_settings()
        return {
            "status": "ok",
            "version": PRODUCT_VERSION,
            "region": settings.region,
            # which environment this backend is: the scripts that drive a backend over HTTP
            # (backend/scripts/_env_guard.py) and the e2e suites check it
            # before they change anything. Always a name — the settings do not load without one
            "env_name": settings.env_name,
            # additive: the commit THIS PROCESS runs — {sha, short, built_at,
            # source}, read once at start (an update that does not restart the backend must
            # not make it report the new commit) — and dist_sha: the commit the
            # console bundle on disk was built from, read now. Every key null when no build
            # stamp exists (services/build_info.py)
            "build": {**started, "dist_sha": build_info.served_dist_sha()},
        }

    return health


def _assert_production_is_authenticated(settings) -> None:
    """Refuse to build an unauthenticated app in production mode.

    The per-request guard in `auth_middleware` is the real control (it is the only
    place the caller's address is known). This assertion exists so a misconfigured
    production launch fails at boot with one clear message instead of serving a
    console that 403s every request.
    """
    if settings.run_mode != "prod":
        return
    _assert_production_admin_has_its_name(settings)
    _assert_production_admin_password_is_strong(settings)
    if settings.allow_open_console:
        return
    if not auth_enabled(settings):
        raise RuntimeError(
            "Refusing to start in production mode without console authentication. "
            + OPEN_CONSOLE_REMEDY
        )


def _assert_production_admin_has_its_name(settings) -> None:
    """Refuse to build a production app whose built-in administrator is not `local-admin`.

    The name is one constant (`core.config.BUILTIN_ADMIN_USERNAME`) on purpose: the
    identity provider's first administrator is `admin`, and a built-in account called
    `admin` again would take that name in the console (the person becomes `admin-2`).
    The runbooks, the host scripts and the acceptance drivers all say `local-admin`; a
    production console that answers to another name would be one nobody can sign in to
    on the day the provider is down.
    """
    if settings.auth_password is None:
        return  # no built-in administrator at all: the open-console assertion decides
    if settings.auth_username != BUILTIN_ADMIN_USERNAME:
        raise RuntimeError(
            "Refusing to start in production mode: the built-in administrator is named "
            f"{BUILTIN_ADMIN_USERNAME!r}, not {settings.auth_username!r} "
            "(LAUNCHPAD_AUTH_USERNAME). Remove the setting or set it to that name."
        )


def _assert_production_admin_password_is_strong(settings) -> None:
    """Refuse to build a production app whose built-in administrator password is weak.

    That sign-in is reachable from the internet and is the one password this console
    checks. Refusing to START — rather than refusing the sign-in later — surfaces the
    mistake at deployment, not on the day the break-glass account is needed, and a running
    console never accepts a guessable password. The check lives here and not in a
    `Settings` validator on purpose: a validation error prints its input, and the input
    is the password.
    """
    if settings.auth_password is None:
        return
    problem = admin_password_problem(
        settings.auth_password.get_secret_value(), settings.auth_username
    )
    if problem:
        raise RuntimeError(
            "Refusing to start in production mode: the built-in administrator's password "
            f"(LAUNCHPAD_AUTH_PASSWORD) is too weak for production — {problem}. Generate one, "
            "e.g. `openssl rand -base64 30`, store it where the host reads it and restart."
        )


_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


def _warn_local_return_url(settings) -> bool:
    """Warn (once per boot) when a prod console still derives the as_user 3LO
    return URL from the dev default ``http://localhost:5173``.

    AgentCore Identity redirects the user's BROWSER there after IdP consent,
    and the deployer allow-lists it on every as_user agent's workload identity
    — on a real deployment that page does not exist for the user. Not fatal:
    a console without as_user tools never uses it. Returns whether it warned.
    """
    if settings.run_mode != "prod":
        return False
    return_url = settings.resolved_oauth_return_url()
    if (urlsplit(return_url).hostname or "").lower() not in _LOCAL_HOSTS:
        return False
    logging.getLogger("launchpad").warning(
        "run_mode=prod but the as_user (3LO) OAuth return URL is %s — set "
        "LAUNCHPAD_PUBLIC_BASE_URL to the console's public origin (e.g. "
        "https://console.example.com) or LAUNCHPAD_OAUTH_RETURN_URL, then redeploy "
        "agents with as_user tools; see docs/identity.md §7",
        return_url,
    )
    return True


def _backfill_replay_sessions() -> None:
    """Record, once, who started each replay without a recorded initiator
    (`services/replay_sessions`). Fail-soft: a ledger that cannot be read now is tried
    again at the next start — but until it succeeds those replays have no initiator on
    record, so it is logged as an error, not a warning."""
    from app.core.db import SessionLocal
    from app.services import replay_sessions

    db = SessionLocal()
    try:
        replay_sessions.backfill(db)
    except Exception:  # noqa: BLE001 — never keeps the console from starting
        db.rollback()
        logging.getLogger("launchpad").exception(
            "replays without a recorded initiator could not be recorded — until a start "
            "succeeds they are read under the rules for a session that is not a replay")
    finally:
        db.close()


def _load_model_role_overrides() -> None:
    db = SessionLocal()
    try:
        model_roles.load_overrides(db)
    finally:
        db.close()


def create_app(resume_jobs: bool = False) -> FastAPI:
    configure_logging()  # level + logger name on every record
    settings = get_settings()
    _assert_production_is_authenticated(settings)
    _warn_local_return_url(settings)
    app = FastAPI(
        title=f"{settings.app_name} API",
        version=PRODUCT_VERSION,
        description=API_DESCRIPTION,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
        # Console authorization for every /api route lives in one auditable,
        # default-deny table instead of per-route Depends(require_admin).
        dependencies=[Depends(enforce_route_policy)],
        # every JSON body's times in the display zone (app/core/display_time.py)
        default_response_class=DisplayTimeJSONResponse,
    )

    if settings.run_mode == "prod":
        # Production is HTTPS-only: pin it in the browser.
        app.middleware("http")(hsts)

    # Register before auth so Starlette's reverse middleware stack keeps auth
    # outermost while this exact-route gate still runs before multipart parsing.
    app.middleware("http")(byoc_uploads.upload_body_limit_middleware)
    app.middleware("http")(auth_middleware)
    app.add_middleware(PlanBodyCap)  # ingress byte cap for evaluation-plan writes
    app.add_middleware(AttachmentBodyCap)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    register_error_handlers(app)
    init_db()
    # the model registry is the catalog. The snapshot every `schemas.agent` view reads
    # is published from the ledger (empty until somebody registers a provider); the 30 s
    # stamp check covers a second process.
    model_registry.publish_from_ledger()
    model_registry.install_refresher()
    # The administrator's model-role overrides
    # (`platform_settings`) win over env / yaml — load them into the snapshot
    # `get_settings` re-applies on every rebuild, before any route reads a model id.
    _load_model_role_overrides()
    # the probe + credential slots behind Settings → Model Providers. Real
    # collaborators (httpx, DNS, the `ssm` / Identity funnel clients, the Global bearer
    # client); nothing runs until an admin clicks Probe / Register credential.
    model_registry.set_probe_hooks(ModelProbeHooks())
    if "registry" in settings.features:
        # The local Registry is ledger-backed: it exists as soon as the ledger does.
        registry_backend.set_backend(LocalRegistryBackend())
    # --- CN memory/KB ---
    if "memory" in settings.features:
        # Self-hosted Memory: S3 snapshots + OpenSearch k-NN + SQS extraction.
        # Registered whenever the feature is on; a workspace without the substrate
        # answers 503 `memory.not_provisioned` per call rather than
        # hiding the module.
        memory_backend.set_backend(SelfHostedMemoryBackend())
    # the embedding row may change only while every vector index is empty
    # (409 embedding.reindex_required otherwise), and the Settings page warns when an
    # installed preset's snapshot pins an older catalog than the ledger's.
    embedding_guard.install()
    model_registry.add_warning_producer(system_agents_service.catalog_snapshot_warnings)
    # the installed-preset auto-repair sweep — one scheduler per process (its
    # thread starts lazily) + the registry listener that debounces a sweep after every
    # catalog-shaping write; both triggers honour `system_presets_auto_repair`
    system_agents_auto_repair.install()
    # --- end CN memory/KB ---
    if "policy" in settings.features:
        # Self-hosted Policy: Cedar evaluated in-process by cedarpy; the ledger +
        # S3 hold the policies. Registered whenever the feature is on; the router below
        # is mounted only with it, and answers 503 `feature.unavailable` if a test
        # clears the slot.
        policy_backend.set_backend(CedarEngine())
        if settings.policy_audit_enabled:
            # every decision row is mirrored to CloudWatch /launchpad/policy/decisions
            # by a batched, fail-soft background sink (the ledger stays the record).
            policy_audit.install(policy_audit.CloudWatchDecisionSink.from_settings())
    app.include_router(auth_router)
    app.include_router(data_pages_router)  # nginx's auth subrequest for the data pages
    app.include_router(data_grants_router)  # a data domain's grant by login name
    app.include_router(overview_router)
    app.include_router(capabilities_router)  # feature set the console navigation renders
    app.include_router(announcements_router)
    app.include_router(videos_router)  # hub-global video library (published) + admin drafts
    app.include_router(agents_router)
    app.include_router(agent_skills_router)  # attach-without-registering skill sources
    app.include_router(tools_router)
    app.include_router(identity_router)  # Connections + Connection-bound gateway targets
    app.include_router(registry_router)
    app.include_router(system_agents_router)
    app.include_router(eval_plan_router)  # the "generate an evaluation plan" wizard
    app.include_router(chat_router)
    app.include_router(memory_router)  # read-only short-/long-term memory console
    app.include_router(memory_resources_router)  # memory resource lifecycle (create/delete)
    app.include_router(governance_router)
    if "policy" in settings.features:
        app.include_router(policy_engines_router)  # Global model: engines, policies, attachments
    app.include_router(observability_router)
    app.include_router(chat_traces_router)  # Chat Inspector trace rail (/api/traces/{session_id})
    # --- CN evaluation / optimization ---
    # Mounted only when the feature is on (capabilities drive both navigations);
    # with the feature off the paths answer 404 like any unknown route.
    if "evaluation" in settings.features:
        # the Strands engine (SCORE NOW, in-process dev), the worker executor (prod)
        # and the worker's own job dispatcher for the in-process executor — one code path
        set_engine(StrandsEngine())
        set_runtime_executor(RuntimeExecutor())
        set_job_runner(inprocess_job_runner)
        app.include_router(evaluation_router)
        app.include_router(online_eval_router)
        app.include_router(eval_pipelines_router)  # V2 data processing: sessions → datasets
    if "optimization" in settings.features:
        # canaries only: there are no configuration-experiment routes
        app.include_router(runtime_canaries_router)
    # --- end CN evaluation / optimization ---
    app.include_router(users_router)  # admin-only console account management
    # applying for an account (public redirect) and deciding applications (admin)
    app.include_router(account_applications_router)
    app.include_router(workspaces_router)  # environments + the request-boundary grants
    app.include_router(model_providers_router)  # admin-only Settings → Model Providers
    app.include_router(model_roles_router)  # model roles (GET for members, admin writes)
    app.include_router(api_access_router)  # a person's /v1 access credentials (console side)
    app.include_router(api_access_public_router)  # … and a program's pairing (/v1/auth)
    app.include_router(channels_router)  # binding an account to a chat channel's sender
    app.include_router(channels_public_router)  # … and the channel process's side
    app.include_router(public_router)
    if resume_jobs:
        # Unified sign-in: the periodic check that an account the identity provider no
        # longer lets sign in loses its console account and /v1 credentials (no-op unless the
        # provider's administration function is configured).
        from app.services import idp_directory

        idp_directory.watch.start(settings)
        # … and the pass that forgets sign-ins and `/v1` access credentials whose time has
        # run out, keeps the credentials' refresh tokens alive at the provider, and has
        # the refresh tokens of what was forgotten revoked there — retrying the ones the
        # provider could not be asked about (no-op without unified sign-in).
        from app.services import token_revocation

        token_revocation.sweep.start(settings)
        # … and the pass that keeps the sign-in page's "apply for an account" in step with
        # the provider's registration page (no-op where nobody applies through the console).
        from app.services import idp_applications

        idp_applications.watch.start(settings)
        # a SIGTERM to the service (systemctl restart → the whole control
        # group) marks this process as stopping, so a build subprocess it kills leaves its
        # stage `interrupted` (resumed at the next start) instead of a terminal failure.
        install_shutdown_hook()
        # only a live request of THIS process can hold a turn claim
        chat_turns.clear_stale_turn_claims()
        # an environment upgraded from a release with knowledge bases: their key leaves the
        # stored specs before anything packages one, their storage goes in the background
        kb_retirement.start()
        # snapshot #1 ("baseline") for live agents without a spec snapshot (upstream
        # #277), so the scorecards have a version to read; ledger-only, idempotent
        baselined = backfill_snapshot_baselines()
        if baselined:
            logging.getLogger("launchpad").info(
                "recorded a baseline spec snapshot for %d agent(s)", baselined
            )
        # a version a canary published without the carrier (a promoted
        # candidate, a rollback's restore version) carries no asker identity to the Gateway
        # while its agent's row says it does. The rows are put right, once each, so those
        # agents read as due a re-publish; ledger-only, nothing is published
        corrected = policy_enforcement.correct_canary_carrier_stamps()
        if corrected:
            logging.getLogger("launchpad").warning(
                "%d agent(s) run a version a canary published without the asker's identity "
                "and are marked for a re-publish: %s", len(corrected), ", ".join(corrected)
            )
        # the local build-dir retention sweep runs BEFORE the interrupted jobs are
        # resumed, so no package stage is writing under data/builds while it deletes
        build_dirs.startup_sweep(settings)
        resumed = resume_pending_jobs()
        if resumed:
            logging.getLogger("launchpad").info(
                "resumed %d interrupted deploy/bootstrap job(s)", len(resumed)
            )
        # sweep the installed presets of EVERY workspace once the host has
        # finished booting (`system_presets_auto_repair_start_delay_s`, default 60 s) — the
        # resumed jobs above keep their rows `deploying`, so the sweep skips them
        system_agents_auto_repair.schedule_startup(settings)
        if "policy" in settings.features:
            # ingest the gateway interceptor's decision lines into
            # policy_decisions — a no-op while Settings.policy_gateway_interceptor is off
            policy_audit.start_gateway_ingest(settings)
        # evaluation-assets operations an authorized caller approved and that a
        # restart interrupted (queued/running) resume from their persisted intents
        resumed_assets = resume_evaluation_assets()
        if resumed_assets:
            logging.getLogger("launchpad").info(
                "resumed %d interrupted evaluation-assets operation(s)", len(resumed_assets)
            )
        # --- CN evaluation / optimization ---
        from app.services import policy_engines, policy_gateway_publish

        if "policy" in settings.features:
            # a policy without an engine: its workspace's policies (one implicit set,
            # the workspace mode / switches) get one default engine per workspace, attached
            # to the workspace gateway when the stored posture was live — idempotent, journalled
            migrated = policy_engines.migrate_once()
            if migrated:
                logging.getLogger("launchpad").info(
                    "policy: %d workspace(s) migrated to the engine model", len(migrated))
        if policy_gateway_publish.configured():
            # a gateway bundle whose write failed after its install is written now,
            # and so is any bundle that does not say what the hub would
            # compose — the global kill switch included, so this runs with the switch OFF too
            db = SessionLocal()
            try:
                rewritten = policy_gateway_publish.reconcile(db)
            except Exception:  # noqa: BLE001 — the next publish retries it
                logging.getLogger("launchpad").exception("gateway bundle reconcile failed")
                rewritten = []
            finally:
                db.close()
            if rewritten:
                logging.getLogger("launchpad").info(
                    "rewrote %d pending gateway bundle(s)", len(rewritten))
            policy_gateway_publish.start_reconciler()  # every 300 s (+ jitter) while on
        if "evaluation" in settings.features:
            # a replay without a recorded initiator gets one, once: a
            # replay is read by its initiator and an administrator (`replay_sessions`)
            _backfill_replay_sessions()
            # token files (I9) whose job no watcher will see again go first
            swept_tokens = sweep_token_files()
            if swept_tokens:
                logging.getLogger("launchpad").info(
                    "deleted %d orphaned eval token file(s)", len(swept_tokens))
            resumed_evals = resume_interrupted_runs()
            if resumed_evals:
                logging.getLogger("launchpad").info(
                    "reconciling %d interrupted eval run(s): %s",
                    len(resumed_evals), ", ".join(resumed_evals),
                )
            if settings.online_eval_enabled:
                start_online_scheduler(settings)
        if "optimization" in settings.features:
            legacy_rows = count_legacy_experiment_rows()
            if legacy_rows:
                logging.getLogger("launchpad").info(
                    "legacy configuration-experiment rows: %d; their routes are retired",
                    legacy_rows,
                )
            stale_canaries = clear_stale_canary_actions()
            if stale_canaries:
                logging.getLogger("launchpad").info(
                    "cleared stale Runtime Canary action(s) on: %s", ", ".join(stale_canaries),
                )
        # --- end CN evaluation / optimization ---
        # a from-sessions dataset job the restart interrupted is failed, not
        # re-run (its dataset write is the last step; see pipeline_routers)
        # an evaluation-plan generation the restart interrupted is failed with the reason
        # (nothing was created; the person starts it again from the wizard)
        swept_generations = sweep_interrupted_plan_generations()
        if swept_generations:
            logging.getLogger("launchpad").info(
                "failed %d interrupted evaluation-plan generation(s)", len(swept_generations)
            )
        swept_from_sessions = sweep_interrupted_from_sessions_jobs()
        if swept_from_sessions:
            logging.getLogger("launchpad").info(
                "failed %d interrupted from-sessions job(s)", len(swept_from_sessions)
            )
        # upstream #239: a data pipeline run is a daemon thread; a row the
        # restart left `running` is failed honestly, not re-run (same reason as above)
        swept_pipelines = sweep_interrupted_pipelines()
        if swept_pipelines:
            logging.getLogger("launchpad").info(
                "failed %d interrupted data pipeline run(s)", len(swept_pipelines)
            )

    # read here, once: this is the moment the process starts
    app.add_api_route(
        "/api/health", _health_route(build_info.started_build()), methods=["GET"]
    )

    return app


app = create_app(resume_jobs=True)
