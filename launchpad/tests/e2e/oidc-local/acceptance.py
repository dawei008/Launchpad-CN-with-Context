#!/usr/bin/env python3
"""The acceptance driver's sign-in and data-pages items against the local environment `env.sh up` started.

`integration/acceptance` (the command that accepts a deployed environment) walks the identity
provider's sign-in pages over HTTP and calls the console's API. Its offline tests run against
fakes; this script runs five of its items against the real things this directory starts —
a real Keycloak configured by the platform's own initializer, this checkout's Launchpad
backend behind the product's own nginx site, and the stand-in for COA's entry that checks
tokens with COA's own verifier — so the walk over Keycloak's real pages and the console's
real answers is exercised before the first run on a deployed environment:

    21  built-in administrator: local form, sign-out ends the session
    22  the first administrator replaces the temporary password and reaches the console
    23  a new user's first sign-in waits for approval
    24  disabling the account at the identity provider ends its session and its /v1 access credential
    32  signing out on either side ends the console session, and the data pages with it
    33  an expired account: refused at once, the data pages included; signing in again does not help
    34  the console session and a /v1 access credential each open only what they are for; neither opens COA's entry
    35  no admin console, lockout after wrong passwords, and nobody gets in by registering: the
        provider's page takes applications here, so an applicant holds nothing until an
        administrator approves in the console, a rejected application is deleted, and the
        sweep leaves real accounts alone (`--applications-closed` closes the page first, as an
        operator would: then there is no entry and no form)
    36  a class signs in at once (the entry here is nginx: the mechanics only, not the entry's limit)
    37  members: keys, the users API, a revoked workspace, who may build agents
    28  data pages: runtime configuration at the console's address, COA's API through the
        console's address with the console session only, who is refused, no token in any
        answer (needs 22 in the same invocation: the first administrator's password lives in
        this process only)

What stands in for AWS here (nothing in this script can reach AWS):

    SSM parameter            the built-in administrator's password `env.sh` generated
    the identity function    COA's own Lambda handler (`coa/idp/init/handler.py`), run in this
                             process against this Keycloak: add-user, disable-user, get-user,
                             delete-user are the deployment's code
    the applications function  the same module's `applications_handler` (list, approve, reject,
                             sweep), which is all the console's host may invoke for applications
    Secrets Manager          an in-memory store that handler writes the temporary passwords to
    Lambda's Invoke API      a loopback HTTP endpoint (`AWS_ENDPOINT_URL_LAMBDA`) the BACKEND is
                             pointed at, so its directory check (`services/idp_directory.py`)
                             sends its real `get-user` request and gets that handler's answer

With `--end-user-identity` (after item 22 in the same invocation) the second half of item 27
runs too — for whom a call to a COA tool is carried out
(launchpad/docs/cn/interfaces/coa-delegation.md). Both products' code is real: the backend trades the sign-in's refresh token at
this Keycloak and sends the tool call, signed; behind it are `delegation.py`'s loopback gateway
and COA's own dedicated service (`coa_service.py`, a second process on COA's interpreter —
`coa/.venv`, or the checkout `OIDC_E2E_COA_SRC` names): it verifies the token, resolves the
grant (the `Admin` group and the service identity hold one here, the run's member none) and
writes the audit line. The item is run on both kinds of gateway a deployment can have:

    (default)        nobody attached the interceptor: the backend puts the person's token into
                     `_meta` itself (the carried path), and the built-in administrator's
                     call is refused by COA — `coa.identity.no_user`, with COA's audit line
    --interceptor    the product's own command (`attach_policy_interceptor.py --apply`) attached
                     it, as `lpcoa-deploy up` / `upgrade` do: the token travels sealed
                     in the principal token and the function puts it on the call; the built-in
                     administrator's call is refused by the function, the console says why
                     (`gateway.data_identity_required`, reason `builtin_admin`) and COA sees
                     nothing of it

The driver reads the gateway (`GetGateway`, from the loopback control plane) to know which of
the two it is on, as it does on a deployed environment.
The tool is `query` (the only one with something behind it here; a deployment uses
`list_metrics`). There is no CloudWatch: the driver is handed the lines of the service's own
log file, as its JSON renderer wrote them, in the shape `logs:FilterLogEvents` returns.

Not covered: the driver's `identify` step, items 25, 26, 29, 30 and the first half of 27 (they
need AWS, a model gateway and COA's service runtime), IAM (whether the host role may invoke the
function), and the network paths of a deployment (provider to console, console host to entry).

    ./env.sh up
    ../../../backend/.venv/bin/python acceptance.py        # restarts the backend once, with the directory function
    ./env.sh down

Results go to `<state>/acceptance/<run id>/` (summary.json, one result.json per item), in the
format of the deployed-environment runs. Exit status: 0 when the chosen items pass.
"""

from __future__ import annotations

import argparse
import atexit
import dataclasses
import datetime
import http.server
import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
ENV_SH = str(HERE / "env.sh")
FUNCTION = "local-e2e-idp-init"
APPLICATIONS = "local-e2e-idp-applications"  # the narrow function the console decides applications through
SECRET_PREFIX = "local-e2e-idp/"  # noqa: S105 - a name prefix, not a secret
PARAMETER = "launchpad-console-password-e2e"
STUB_NAMESPACE = "ns-sales"  # the one data domain coa_entry_stub.py answers with
BUILTIN_ADMIN = "local-admin"  # the console's built-in administrator, as env.sh starts the backend (LAUNCHPAD_AUTH_USERNAME)

sys.dont_write_bytecode = True
sys.path.insert(0, str(REPO / "integration" / "acceptance"))
sys.path.insert(0, str(REPO / "integration" / "scripts"))


def env_vars() -> dict[str, str]:
    out = subprocess.run([ENV_SH, "vars"], check=True, capture_output=True, text=True).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


class LocalSecrets:
    """The few Secrets Manager calls the identity function and the driver make, in memory."""

    class exceptions:  # noqa: N801 - boto3's attribute name
        class ResourceExistsException(Exception):  # noqa: N818
            pass

        class ResourceNotFoundException(Exception):  # noqa: N818
            pass

    def __init__(self, initial: dict[str, str]) -> None:
        self.values = dict(initial)

    def get_secret_value(self, SecretId: str) -> dict[str, str]:  # noqa: N803 - boto3's parameter names
        if SecretId not in self.values:
            raise self.exceptions.ResourceNotFoundException(SecretId)
        return {"SecretString": self.values[SecretId]}

    def create_secret(self, Name: str, SecretString: str, Description: str = "") -> None:  # noqa: N803
        if Name in self.values:
            raise self.exceptions.ResourceExistsException(Name)
        self.values[Name] = SecretString

    def put_secret_value(self, SecretId: str, SecretString: str) -> None:  # noqa: N803
        self.values[SecretId] = SecretString

    def delete_secret(self, SecretId: str, ForceDeleteWithoutRecovery: bool = False) -> None:  # noqa: N803
        if SecretId not in self.values:
            raise self.exceptions.ResourceNotFoundException(SecretId)
        del self.values[SecretId]


class LocalFunction:
    """The identity functions: COA's handlers, called in this process (and by `LambdaEndpoint`)."""

    def __init__(self, handler: Any) -> None:
        # each name has the entry point the deployment gives it: the narrow one refuses every other action
        self.entry_points = {FUNCTION: handler.handler, APPLICATIONS: handler.applications_handler}
        self.lock = threading.Lock()
        self.calls: list[str] = []

    def run(self, event: dict[str, Any], name: str = FUNCTION) -> tuple[bool, dict[str, Any]]:
        with self.lock:  # the handler keeps module state; one call at a time
            self.calls.append(str(event.get("action")))
            try:
                return True, self.entry_points[name](event, None)
            except Exception as error:  # noqa: BLE001 - what Lambda reports as a function error
                return False, {"errorType": type(error).__name__, "errorMessage": str(error)[:300]}

    def invoke(self, FunctionName: str, Payload: bytes) -> dict[str, Any]:  # noqa: N803
        if FunctionName not in self.entry_points:
            raise RuntimeError(f"no such function here: {FunctionName}")
        ok, result = self.run(json.loads(Payload), FunctionName)
        answer: dict[str, Any] = {"Payload": io.BytesIO(json.dumps(result).encode())}
        if not ok:
            answer["FunctionError"] = "Unhandled"
        return answer


class LocalParameters:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = values

    def get_parameter(self, Name: str, WithDecryption: bool) -> dict[str, Any]:  # noqa: N803
        return {"Parameter": {"Value": self.values[Name]}}


def lambda_endpoint(function: LocalFunction) -> http.server.ThreadingHTTPServer:
    """Lambda's Invoke API on a loopback port: what the backend's boto3 client is pointed at."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            parts = self.path.split("?")[0].split("/")
            if len(parts) != 5 or parts[:3] != ["", "2015-03-31", "functions"] or parts[4] != "invocations" or parts[3] not in function.entry_points:
                self.send_response(404)
                self.end_headers()
                return
            ok, result = function.run(json.loads(body or b"{}"), parts[3])
            payload = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Amz-Executed-Version", "$LATEST")
            if not ok:
                self.send_header("X-Amz-Function-Error", "Unhandled")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def end_user_side(v: dict[str, str], state: Path) -> tuple[Any, Any, Any, str, Any, dict[str, str]]:
    """What stands behind the backend for item 27's second half: `delegation.py`'s gateway and
    COA's own dedicated service. Returns (the service, the gateway, a logs client, the namespace
    the service is pinned to, the loopback AWS endpoints, the settings a deployed console host
    has for them)."""
    sys.path.insert(0, str(REPO / "launchpad" / "backend"))
    import delegation  # noqa: PLC0415 - this directory's walk of the same contract

    out = state / "acceptance-coa"
    out.mkdir(exist_ok=True)
    service = delegation.CoaService(v, state, out)
    atexit.register(service.stop)  # a second process: it must not outlive this one, whatever happens below
    namespace = delegation.NAMESPACE
    service.grants({  # the first administrator is in the provider's Admin group; the service identity may read; nobody else
        "group:Admin": {"resource_roles": [{"role": "data-analyst", "resourceUID": namespace}]},
        f"sub:{service.principal}": {"resource_roles": [{"role": "mcp-service-reader", "resourceUID": namespace}]},
    })

    class Logs:
        """The service's log file as a log group: a line is stamped when it is first seen here."""

        def __init__(self) -> None:
            self.seen: list[int] = []
            self.lines(at=0)  # what the service wrote while starting is older than any call

        def lines(self, at: int | None = None) -> list[str]:
            written = service.log_file.read_text().splitlines() if service.log_file.exists() else []
            self.seen += [int(time.time() * 1000) if at is None else at] * (len(written) - len(self.seen))
            return written

        def filter_log_events(self, **kwargs: Any) -> dict[str, Any]:
            written = self.lines()
            return {"events": [{"timestamp": at, "message": line} for at, line in zip(self.seen, written, strict=True) if at >= kwargs["startTime"]]}

    # as a bootstrap leaves it: the keys in the bucket, nothing attached. Whether the interceptor is then attached
    # (`--interceptor`) is the caller's, with the product's own command
    _kms, aws, gateway, _runtime, settings = delegation.behind_the_backend(service)
    return service, gateway, Logs(), namespace, aws, settings


def control_plane(aws: Any) -> Any:
    """A `bedrock-agentcore-control` client on the loopback control plane: where the driver reads whether the
    gateway carries the interceptor (`ListGateways`, `GetGateway`), as it does on a deployed environment."""
    import boto3  # noqa: PLC0415 - the backend's interpreter has it

    return boto3.client("bedrock-agentcore-control", region_name="cn-northwest-1", endpoint_url=aws.control_endpoint,
                        aws_access_key_id="e2e-none", aws_secret_access_key="e2e-none")  # noqa: S106 - loopback, no credential


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--items", default="21,22,23,24,28,32,33,34,35,36,37",
                        help="the driver's items to run: 21 to 24, 28 (after 22) and 32 to 37")
    parser.add_argument("--class-size", type=int, default=5, help="item 36: accounts that sign in at once")
    parser.add_argument("--lockout-failures", type=int, default=30, help="item 35: wrong passwords before the realm locks the account")
    parser.add_argument("--run-id", default=time.strftime("local-%H%M%S", time.gmtime()))
    parser.add_argument("--check-seconds", type=int, default=60, help="how often the backend asks the directory (the deployment: 900)")
    parser.add_argument("--no-notice", action="store_true", help="item 24: disable the account without ending its sessions first, "
                        "so the console learns of it from its periodic directory check only")
    parser.add_argument("--without-directory-function", action="store_true", help="start the backend WITHOUT the identity function's "
                        "name, as a host deployed without that parameter would be: item 24 must then fail")
    parser.add_argument("--applications-closed", action="store_true", help="item 35: close the provider's application page first "
                        "(the operator's set-applications) and open it again afterwards; without it the page is as the realm has it")
    parser.add_argument("--end-user-identity", action="store_true", help="also run the second half of item 27 (needs 22 in --items): "
                        "for whom a COA tool call through the console is carried out")
    parser.add_argument("--interceptor", action="store_true", help="with --end-user-identity: attach the gateway interceptor first, with "
                        "the product's own command (the sealed path); without it the gateway has no interceptor (the carried path)")
    options = parser.parse_args(argv)
    if options.interceptor and not options.end_user_identity:
        parser.error("--interceptor is about the gateway behind item 27's second half: give --end-user-identity too")
    numbers = [int(n) for n in options.items.split(",") if n.strip()]
    if not numbers or set(numbers) - {21, 22, 23, 24, 28, 32, 33, 34, 35, 36, 37}:
        parser.error("--items: the local environment covers items 21 to 24, 28 and 32 to 37")
    if 28 in numbers and (22 not in numbers or numbers.index(22) > numbers.index(28)):
        parser.error("--items: 28 signs in as the first administrator, whose password only item 22 of the same invocation knows")
    if options.end_user_identity and 22 not in numbers:
        parser.error("--end-user-identity signs in as the first administrator, whose password only item 22 of the same invocation knows")

    v = env_vars()
    state = Path(v["STATE"])
    secret = lambda name: (state / "secrets" / name).read_text().strip()  # noqa: E731
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "*"

    # the identity function's own environment (coa/idp/init/handler.py), on this Keycloak
    # the provider's first administrator: login name `admin`, as in a deployed environment.
    # Its console account must come out as `admin` — the console's own built-in
    # administrator is `local-admin` and never takes that name (item 22).
    first_admin, first_admin_email = "admin", "coa.admin@example.com"
    secrets = LocalSecrets({
        f"{SECRET_PREFIX}bootstrap": secret("kc-bootstrap"),
        f"{SECRET_PREFIX}initial-admin-password": secret("coa-admin-password"),
    })
    os.environ.update({
        "IDP_INTERNAL_URL": v["KC_INTERNAL"], "IDP_ENTRY_ORIGIN": v["KC_ORIGIN"], "IDP_REALM": v["REALM"],
        "IDP_BOOTSTRAP_CLIENT_ID": "coa-idp-bootstrap", "IDP_BOOTSTRAP_SECRET_ARN": f"{SECRET_PREFIX}bootstrap",
        "IDP_ADMIN_USERNAME": first_admin, "IDP_ADMIN_EMAIL": first_admin_email,
        "IDP_ADMIN_PASSWORD_SECRET_ARN": f"{SECRET_PREFIX}initial-admin-password",
        "IDP_USER_SECRET_PREFIX": f"{SECRET_PREFIX}users/", "IDP_LOGIN_SECRET_PREFIX": f"{SECRET_PREFIX}login/",
        "IDP_LAUNCHPAD_ORIGIN": v["LP_ORIGIN"],
        "AWS_DEFAULT_REGION": "cn-northwest-1", "AWS_EC2_METADATA_DISABLED": "true",
    })
    sys.path.insert(0, str(Path(os.environ.get("OIDC_E2E_COA_SRC") or REPO / "coa") / "idp" / "init"))
    import handler  # noqa: PLC0415 - COA's Lambda handler; it reads the environment set above

    handler._secrets_client = secrets
    function = LocalFunction(handler)

    # the backend, restarted once with the directory function behind a loopback Invoke endpoint
    endpoint = lambda_endpoint(function)
    backend_env = {
        **os.environ,
        "LAUNCHPAD_OIDC_DIRECTORY_FUNCTION": "" if options.without_directory_function else FUNCTION,
        "LAUNCHPAD_OIDC_DIRECTORY_CHECK_SECONDS": str(options.check_seconds),
        "LAUNCHPAD_OIDC_APPLICATIONS_FUNCTION": APPLICATIONS,  # a host names it in its environment; here the name is not derivable
        "AWS_ENDPOINT_URL_LAMBDA": f"http://127.0.0.1:{endpoint.server_address[1]}",
    }
    backend_env.pop("NO_PROXY"), backend_env.pop("no_proxy")  # env.sh sets its own
    service = gateway = logs = control = None
    principal, pinned = "11111111-2222-4333-8444-555555555555", STUB_NAMESPACE
    if options.end_user_identity:
        # this process imports the interceptor's code (the gateway applies it); it never opens the backend's ledger through the ORM
        os.environ.update({"LAUNCHPAD_ENV_NAME": "e2e", "LAUNCHPAD_DATABASE_URL": f"sqlite:///{state}/acceptance-driver.db",
                           "LAUNCHPAD_COA_GATEWAY_TARGET": "coa", "AWS_ACCESS_KEY_ID": "e2e-none", "AWS_SECRET_ACCESS_KEY": "e2e-none"})
        service, gateway, logs, pinned, aws, settings = end_user_side(v, state)
        principal, control = service.principal, control_plane(aws)
        backend_env.update({"LAUNCHPAD_COA_GATEWAY_TARGET": "coa", "AWS_ACCESS_KEY_ID": "e2e-none", "AWS_SECRET_ACCESS_KEY": "e2e-none"})
        if options.interceptor:
            # what a deployed console host has in its environment: the interceptor switch, the resource map, the bundle
            # writer's settings and where its AWS clients go — the attach command and the sealing need all of it
            backend_env.update(settings)
    subprocess.run([ENV_SH, "backend"], check=True, env=backend_env, capture_output=True)
    fixture = state / "acceptance-fixture.json"
    if gateway is not None:
        if options.interceptor:
            import delegation  # noqa: PLC0415

            # the product's own command, run as on the console host; the ledger says "attached" only after its read-back
            attached = delegation.interceptor_command(state, settings, "--apply")
            print(f"the gateway interceptor: {attached.get('action')} by attach_policy_interceptor.py --apply", flush=True)
        else:
            import sqlite3  # noqa: PLC0415

            with sqlite3.connect(state / "launchpad.db", timeout=30) as db:  # the workspace's gateway, as the bootstrap would have recorded it
                row = db.execute("SELECT resources FROM workspaces WHERE id = 'default'").fetchone()
                resources = {**json.loads((row[0] if row else None) or "{}"), "gateway_url": gateway.url, "gateway_id": "gw-e2e"}
                db.execute("UPDATE workspaces SET resources = ? WHERE id = 'default'", (json.dumps(resources),))
        tools = ("list_metrics", "query", "describe_schema", "rag_retrieval", "translate_sparql", "graph_traversal")
        fixture.write_text(json.dumps({"calls": {tool: {"arguments": {"query": "revenue by region"} if tool == "query" else {}, "contains": []} for tool in tools}}))

    from lpcoa_acceptance import cli, items  # noqa: PLC0415
    from lpcoa_acceptance.evidence import Masker, Run, summarize, verdict_line  # noqa: PLC0415
    from lpcoa_acceptance.http import UrllibTransport  # noqa: PLC0415

    chosen = items.new_password()
    environ = {items.ADMIN_USER_VARIABLE: first_admin, items.ADMIN_PASSWORD_VARIABLE: chosen}
    evidence = state / "acceptance"
    # The names of the AWS side are not used by items 21 to 24; they only have to be well formed.
    args = cli.build_parser().parse_args([
        "--region", "cn-northwest-1", "--launchpad-env", "e2e", "--gateway-name", "launchpad-gw-e2e", "--target-name", "coa",
        "--runtime-arn", "arn:aws-cn:bedrock-agentcore:cn-northwest-1:000000000000:runtime/local_e2e_mcp_svc_launchpad-AbCdEf1234",
        "--coa-prefix", "local", "--coa-env", "e2e", "--identity-name", "launchpad",
        "--principal", principal, "--namespace-id", "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
        "--fixture", str(fixture), "--unpinned-namespace-id", "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff", "--audit-wait-seconds", "20",
        "--console-url", v["LP_ORIGIN"], "--issuer", v["ISSUER"], "--ca-file", str(state / "certs" / "ca.pem"),
        "--console-workspace", "default", "--console-user", BUILTIN_ADMIN, "--console-password-parameter", PARAMETER,
        "--first-admin-email", first_admin_email,
        "--evidence-dir", str(evidence), "--items", options.items, "--run-id", options.run_id, "--execute", "--ambient-credentials",
        "--first-admin-login", "--disable-wait-seconds", str(options.check_seconds + 60), "--poll-seconds", "2",
        "--concurrent-sign-ins", str(options.class_size), "--lockout-failures", str(options.lockout_failures),
    ])
    ids = cli.identifiers_from(args)
    problems = [check for check in cli.acceptance_checks(args, ids, numbers, environ) if not check.ok]
    if problems:
        print("refused:", "; ".join(f"{check.id}: {check.actual}" for check in problems), file=sys.stderr)
        return 2

    directory = function
    if options.no_notice:
        # Keycloak's own "disable" without the per-user logout the function adds: no logout
        # notification reaches the console, only its periodic check can find out.
        import idp_init  # noqa: PLC0415

        class Quiet:
            def invoke(self, FunctionName: str, Payload: bytes) -> dict[str, Any]:  # noqa: N803
                event = json.loads(Payload)
                if event.get("action") != "disable-user":
                    return function.invoke(FunctionName, Payload)
                config = handler._config()
                admin = idp_init.KeycloakAdmin(config)
                user = idp_init.find_user(admin, config, idp_init.normalize_email(event["email"]))
                found = user is not None
                if found:
                    admin.request("PUT", f"/{config.realm}/users/{user['id']}", {**user, "enabled": False})
                result = {"email": event["email"], "found": found, "enabled": False if found else None}
                return {"Payload": io.BytesIO(json.dumps(result).encode())}

        directory = Quiet()  # type: ignore[assignment]

    deps = items.Deps(
        transport=UrllibTransport(str(state / "certs" / "ca.pem")),
        ssm=LocalParameters({PARAMETER: secret("launchpad-admin-password")}),
        lambda_=directory, secrets=secrets,
        wiring=lambda argv: (3, {"ok": False, "error": "the local environment has no gateway", "checks": []}),
        now=lambda: datetime.datetime.now(datetime.UTC), monotonic=time.monotonic, sleep=time.sleep, environ=environ,
        # only the second half of item 27 asks for a client here: COA's log, and the gateway as the control plane has it
        aws=lambda service: control if service == "bedrock-agentcore-control" else logs,
    )
    run = Run(options.run_id, evidence / options.run_id, v["LP_ORIGIN"])
    run.evidence_dir.mkdir(parents=True, exist_ok=True)
    masker = Masker([chosen, *secrets.values.values(), secret("launchpad-admin-password")])
    # the entry stand-in (coa_entry_stub.py) serves one data domain, and its id is not a UUID
    ctx = items.Context(args, dataclasses.replace(ids, namespace_id=STUB_NAMESPACE), deps, run, masker)
    # the function's names here are local ones, not `<prefix>-<env>-idp-…`
    ctx.directory.function = FUNCTION
    ctx.directory.applications_function = APPLICATIONS
    ctx.directory.user_secret_prefix = f"{SECRET_PREFIX}users/"
    ctx.directory.initial_admin_secret = f"{SECRET_PREFIX}initial-admin-password"

    print(f"run {options.run_id} -> {v['LP_ORIGIN']} (issuer {v['ISSUER']}); evidence: {run.evidence_dir}", flush=True)
    for number in numbers:
        if number == items.IDP_SURFACE and options.applications_closed:
            switched = function.run({"action": "set-applications", "open": False})
            print(f"item 35 with the application page closed by an operator: {json.dumps(switched[1].get('registration'))}", flush=True)
            try:
                items.RUNNERS[number](ctx)
            finally:
                function.run({"action": "set-applications", "open": True})
            continue
        items.RUNNERS[number](ctx)
        if number == 22 and options.end_user_identity:
            from lpcoa_acceptance import identity  # noqa: PLC0415

            everywhere_else = ctx.ids  # the data pages' stand-in serves another data domain than the one COA's service is pinned to
            ctx.ids = dataclasses.replace(ctx.ids, namespace_id=pinned)
            try:
                with ctx.item(items.COA_TOOLS) as it:  # the second half only: there is no gateway target to smoke-test here
                    identity.end_user(ctx, it, tool="query")
            finally:
                ctx.ids = everywhere_else
            numbers = [*numbers, items.COA_TOOLS]
    left = items.teardown(ctx) if set(numbers) - {21, 22, 28} else []
    summary = summarize(run, items.TITLES, numbers, {
        "deployment": {"prefix": "local", "env": "e2e", "region": "none (local Keycloak and backend)"},
        "steps": [{"step": "teardown: what the run created", "status": "done", "detail": left}],
        "left_behind": items.left_behind(ctx),
    })
    asked = [action for action in function.calls if action == "get-user"]
    print(f"the backend and the driver asked the identity function get-user {len(asked)} time(s)")
    print(verdict_line(summary))
    if service is not None:
        service.stop()
    endpoint.shutdown()
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
