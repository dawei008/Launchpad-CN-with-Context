#!/usr/bin/env python3
"""What this run adds to the realm the platform's initializer created: synthetic users.

The `launchpad-web` client itself is NOT made here. The initializer
(`coa/idp/init/idp_init.py`) creates it from the console's origin, exactly as a
deployment does: confidential, Authorization Code + PKCE S256, one exact redirect URI
(`<origin>/api/auth/oidc/callback`), post-logout redirect `<origin>/`. This script only:

* reads the client secret Keycloak generated and puts it where `env.sh` hands it to the
  Launchpad backend (in a deployment it is the `clientSecret` of the credentials secret
  `<prefix>-<env>-idp/login/launchpad-web`);
* asserts that the initializer registered the back-channel logout address
  (`<origin>/api/auth/oidc/backchannel-logout`, with the session id in the logout
  token) — this script does not add it: it is the deployment's job, and a run
  against an initializer that does not do it must fail here, not pass by accident;
* creates the synthetic users with the initializer's own `ensure_user` (the function
  behind its `add-user` action);
* for the data pages: makes sure `launchpad-web` has the optional client scope
  `coa-console`, which adds the audience COA's entry accepts a console user's token for
  (launchpad/docs/cn/interfaces/deploy.md §11.0). That is the initializer's job; against
  one that does not do it, this script STANDS IN and says so in what it prints (`dataPages.scope`:
  `stand-in` or `initializer`). Nothing is asked of COA's public client `coa-web`:
  the browser does not use it.

Environment (set by env.sh): the IDP_* variables of the initializer, plus
OIDC_E2E_STATE, OIDC_E2E_LP_ORIGIN, OIDC_E2E_COA_SRC.

Synthetic data only: every address is @example.com / @example.org, every password is
generated here and written to <state>/users.json (0600, outside the repository), never
printed.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(os.environ["OIDC_E2E_COA_SRC"]) / "idp" / "init"))
import idp_init  # noqa: E402  (the platform's initializer, standard library only)

BACKCHANNEL_LOGOUT_PATH = "/api/auth/oidc/backchannel-logout"
# written when this script, not the initializer, attached the console scope
STAND_IN_MARK = Path(os.environ["OIDC_E2E_STATE"]) / "console-scope-stand-in"

# (e-mail, groups, temporary password?)
USERS = [
    ("alice@example.com", (), False),  # first sign-in, approval, session, sign-out
    ("alice@example.org", (), False),  # same local part: the console user name is numbered
    ("bob@example.com", (), False),  # a second account: nobody else's session is touched
    ("carol@example.com", ("Admin",), False),  # COA platform admin; NOT a Launchpad admin
    ("erin@example.com", (), True),  # temporary password: forced change at first sign-in
    ("zhang.san+ops_01@example.com", (), False),  # characters the console's name rule refuses
    ("dave@example.com", (), False),  # the data pages: waiting for approval, disabled, expired
]


def _write_secret(path: Path, value: str) -> None:
    path.parent.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(value)


CONSOLE_SCOPE = "coa-console"
CONSOLE_AUDIENCE = "coa-console"


def _console_scope(admin, internal_id: str) -> dict:
    """`launchpad-web` with the optional client scope that adds the console audience to its
    access tokens. Returns who put it there."""
    path = f"/{idp_init.REALM}/clients/{internal_id}/optional-client-scopes"
    _status, _headers, attached = admin.request("GET", path)
    if any(scope.get("name") == CONSOLE_SCOPE for scope in attached or []):
        by = "initializer" if not STAND_IN_MARK.exists() else "stand-in"
        return {"scope": by, "name": CONSOLE_SCOPE, "audience": CONSOLE_AUDIENCE}
    _status, _headers, scopes = admin.request("GET", f"/{idp_init.REALM}/client-scopes")
    found = [scope for scope in scopes or [] if scope.get("name") == CONSOLE_SCOPE]
    if not found:
        admin.request("POST", f"/{idp_init.REALM}/client-scopes", {
            "name": CONSOLE_SCOPE,
            "protocol": "openid-connect",
            "attributes": {"include.in.token.scope": "true",
                           "display.on.consent.screen": "false"},
            "protocolMappers": [{
                "name": "coa-console-audience",
                "protocol": "openid-connect",
                "protocolMapper": "oidc-audience-mapper",
                "config": {"included.custom.audience": CONSOLE_AUDIENCE,
                           "access.token.claim": "true", "id.token.claim": "false",
                           "introspection.token.claim": "true"},
            }],
        })
        _status, _headers, scopes = admin.request("GET", f"/{idp_init.REALM}/client-scopes")
        found = [scope for scope in scopes if scope.get("name") == CONSOLE_SCOPE]
    admin.request("PUT", f"{path}/{found[0]['id']}")
    STAND_IN_MARK.write_text("this run's realm.py attached coa-console to launchpad-web\n")
    return {"scope": "stand-in", "name": CONSOLE_SCOPE, "audience": CONSOLE_AUDIENCE}


def main() -> int:
    config = idp_init.config_from_env(dict(os.environ))
    admin = idp_init.KeycloakAdmin(config)
    state = Path(os.environ["OIDC_E2E_STATE"])
    origin = os.environ["OIDC_E2E_LP_ORIGIN"]

    client = idp_init.find_login_client(admin, config, idp_init.LAUNCHPAD_CLIENT_ID)
    if client is None:
        raise SystemExit("the initializer did not create the launchpad-web client")
    internal_id = str(client["id"])
    _write_secret(
        state / "secrets" / "launchpad-web-client",
        idp_init.read_login_client_secret(admin, config, internal_id),
    )
    attributes = client.get("attributes", {})
    registered = attributes.get("backchannel.logout.url")
    if registered != f"{origin}{BACKCHANNEL_LOGOUT_PATH}":
        raise SystemExit(
            "the initializer did not register the console's back-channel logout address on "
            f"launchpad-web (found {registered!r}): Keycloak would never tell the console "
            "that a session ended"
        )
    if attributes.get("backchannel.logout.session.required") != "true":
        raise SystemExit("launchpad-web's logout tokens would not carry the session id")

    data_pages = _console_scope(admin, internal_id)

    users_file = state / "users.json"
    known = json.loads(users_file.read_text()) if users_file.exists() else {}
    for email, groups, temporary in USERS:
        password = known.get(email, {}).get("password") or idp_init.generate_password()
        user_id, _created = idp_init.ensure_user(
            admin,
            config,
            email=email,
            password=password,
            groups=groups,
            temporary=temporary,
            reset_password=temporary,  # a re-run puts the temporary password back
        )
        known[email] = {"password": password, "sub": user_id, "temporary": temporary}
    _write_secret(users_file, json.dumps(known, indent=2))

    print(json.dumps({
        "realm": idp_init.REALM,
        "client": idp_init.LAUNCHPAD_CLIENT_ID,
        "redirectUris": client.get("redirectUris"),
        "users": len(USERS),
        "dataPages": data_pages,
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
