# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Fixtures for the identity-provider initializer tests: a stateful fake of the Keycloak Admin API."""

from __future__ import annotations

import http.server
import json
import sys
import threading
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "init"))

BOOTSTRAP_ID = "coa-idp-bootstrap"
BOOTSTRAP_SECRET = "bootstrap-secret-for-tests"  # noqa: S105 - test fixture value


class FakeKeycloak:
    """Just enough of Keycloak's token endpoint and Admin REST API, with real HTTP."""

    def __init__(self) -> None:
        self.realms: dict[str, dict[str, Any]] = {"master": {"realm": "master", "bruteForceProtected": False}}
        self.profile: dict[str, Any] = {
            "attributes": [
                {"name": "username", "permissions": {"view": ["admin", "user"], "edit": ["admin", "user"]}},
                {
                    "name": "email",
                    "required": {"roles": ["user"]},
                    "permissions": {"view": ["admin", "user"], "edit": ["admin", "user"]},
                },
                {
                    "name": "firstName",
                    "required": {"roles": ["user"]},
                    "permissions": {"view": ["admin", "user"], "edit": ["admin", "user"]},
                },
                {
                    "name": "lastName",
                    "required": {"roles": ["user"]},
                    "permissions": {"view": ["admin", "user"], "edit": ["admin", "user"]},
                },
            ],
            "groups": [{"name": "user-metadata"}],
        }
        # internal id -> client, for every realm; each client carries its realm.
        self.clients: dict[str, dict[str, Any]] = {}
        self.mappers: dict[str, dict[str, dict[str, Any]]] = {}
        self.optional_scopes: dict[str, list[dict[str, str]]] = {}
        self.default_scopes: dict[str, list[dict[str, str]]] = {}
        self.client_secrets: dict[str, str] = {}
        self.service_accounts: dict[str, str] = {}
        # Client scopes of the realms (id -> scope, with its realm) and their protocol mappers.
        self.scopes: dict[str, dict[str, Any]] = {}
        self.scope_mappers: dict[str, dict[str, dict[str, Any]]] = {}
        self._add_default_clients("master")
        self._add_client("master", {"clientId": BOOTSTRAP_ID, "enabled": True, "serviceAccountsEnabled": True})
        self.groups: dict[str, dict[str, Any]] = {}
        self.users: dict[str, dict[str, Any]] = {}
        self.passwords: dict[str, dict[str, Any]] = {}
        self.memberships: dict[str, set[str]] = {}
        self.logouts: list[str] = []
        # Account applications: realm roles and who holds them, the authentication flows, the
        # texts, the required actions, the realm's registration events (tests/test_applications.py).
        self.roles: dict[str, dict[str, Any]] = {}
        self.user_roles: dict[str, set[str]] = {}
        self.group_roles: dict[str, set[str]] = {}
        self.default_role_composites: set[str] = set()
        self.default_groups: list[str] = []
        self.flows: dict[str, dict[str, Any]] = {}
        self.executions: dict[str, list[dict[str, Any]]] = {}
        self.flow_configs: dict[str, dict[str, Any]] = {}
        self.localization: dict[str, dict[str, str]] = {}
        self.required_actions: dict[str, dict[str, Any]] = {
            "VERIFY_PROFILE": {"alias": "VERIFY_PROFILE", "enabled": True, "defaultAction": False},
            "VERIFY_EMAIL": {"alias": "VERIFY_EMAIL", "enabled": True, "defaultAction": False},
        }
        self.events: list[dict[str, Any]] = []
        # user id -> the sessions the realm holds for the account (an application has none).
        self.sessions: dict[str, list[dict[str, Any]]] = {}
        self.log: list[tuple[str, str, Any]] = []
        # each request's path with its query, for a test that asks what was read
        self.queries: list[tuple[str, str, dict[str, str]]] = []
        self.token_requests = 0
        self.ready = True
        self.fail_next: tuple[int, str] | None = None

        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _send(self, status: int, body: Any = None, headers: dict[str, str] | None = None) -> None:
                payload = json.dumps(body).encode() if body is not None else b""
                self.send_response(status)
                if body is not None:
                    self.send_header("Content-Type", "application/json")
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                split = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(split.query).items()}
                status, body, headers = fake.dispatch(self.command, split.path, query, raw, dict(self.headers.items()))
                self._send(status, body, headers)

            do_GET = do_POST = do_PUT = do_DELETE = _handle  # noqa: N815

            def log_message(self, *args: Any) -> None:
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}/idp"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def _add_client(self, realm: str, body: dict[str, Any]) -> str:
        new_id = str(uuid.uuid4())
        self.clients[new_id] = {
            **body,
            "id": new_id,
            "realm": realm,
            "attributes": {"server.default": "kept", **body.get("attributes", {})},
        }
        self.mappers[new_id] = {}
        self.optional_scopes[new_id] = [
            {"id": f"{new_id}-{name}", "name": name} for name in ("address", "phone", "offline_access")
        ]
        self.default_scopes[new_id] = [
            {"id": f"{new_id}-{name}", "name": name}
            for name in ("web-origins", "acr", "profile", "roles", "basic", "email")
        ]
        return new_id

    def _add_default_clients(self, realm: str) -> None:
        """What Keycloak creates in every realm (the flags that matter here)."""
        for client_id, flags in (
            ("admin-cli", {"publicClient": True, "directAccessGrantsEnabled": True}),
            ("account", {"publicClient": True}),
            ("account-console", {"publicClient": True}),
            ("broker", {"bearerOnly": True}),
            ("security-admin-console", {"publicClient": True}),
            ("realm-management" if realm != "master" else "master-realm", {"bearerOnly": True}),
        ):
            self._add_client(realm, {"clientId": client_id, "enabled": True, **flags})

    def client(self, client_id: str, realm: str = "platform") -> dict[str, Any]:
        return next(c for c in self.clients.values() if c["clientId"] == client_id and c["realm"] == realm)

    def scope(self, name: str, realm: str = "platform") -> dict[str, Any]:
        return next(x for x in self.scopes.values() if x["name"] == name and x["realm"] == realm)

    def optional_scope_names(self, client_id: str) -> list[str]:
        return sorted(x["name"] for x in self.optional_scopes[self.client(client_id)["id"]])

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    # ── routing ──────────────────────────────────────────────────────────────
    def dispatch(
        self, method: str, path: str, query: dict[str, str], raw: bytes, headers: dict[str, str]
    ) -> tuple[int, Any, dict[str, str]]:
        if path == "/idp/realms/master":
            return (200, {"realm": "master"}, {}) if self.ready else (503, None, {})
        if path == "/idp/realms/master/protocol/openid-connect/token":
            self.token_requests += 1
            form = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
            if form.get("client_id") != BOOTSTRAP_ID or form.get("client_secret") != BOOTSTRAP_SECRET:
                return 401, {"error": "unauthorized_client"}, {}
            return 200, {"access_token": f"token-{self.token_requests}", "expires_in": 60}, {}
        prefix = "/idp/admin/realms"
        if not path.startswith(prefix):
            return 404, None, {}
        if not headers.get("Authorization", "").startswith("Bearer token-"):
            return 401, {"error": "HTTP 401 Unauthorized"}, {}
        body = json.loads(raw) if raw else None
        rest = path[len(prefix) :]
        self.log.append((method, rest, body))
        self.queries.append((method, rest, dict(query)))
        if self.fail_next:
            status, message = self.fail_next
            self.fail_next = None
            return status, {"errorMessage": message}, {}
        return self._admin(method, [p for p in rest.split("/") if p], query, body)

    def _selected_users(self, query: dict[str, str]) -> list[dict[str, Any]]:
        """The accounts a search of ``/users`` (and ``/users/count``) selects, by login name, as the image answers.

        Probed on 26.8.2: ``username`` and ``email`` match a part of the value unless ``exact``
        is ``true``; a ``q`` attribute matches the whole value unless ``exact`` is ``false``;
        both ignore case; an account without the value never matches; ``emailVerified`` is
        ``true`` or ``false``.
        """

        def matches(value: Any, wanted: str, *, whole: bool) -> bool:
            if value is None or value == "":
                return False
            have, wanted = str(value).lower(), wanted.lower()
            return have == wanted if whole else wanted in have

        exact = query.get("exact")
        selected = []
        for user in self.users.values():
            if "username" in query and not matches(user["username"], query["username"], whole=exact == "true"):
                continue
            if "email" in query and not matches(user.get("email"), query["email"], whole=exact == "true"):
                continue
            if "emailVerified" in query and str(bool(user.get("emailVerified"))).lower() != query["emailVerified"]:
                continue
            wanted = [pair.partition(":") for pair in query.get("q", "").split()]
            attributes = user.get("attributes") or {}
            if not all(
                any(matches(value, part, whole=exact != "false") for value in attributes.get(key) or [])
                for key, _colon, part in wanted
            ):
                continue
            selected.append(user)
        return sorted(selected, key=lambda user: user["username"])

    def _created(self, new_id: str) -> tuple[int, Any, dict[str, str]]:
        return 201, None, {"Location": f"{self.base_url}/admin/realms/x/{new_id}"}

    def _admin(
        self, method: str, parts: list[str], query: dict[str, str], body: Any
    ) -> tuple[int, Any, dict[str, str]]:  # noqa: C901, PLR0911, PLR0912
        if not parts:
            self.realms[body["realm"]] = {
                "browserFlow": "browser",
                "registrationFlow": "registration",
                "defaultRole": {"id": "default-role-id", "name": f"default-roles-{body['realm']}"},
                "attributes": {"cibaInterval": "5"},
                **body,
            }
            self._add_default_clients(body["realm"])
            for alias in ("browser", "registration"):
                self._add_flow(alias, built_in=True)
            return 201, None, {}
        realm = parts[0]
        if realm not in self.realms:
            return 404, {"error": "Realm not found."}, {}
        tail = parts[1:]
        if not tail:
            if method == "PUT":
                self.realms[realm].update(body)
                return 204, None, {}
            return 200, self.realms[realm], {}
        if tail == ["users", "profile"]:
            if method == "PUT":
                self.profile = body
            return 200, self.profile, {}
        handled = self._registration_api(method, realm, tail, query, body)
        if handled is not None:
            return handled
        if tail[0] == "clients":
            in_realm = [c for c in self.clients.values() if c["realm"] == realm]
            if len(tail) == 1 and method == "GET":
                wanted = query.get("clientId")
                return 200, [c for c in in_realm if wanted is None or c["clientId"] == wanted], {}
            if len(tail) == 1:
                return self._created(self._add_client(realm, body))
            client_id = tail[1]
            if client_id not in self.clients:
                return 404, {"error": "Could not find client"}, {}
            if len(tail) == 2 and method == "DELETE":
                del self.clients[client_id]
                self.client_secrets.pop(client_id, None)
                return 204, None, {}
            if len(tail) == 2:
                # As expected of a real Keycloak (not measured): switching the service
                # account off deletes its user, so switching it on again gives a new ``sub``.
                if not body.get("serviceAccountsEnabled", False):
                    self.service_accounts.pop(client_id, None)
                elif all(scope["name"] != "service_account" for scope in self.default_scopes[client_id]):
                    # Measured against Keycloak 26.8.2 in the gate: every update of a client with a
                    # service account puts the ``service_account`` scope (client id, caller's host
                    # and address in the token) back among its default scopes.
                    self.default_scopes[client_id].append(
                        {"id": f"{client_id}-service_account", "name": "service_account"}
                    )
                self.clients[client_id] = {**body, "realm": realm}
                return 204, None, {}
            if tail[2] == "client-secret":
                if self.clients[client_id].get("publicClient", False):
                    return 400, {"error": "public client has no secret"}, {}
                if method == "POST" or client_id not in self.client_secrets:
                    self.client_secrets[client_id] = f"generated-secret-{uuid.uuid4()}"
                return 200, {"type": "secret", "value": self.client_secrets[client_id]}, {}
            if tail[2] == "service-account-user":
                if not self.clients[client_id].get("serviceAccountsEnabled"):
                    return 400, {"error": "service accounts are not enabled"}, {}
                subject = self.service_accounts.setdefault(client_id, str(uuid.uuid4()))
                name = f"service-account-{self.clients[client_id]['clientId']}"
                return 200, {"id": subject, "username": name}, {}
            if tail[2] == "default-client-scopes":
                if method == "GET":
                    return 200, list(self.default_scopes[client_id]), {}
                self.default_scopes[client_id] = [x for x in self.default_scopes[client_id] if x["id"] != tail[3]]
                return 204, None, {}
            if tail[2] == "optional-client-scopes":
                if method == "GET":
                    return 200, list(self.optional_scopes[client_id]), {}
                if method == "PUT":
                    # Attach a realm scope as an optional scope of the client.
                    scope = self.scopes.get(tail[3])
                    if scope is None or scope["realm"] != realm:
                        return 404, {"error": "Client scope not found"}, {}
                    if all(x["id"] != tail[3] for x in self.optional_scopes[client_id]):
                        self.optional_scopes[client_id].append({"id": tail[3], "name": scope["name"]})
                    return 204, None, {}
                self.optional_scopes[client_id] = [x for x in self.optional_scopes[client_id] if x["id"] != tail[3]]
                return 204, None, {}
            if len(tail) == 4 and method == "GET":
                return 200, list(self.mappers[client_id].values()), {}
            if len(tail) == 4:
                new_id = str(uuid.uuid4())
                self.mappers[client_id][new_id] = {
                    **body,
                    "id": new_id,
                    "config": {"server.added": "true", **body["config"]},
                }
                return self._created(new_id)
            if method == "DELETE":
                del self.mappers[client_id][tail[4]]
                return 204, None, {}
            self.mappers[client_id][tail[4]] = body
            return 204, None, {}
        if tail[0] == "client-scopes":
            if len(tail) == 1 and method == "GET":
                return 200, [x for x in self.scopes.values() if x["realm"] == realm], {}
            if len(tail) == 1:
                if any(x["name"] == body["name"] and x["realm"] == realm for x in self.scopes.values()):
                    return 409, {"errorMessage": "Client Scope already exists"}, {}
                new_id = str(uuid.uuid4())
                self.scopes[new_id] = {**body, "id": new_id, "realm": realm}
                self.scope_mappers[new_id] = {}
                return self._created(new_id)
            scope_id = tail[1]
            if scope_id not in self.scopes:
                return 404, {"error": "Could not find client scope"}, {}
            if len(tail) == 2:
                self.scopes[scope_id] = {**body, "id": scope_id, "realm": realm}
                return 204, None, {}
            if len(tail) == 4 and method == "GET":
                return 200, list(self.scope_mappers[scope_id].values()), {}
            if len(tail) == 4:
                new_id = str(uuid.uuid4())
                self.scope_mappers[scope_id][new_id] = {**body, "id": new_id}
                return self._created(new_id)
            if method == "DELETE":
                del self.scope_mappers[scope_id][tail[4]]
                return 204, None, {}
            self.scope_mappers[scope_id][tail[4]] = body
            return 204, None, {}
        if tail[0] == "groups":
            if method == "GET" and tail[2:] == ["members"]:
                members = [
                    self.users[u] for u, groups in self.memberships.items() if tail[1] in groups and u in self.users
                ]
                first, limit = int(query.get("first", 0)), int(query.get("max", 100))
                return 200, members[first : first + limit], {}
            if method == "GET":
                return 200, [g for g in self.groups.values() if query.get("search", "") in g["name"]], {}
            new_id = str(uuid.uuid4())
            self.groups[new_id] = {"id": new_id, "name": body["name"], "path": f"/{body['name']}"}
            return self._created(new_id)
        if tail[0] == "users":
            if tail[1:] == ["count"]:
                return 200, len(self._selected_users(query)), {}
            if len(tail) == 1 and method == "GET":
                first, limit = int(query.get("first", 0)), int(query.get("max", 100))
                return 200, self._selected_users(query)[first : first + limit], {}
            if len(tail) == 1:
                if any(u.get("email") == body["email"] for u in self.users.values()):
                    return 409, {"errorMessage": "User exists with same email"}, {}
                if any(u["username"] == body["username"] for u in self.users.values()):
                    return 409, {"errorMessage": "User exists with same username"}, {}
                new_id = str(uuid.uuid4())
                self.users[new_id] = {**body, "id": new_id}
                self.memberships[new_id] = set()
                return self._created(new_id)
            user_id = tail[1]
            if user_id not in self.users:
                return 404, {"error": "User not found"}, {}
            if len(tail) == 2 and method == "DELETE":
                del self.users[user_id]
                self.user_roles.pop(user_id, None)
                self.memberships.pop(user_id, None)
                return 204, None, {}
            if len(tail) == 2 and method == "GET":
                return 200, self.users[user_id], {}
            if len(tail) == 2:
                # As the image does (probed, 26.8.2): an update that does not name
                # ``enabled`` leaves it as it is; one that names it writes it, stale or not.
                self.users[user_id] = {"enabled": self.users[user_id].get("enabled", True), **body}
                return 204, None, {}
            if tail[2] == "credentials":
                return 200, ([{"type": "password"}] if user_id in self.passwords else []), {}
            if tail[2:] == ["role-mappings", "realm"]:
                held = self.user_roles.setdefault(user_id, set())
                if method == "GET":
                    return 200, [self.roles[name] for name in sorted(held)], {}
                names = {item["name"] for item in body}
                self.user_roles[user_id] = held - names if method == "DELETE" else held | names
                return 204, None, {}
            if tail[2] == "reset-password":
                self.passwords[user_id] = body
                return 204, None, {}
            if tail[2] == "sessions":
                return 200, list(self.sessions.get(user_id, [])), {}
            if tail[2] == "logout":
                self.logouts.append(user_id)
                return 204, None, {}
            if tail[2] == "groups":
                if method == "GET":
                    return 200, [self.groups[g] for g in sorted(self.memberships[user_id])], {}
                if method == "DELETE":
                    self.memberships[user_id].discard(tail[3])
                else:
                    self.memberships[user_id].add(tail[3])
                return 204, None, {}
        return 404, None, {}

    # ── account applications ─────────────────────────────────────────────────
    def _add_flow(self, alias: str, *, built_in: bool = False, top_level: bool = True) -> str:
        new_id = str(uuid.uuid4())
        self.flows[alias] = {"id": new_id, "alias": alias, "topLevel": top_level, "builtIn": built_in}
        self.executions[alias] = []
        return new_id

    def _listing(self, alias: str, level: int = 0) -> list[dict[str, Any]]:
        """A flow's executions the way the server lists them: depth first, each with its level."""
        listed = []
        for execution in self.executions[alias]:
            listed.append({**execution, "level": level})
            if execution.get("authenticationFlow"):
                listed.extend(self._listing(execution["displayName"], level + 1))
        return listed

    def _drop_flow(self, alias: str) -> None:
        for execution in self.executions.pop(alias, []):
            if execution.get("authenticationFlow"):
                self._drop_flow(execution["displayName"])
        self.flows.pop(alias, None)

    def _registration_api(  # noqa: C901, PLR0911, PLR0912
        self, method: str, realm: str, tail: list[str], query: dict[str, str], body: Any
    ) -> tuple[int, Any, dict[str, str]] | None:
        if tail[0] == "roles":
            if len(tail) == 1:
                new_id = str(uuid.uuid4())
                self.roles[body["name"]] = {"id": new_id, "name": body["name"], "clientRole": False}
                return self._created(new_id)
            if tail[1] not in self.roles:
                return 404, {"error": "Could not find role"}, {}
            if len(tail) == 2:
                return 200, self.roles[tail[1]], {}
            if tail[2] == "users":
                first, limit = int(query.get("first", 0)), int(query.get("max", 100))
                holders = [u for i, u in self.users.items() if tail[1] in self.user_roles.get(i, set())]
                return 200, holders[first : first + limit], {}
        if tail[0] == "roles-by-id" and tail[2:] == ["composites"]:
            if method == "GET":
                return 200, [self.roles[name] for name in sorted(self.default_role_composites)], {}
            self.default_role_composites -= {item["name"] for item in body}
            return 204, None, {}
        if tail[0] == "default-groups":
            if method == "GET":
                return 200, [self.groups[g] for g in self.default_groups], {}
            self.default_groups.remove(tail[1])
            return 204, None, {}
        if tail[0] == "groups" and tail[2:] == ["role-mappings", "realm"]:
            held = self.group_roles.setdefault(tail[1], set())
            if method == "GET":
                return 200, [self.roles[name] for name in sorted(held)], {}
            self.group_roles[tail[1]] = held - {item["name"] for item in body}
            return 204, None, {}
        if tail[0] == "localization":
            if method == "GET":
                return 200, dict(self.localization.get(tail[1], {})), {}
            self.localization.setdefault(tail[1], {}).update(body)
            return 204, None, {}
        if tail[0] == "events":
            wanted, of = query.get("type"), query.get("user")
            listed = [
                e
                for e in self.events
                if (wanted is None or e["type"] == wanted) and (of is None or e.get("userId") == of)
            ]
            return 200, listed[: int(query.get("max", 100))], {}
        if tail[0] != "authentication":
            return None
        if tail[1] == "required-actions":
            if method == "GET":
                return 200, list(self.required_actions.values()), {}
            self.required_actions[tail[2]] = body
            return 204, None, {}
        if tail[1] == "config":
            return 200, self.flow_configs[tail[2]], {}
        if tail[1] == "executions" and tail[3:] == ["config"]:
            new_id = str(uuid.uuid4())
            self.flow_configs[new_id] = {"id": new_id, **body}
            for executions in self.executions.values():
                for execution in executions:
                    if execution["id"] == tail[2]:
                        execution["authenticationConfig"] = new_id
            return self._created(new_id)
        if tail[1] != "flows":
            return None
        if len(tail) == 2:
            if method == "GET":
                return 200, [flow for flow in self.flows.values() if flow["topLevel"]], {}
            if body["alias"] in self.flows:
                return 409, {"errorMessage": "Flow already exists"}, {}
            return self._created(self._add_flow(body["alias"]))
        if len(tail) == 3 and method == "DELETE":
            alias = next((a for a, flow in self.flows.items() if flow["id"] == tail[2]), None)
            if alias is None:
                return 404, None, {}
            if alias in (self.realms[realm].get("browserFlow"), self.realms[realm].get("registrationFlow")):
                # Measured against Keycloak 26.8.2: a flow the realm is bound to cannot be deleted.
                return 500, {"error": "unknown_error"}, {}
            self._drop_flow(alias)
            return 204, None, {}
        alias = tail[2]
        if alias not in self.flows:
            return 404, {"error": "Flow not found"}, {}
        if tail[3:] == ["executions"] and method == "GET":
            return 200, self._listing(alias), {}
        if tail[3:] == ["executions"]:
            for executions in self.executions.values():
                for execution in executions:
                    if execution["id"] == body["id"]:
                        execution["requirement"] = body["requirement"]
            return 204, None, {}
        new_id = str(uuid.uuid4())
        if tail[3:] == ["executions", "execution"]:
            self.executions[alias].append(
                {
                    "id": new_id,
                    "providerId": body["provider"],
                    "displayName": body["provider"],
                    "requirement": "DISABLED",
                }
            )
            return self._created(new_id)
        if tail[3:] == ["executions", "flow"]:
            if body["alias"] in self.flows:
                return 409, {"errorMessage": "Flow already exists"}, {}
            flow_id = self._add_flow(body["alias"], top_level=False)
            self.executions[alias].append(
                {
                    "id": new_id,
                    "displayName": body["alias"],
                    "requirement": "DISABLED",
                    "authenticationFlow": True,
                    "flowId": flow_id,
                    **({"providerId": body["provider"]} if body["type"] == "form-flow" else {}),
                }
            )
            return self._created(flow_id)
        return None

    def register(self, username: str, contact: str = "", *, password: bool = True, created_ms: int = 0) -> str:
        """What the realm's registration page leaves behind: an account without address, role or group."""
        user_id = str(uuid.uuid4())
        self.users[user_id] = {
            "id": user_id,
            "username": username,
            "enabled": True,
            "emailVerified": False,
            "attributes": {"contactEmail": [contact or f"{username}@example.com"]},
            "createdTimestamp": created_ms or 1_800_000_000_000 + len(self.users),
        }
        self.memberships[user_id] = set()
        if password:
            self.passwords[user_id] = {"type": "password"}
        self.events.insert(0, {"type": "REGISTER", "userId": user_id, "ipAddress": "203.0.113.9"})
        return user_id

    def approved(self, username: str) -> bool:
        user_id = next(i for i, u in self.users.items() if u["username"] == username)
        return "approved" in self.user_roles.get(user_id, set())

    # ── helpers for assertions ───────────────────────────────────────────────
    def writes(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p, _b in self.log if m != "GET"]

    def group_names_of(self, email: str) -> list[str]:
        user_id = next(i for i, u in self.users.items() if u.get("email") == email)
        return sorted(self.groups[g]["name"] for g in self.memberships[user_id])


@pytest.fixture()
def keycloak():
    fake = FakeKeycloak()
    yield fake
    fake.close()


@pytest.fixture()
def config(keycloak):
    import idp_init

    return idp_init.IdpConfig(
        base_url=keycloak.base_url,
        entry_origin="https://198.51.100.7:8443",
        bootstrap_client_id=BOOTSTRAP_ID,
        bootstrap_client_secret=BOOTSTRAP_SECRET,
    )
