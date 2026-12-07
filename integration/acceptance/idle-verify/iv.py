#!/usr/bin/env python3
"""Does a turn still get its answer after the session has been idle long enough for AgentCore to end its runtime?

    iv.py accounts-create            the round's test administrator and members (identity provider, console)
    iv.py accounts-status            read-only: what exists of them
    iv.py agent-create               one Harness agent with COA's gateway tools, built by the test administrator
    iv.py agent-status
    iv.py trials <plan.json>         warm every session, wait each trial's idle time, send again; writes a result file
    iv.py conversations              read-only: how many conversations each account has on the agent
    iv.py cleanup-credentials / cleanup-agent / cleanup-accounts

Every identifier comes from the deployment's variable file (IV_ENV_FILE); nothing is hard-coded here. State (the
accounts' generated passwords, the agent's id, the API credentials) is kept in IV_STATE_DIR, outside any git
checkout, readable by the owner only, and removed by the cleanup commands. Nothing secret is printed.

The administrator used for approving accounts, granting a permission and deleting the agent is THIS ROUND'S
test administrator (a member of the provider's console-administrators group), never the built-in one and never
a person's own account. IV_ADMIN names its login; IV_PREFIX the prefix of everything created.
"""

from __future__ import annotations

import json
import os
import secrets
import shlex
import string
import sys
import threading
import time
from pathlib import Path
from typing import Any

def required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        sys.exit(f"iv.py: set {name} (see README.md)")
    return value


ENV_FILE = Path(required("IV_ENV_FILE"))  # the deployment's variable file
STATE_DIR = Path(required("IV_STATE_DIR"))  # outside any git checkout
DRIVER = Path(os.environ.get("IV_DRIVER") or Path(__file__).resolve().parents[1])  # integration/acceptance
CA_FILE = required("IV_CA_FILE")  # the certificate authority of the console and the entry
PROFILE = os.environ.get("IV_PROFILE") or None  # an AWS profile; unset: the ambient credentials
PREFIX = os.environ.get("IV_PREFIX", "e2e-idle")
ADMIN = os.environ.get("IV_ADMIN", f"{PREFIX}-adm")
MEMBERS = os.environ.get("IV_MEMBERS", "a b c d e f g h").split()
ADMIN_GROUP, MEMBER_GROUP = "launchpad-admins", "launchpad-users"
PERMISSION = "agents.deploy"  # also what "try a tool" in the console needs
QUESTION = "What is the total amount of all orders with status PAID?"
EXPECTED = "14746.5"
PROMPT = (
    f"{QUESTION} Call the query tool once with exactly this question and answer with the number. "
    "If the tool fails, quote its error text word for word."
)
STATE = STATE_DIR / "state.json"

sys.path.insert(0, str(DRIVER))
import boto3  # noqa: E402
from botocore.config import Config  # noqa: E402
from lpcoa_acceptance import idp  # noqa: E402
from lpcoa_acceptance.console import Console  # noqa: E402
from lpcoa_acceptance.http import Agent, HttpError, UrllibTransport  # noqa: E402


def variables() -> dict[str, str]:
    found = {}
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#") and "=" in line:
            name, value = line.split("=", 1)
            parts = shlex.split(value)
            found[name] = parts[0] if parts else ""
    return found


V = variables()
if V["SCL_PREFIX"] in ("", "coa") or not V["LPCOA_COA_ENV"] or not PREFIX.startswith("e2e-"):
    sys.exit("iv.py: refused: the prefix or the environment name is not this round's")
ORIGIN, WORKSPACE = V["SCL_LAUNCHPAD_ORIGIN"], V["LPCOA_CONSOLE_WORKSPACE_ID"]
ISSUER = V["LPCOA_ENTRY_ORIGIN"] + "/idp/realms/platform"
FUNCTION = f"{V['SCL_PREFIX']}-{V['LPCOA_COA_ENV']}-idp-init"
SECRET_PREFIX = f"{V['SCL_PREFIX']}-{V['LPCOA_COA_ENV']}-idp/users/"
TARGET = V["LPCOA_TARGET_NAME"]
session = boto3.Session(profile_name=PROFILE, region_name=V["LPCOA_REGION"])


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def load() -> dict[str, Any]:
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {"accounts": {}}


def save(state: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=1), encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(STATE)


def invoke(event: dict) -> dict:
    client = session.client("lambda", config=Config(read_timeout=300, retries={"total_max_attempts": 1}))
    response = client.invoke(FunctionName=FUNCTION, Payload=json.dumps(event).encode())
    body = json.loads(response["Payload"].read().decode() or "null")
    if response.get("FunctionError") or not isinstance(body, dict):
        sys.exit(f"iv.py: {event.get('action')} was not done: {str(body)[:300]}")
    return body


def console() -> Console:
    return Console(Agent(UrllibTransport(CA_FILE)), ORIGIN, WORKSPACE)


def new_password() -> str:
    alphabet = string.ascii_letters + string.digits
    while True:
        value = "".join(secrets.choice(alphabet) for _ in range(28)) + secrets.choice("-_.") + secrets.choice(string.digits)
        if any(c.islower() for c in value) and any(c.isupper() for c in value):
            return value


def login_of(tag: str) -> str:
    return ADMIN if tag == "adm" else f"{PREFIX}-{tag}"


def signed_in(tag: str, state: dict[str, Any] | None = None) -> Console:
    """A console session of one of this round's accounts (a new cookie jar)."""
    row = (state or load())["accounts"][tag]
    user = console()
    result = user.sso_sign_in(idp.Account(row["login"], row["password"]), ISSUER)
    if result.kind != "console":
        sys.exit(f"iv.py: {row['login']} did not get into the console: {result.brief()}")
    return user


def row_view(row: dict | None) -> dict | None:
    if row is None:
        return None
    return {
        "role": row.get("role"),
        "status": row.get("status"),
        "workspaces": row.get("workspace_ids") or row.get("workspaces"),
        "permissions": sorted(k for k, v in (row.get("permissions") or {}).items() if v),
    }


# ── accounts ────────────────────────────────────────────────────────────────────────────────────────────


def open_account(tag: str, groups: list[str], state: dict[str, Any]) -> dict[str, Any]:
    login = login_of(tag)
    email = f"{login}@example.com"
    opened = invoke({"action": "add-user", "username": login, "email": email, "groups": groups, "resetPassword": False})
    stored = str(opened.get("passwordSecretName") or "")
    if not opened.get("created") or not stored.startswith(SECRET_PREFIX):
        return {"login": login, "stopped": f"not created anew or not under this environment's prefix: created={opened.get('created')}"}
    chosen = new_password()
    state["accounts"][tag] = {"login": login, "email": email, "password": chosen, "groups": groups, "created": now()}
    save(state)  # before the temporary password is replaced: a failure half-way loses nothing
    # The temporary password of an account this round has just created: used once, here, and never kept.
    temporary = str(session.client("secretsmanager").get_secret_value(SecretId=stored)["SecretString"])
    first = console().sso_sign_in(idp.Account(login, temporary, new_password=chosen), ISSUER)
    del temporary
    return {"login": login, "groups": groups, "first_sign_in": first.brief()}


def accounts_create() -> dict:
    state = load()
    out: dict[str, Any] = {"started": now(), "accounts": {}}
    if "adm" not in state["accounts"]:
        out["accounts"]["adm"] = open_account("adm", [ADMIN_GROUP, MEMBER_GROUP], state)
    admin = signed_in("adm", state)
    seen = admin.auth_status()
    out["administrator_session"] = {k: seen.get(k) for k in ("authenticated", "role")}
    if seen.get("role") != "admin":
        out["stopped"] = "the test administrator is not an administrator in the console"
        return out
    for tag in MEMBERS:
        if tag in state["accounts"]:
            continue
        opened = open_account(tag, [MEMBER_GROUP], state)
        out["accounts"][tag] = opened
        if (opened.get("first_sign_in") or {}).get("kind") != "pending":
            continue
        row = admin.find_user(state["accounts"][tag]["email"])
        if row is None:
            opened["stopped"] = "no pending row in the console"
            continue
        admin.patch_user(row["id"], {"status": "active", "workspace_ids": [WORKSPACE], "permissions": {PERMISSION: True}})
        opened["approved"] = row_view(admin.find_user(state["accounts"][tag]["email"]))
    out["finished"] = now()
    return out


def accounts_status() -> dict:
    state = load()
    out: dict[str, Any] = {}
    admin = signed_in("adm", state) if "adm" in state["accounts"] else None
    for tag, row in state["accounts"].items():
        found = invoke({"action": "get-user", "username": row["login"]})
        out[tag] = {
            "login": row["login"],
            "identity_provider": {k: found.get(k) for k in ("exists", "enabled", "groups") if k in found},
            "console": row_view(admin.find_user(row["email"])) if admin else None,
        }
    return out


def cleanup_accounts() -> dict:
    """Members first, the administrator last (it deletes the console rows); every step read back."""
    state = load()
    out: dict[str, Any] = {}
    admin = signed_in("adm", state)
    for tag in [t for t in state["accounts"] if t != "adm"] + ["adm"]:
        row = state["accounts"][tag]
        entry: dict[str, Any] = {"login": row["login"]}
        if tag != "adm":
            # The provider's account first: the console deletes both sides or neither, and the
            # provider keeps an account the directory function opened (409 users.identity_kept).
            deleted = invoke({"action": "delete-user", "username": row["login"]})
            console_row = admin.find_user(row["email"])
            if console_row is not None:
                admin.delete_user(console_row["id"])
            entry["console_row_after"] = row_view(admin.find_user(row["email"]))
        else:
            entry["removed_from_the_administrators_group"] = {
                k: v for k, v in invoke({"action": "remove-from-group", "username": row["login"], "group": ADMIN_GROUP}).items()
                if "ecret" not in k and "assword" not in k
            }
            own = admin.find_user(row["email"])
            refused = admin.call("DELETE", f"/api/users/{own['id']}") if own is not None else None
            entry["own_console_row"] = {
                "delete_by_itself": None if refused is None else refused.status,
                "code": None if refused is None else refused.code,
                "after": row_view(admin.find_user(row["email"])),
                "note": "an account cannot delete its own row: left for another administrator",
            }
            deleted = invoke({"action": "delete-user", "username": row["login"]})
        entry["identity_provider_delete"] = {k: v for k, v in deleted.items() if "ecret" not in k and "assword" not in k}
        entry["identity_provider_after"] = {k: v for k, v in invoke({"action": "get-user", "username": row["login"]}).items() if k in ("exists", "enabled")}
        out[tag] = entry
    return out


# ── the agent ───────────────────────────────────────────────────────────────────────────────────────────


def agent_create() -> dict:
    state = load()
    admin = signed_in("adm", state)
    name = f"{PREFIX}-agent"
    if admin.agent_by_name(name) is not None:
        sys.exit(f"iv.py: {name} exists already")
    registry = admin.model_registry()
    model = next((m for m in registry.get("models") or [] if m.get("provider") == V["LPCOA_MODEL_PROVIDER_NAME"]
                  and m.get("api_model_name") == V["LPCOA_MODEL_NAME"] and m.get("enabled") is True), None)
    tool = admin.gateway_tool(TARGET)
    if model is None or tool is None:
        sys.exit(f"iv.py: model registered: {model is not None}; gateway target attachable: {tool is not None}")
    answer = admin.create_agent({
        "name": name, "method": "harness", "harness_template": "launchpad", "model_id": model["model_id"],
        "system_prompt": "You answer questions about the business data with the tools you are given. Never invent numbers. Be brief.",
        "tools": [tool], "memory": {"short_term": False, "long_term": False},
    })
    state["agent"] = {"id": answer["agent"]["id"], "name": name, "job_id": answer.get("job_id"), "created": now()}
    save(state)
    started = time.time()
    document: dict[str, Any] = {}
    while time.time() - started < 1200:
        got = admin.get_agent(state["agent"]["id"])
        document = got.json() if got.status == 200 and isinstance(got.json(), dict) else {"status": f"HTTP {got.status}"}
        if document.get("status") in ("active", "failed"):
            break
        time.sleep(15)
    return {"name": name, "status": document.get("status"), "seconds": round(time.time() - started), "error": document.get("error")}


def agent_status() -> dict:
    state = load()
    got = signed_in("adm", state).get_agent(state["agent"]["id"])
    document = got.json() if isinstance(got.json(), dict) else {}
    return {"http": got.status, "name": document.get("name"), "status": document.get("status"),
            "lifecycle": (document.get("spec") or {}).get("lifecycle"), "method": document.get("method")}


def cleanup_agent() -> dict:
    state = load()
    admin = signed_in("adm", state)
    agent = state["agent"]
    deleted = admin.delete_agent(agent["id"])
    gone = admin.get_agent(agent["id"])
    listed = sorted(str(a.get("name")) for a in (admin.ok("list agents", "GET", "/api/agents").get("agents") or [])
                    if str(a.get("name")).startswith(PREFIX))
    return {"name": agent["name"], "delete": deleted, "read_back": gone.status, "still_listed_with_my_prefix": listed}


# ── one turn on each path ───────────────────────────────────────────────────────────────────────────────


def sse(text: str) -> tuple[str, str, list[str]]:
    """(answer or error text, session id, event names) of a turn's event stream."""
    words: list[str] = []
    opened, event, seen = "", "", []
    for line in text.splitlines():
        if line.startswith("event:"):
            event = line[6:].strip()
            if event not in seen:
                seen.append(event)
        elif line.startswith("data:") and event in ("meta", "delta", "error"):
            try:
                data = json.loads(line[5:])
            except ValueError:
                continue
            if event == "meta":
                opened = str(data.get("session_id") or opened)
            elif event == "delta":
                words.append(str(data.get("text") or ""))
            else:
                words = [f"[error] {data.get('code') or ''} {data.get('message')}"]
    return "".join(words), opened, seen


def turn(path: str, user: Console, agent_id: str, credential: str | None, session_id: str | None, prompt: str = PROMPT) -> dict:
    """One turn. ``path``: chat (the console's conversation page), v1 (the public API, the person's own
    credential), tool (the console's "try a tool": gateway -> COA's dedicated MCP service, no agent)."""
    began = time.time()
    record: dict[str, Any] = {"path": path, "sent": now(), "t_sent": round(began, 3)}
    try:
        if path == "tool":
            response = user.call_tool(f"{TARGET}___query", {"query": QUESTION}, timeout=180)
            document = response.json() if isinstance(response.json(), dict) else {}
            text = " ".join(str(b.get("text", "")) for b in document.get("content", []) if isinstance(b, dict)).strip()
            record.update(http=response.status, is_error=document.get("isError"), code=document.get("code"))
        else:
            body = {"prompt": prompt, **({"session_id": session_id} if session_id else {})}
            if path == "chat":
                response = user.call("POST", f"/api/chat/{agent_id}", body, timeout=400, headers={"Accept": "text/event-stream"})
            else:
                response = user.agent.request(
                    "POST", f"{user.base}/v1/agents/{agent_id}/invoke-stream", json_body=body, timeout=400, cookies=False,
                    headers={"Accept": "text/event-stream", "Authorization": f"Bearer {credential}"},
                )
            text, opened, events = sse(response.text)
            if response.status != 200:
                text = response.text[:300]
            record.update(http=response.status, session=(opened or session_id or "")[:8], _session=opened or session_id,
                          events=events, body_chars=len(response.text))
    except HttpError as error:
        record.update(seconds=round(time.time() - began, 1), exception=str(error)[:300], answered=False)
        return record
    record.update(seconds=round(time.time() - began, 1), ended=now(), _ended=time.time(), t_ended=round(time.time(), 3), chars=len(text),
                  answered=EXPECTED in text, text=text[:300])
    return record


def trial(spec: dict, state: dict[str, Any], results: list, lock: threading.Lock) -> None:
    """warm -> (optionally a second, new session warmed just before) -> wait -> again.

    ``idle``: seconds between the end of the warm turn and the start of the turn after the wait.
    ``fresh_session_before``: for chat / v1, send the turn after the wait in a NEW conversation that was itself
    warmed (with a question that calls no tool) this many seconds before, so that the agent's runtime is warm
    and only COA's side of the user's session is idle.
    """
    out: dict[str, Any] = {"spec": spec, "user": login_of(spec["user"]), "turns": []}
    try:
        user = signed_in(spec["user"], state)
        agent_id = state["agent"]["id"]
        credential = (state.get("credentials") or {}).get(spec["user"]) if spec["path"] == "v1" else None
        warm = turn(spec["path"], user, agent_id, credential, None)
        out["turns"].append({"which": "warm", **warm})
        if not warm.get("answered"):
            out["stopped"] = "the warm turn did not answer"
            return
        idle_from = warm["_ended"]
        session_id = warm.get("_session")
        lead = spec.get("fresh_session_before")
        if lead:
            time.sleep(max(0, idle_from + spec["idle"] - lead - time.time()))
            other = turn(spec["path"], user, agent_id, credential, None, prompt="Reply with the single word READY. Do not call any tool.")
            out["turns"].append({"which": "a new conversation, warmed without a tool", **other})
            session_id = other.get("_session")
        time.sleep(max(0, idle_from + spec["idle"] - time.time()))
        out["idle_seconds_before_the_turn"] = round(time.time() - idle_from, 1)
        again = turn(spec["path"], user, agent_id, credential, session_id)
        out["turns"].append({"which": "after the wait", **again})
        out["answered_after_the_wait"] = bool(again.get("answered"))
        if spec.get("then_retry") and not again.get("answered"):
            for attempt in range(1, 4):
                time.sleep(spec["then_retry"])
                more = turn(spec["path"], user, agent_id, credential, session_id)
                out["turns"].append({"which": f"asked again ({attempt})", **more})
                if more.get("answered"):
                    break
    except SystemExit as error:
        out["stopped"] = str(error)
    except Exception as error:  # noqa: BLE001 - what went wrong is the finding
        out["stopped"] = f"{type(error).__name__}: {error}"[:300]
    finally:
        for row in out["turns"]:
            for key in [k for k in row if k.startswith("_")]:
                row.pop(key)
        with lock:
            results.append(out)
            print(json.dumps({"user": out["user"], "path": spec["path"], "idle": spec.get("idle"), "stopped": out.get("stopped"),
                              "turns": [(t["which"], t.get("http"), t.get("answered"), t.get("seconds")) for t in out["turns"]]},
                             ensure_ascii=False), flush=True)


def credentials_create(tags: list[str]) -> dict:
    """An API credential of the member's own, by the pairing an API client does (the member confirms and types
    the password again)."""
    state = load()
    out = {}
    for tag in tags:
        row = state["accounts"][tag]
        user = signed_in(tag, state)
        document = user.pair(idp.Account(row["login"], row["password"]), ISSUER, client_name=f"{PREFIX}-idle")
        state.setdefault("credentials", {})[tag] = document["access_token"]
        save(state)
        out[tag] = {"paired": True, "expires": document.get("expires_at"), "v1_agents": user.v1_status(document["access_token"])}
    return out


def trials(plan_file: str) -> dict:
    state = load()
    plan = json.loads(Path(plan_file).read_text(encoding="utf-8"))
    results: list = []
    lock = threading.Lock()
    started = now()
    threads = []
    for spec in plan:
        thread = threading.Thread(target=trial, args=(spec, state, results, lock), daemon=True)
        thread.start()
        threads.append(thread)
        time.sleep(spec.get("stagger", 3))
    for thread in threads:
        thread.join()
    record = {"started": started, "ended": now(), "question": QUESTION, "trials": results}
    text = json.dumps(record, indent=1, ensure_ascii=False)
    for row in state["accounts"].values():
        text = text.replace(row["password"], "***")
    for value in (state.get("credentials") or {}).values():
        text = text.replace(value, "***")
    out = STATE_DIR / f"trials-{started.replace(':', '').replace('-', '')}.json"
    out.write_text(text + "\n", encoding="utf-8")
    out.chmod(0o600)
    return {"written": str(out), "trials": len(results)}


def cleanup_credentials() -> dict:
    state = load()
    out = {}
    for tag in list(state.get("credentials") or {}):
        user = signed_in(tag, state)
        before = len(user.list_credentials())
        out[tag] = {"before": before, "revoked": user.revoke_all_credentials(), "after": len(user.list_credentials())}
        state["credentials"].pop(tag)
        save(state)
    return out


def conversations() -> dict:
    """Read-only: how many conversations each account has on this round's agent. The console has no route that
    deletes a conversation; they stop being listed when the agent is deleted (its ledger row is marked deleted)."""
    state = load()
    agent_id = state["agent"]["id"]
    return {tag: len(signed_in(tag, state).sessions(agent_id)) for tag in state["accounts"]}


if __name__ == "__main__":
    actions = {
        "accounts-create": accounts_create, "accounts-status": accounts_status, "agent-create": agent_create,
        "agent-status": agent_status, "cleanup-accounts": cleanup_accounts, "cleanup-agent": cleanup_agent,
        "cleanup-credentials": cleanup_credentials, "conversations": conversations,
    }
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    if action in actions:
        result = actions[action]()
    elif action == "credentials-create" and len(sys.argv) > 2:
        result = credentials_create(sys.argv[2:])
    elif action == "trials" and len(sys.argv) == 3:
        result = trials(sys.argv[2])
    else:
        sys.exit(__doc__)
    print(json.dumps(result, ensure_ascii=False, indent=1, default=str))
