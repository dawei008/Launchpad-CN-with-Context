"""The identity provider behind an interface:
what the two adapters answer, and what the console does with a provider that is not the
bundled one — it signs people in and out, and everything that provider cannot do is absent
and said so, never compensated for and never a failure of something else."""

from __future__ import annotations

import io
import json
import logging
import time

import pytest

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.policy.contracts import codec
from app.services import coa_delegation, data_pages, identity_provider, idp_directory, oidc
from app.services.identity_provider import (
    PURPOSE_CONSOLE,
    PURPOSE_DELEGATED,
    GenericOidcProvider,
    KeycloakProvider,
)
from tests import oidc_fakes
from tests.coa_delegation.conftest import (
    ADA,
    WS,
    console,
    make_agent,
    oidc_rows,
    principal_of,
    signed_in,
    sso,
    turn,
)
from tests.coa_delegation.test_data_pages import ask, refused, token_of

KEYCLOAK, GENERIC = KeycloakProvider(), GenericOidcProvider()


def settings_of(**overrides) -> Settings:
    return Settings(env_name="t1", oidc_issuer=oidc_fakes.ISSUER, auth_password="s3cret-pass",
                    oidc_client_secret=oidc_fakes.CLIENT_SECRET,
                    public_base_url=oidc_fakes.CONSOLE, **overrides)


def metadata(**overrides) -> oidc.Provider:
    fields = {"issuer": oidc_fakes.ISSUER, "authorization_endpoint": "https://idp.test/auth",
              "end_session_endpoint": "https://idp.test/logout",
              "token_endpoint": "https://idp.test/token", "jwks_uri": "https://idp.test/certs",
              "scopes_supported": frozenset({"openid", "email", "profile"}),
              "backchannel_logout_supported": True, **overrides}
    return oidc.Provider(**fields)


# ─── which adapter ─────────────────────────────────────────────────────────────


def test_the_bundled_provider_is_the_default_and_the_other_is_chosen_by_one_setting():
    assert identity_provider.current(settings_of()) is identity_provider.current(
        settings_of(oidc_provider="keycloak"))
    assert identity_provider.current(settings_of()).name == "keycloak"
    assert identity_provider.current(settings_of(oidc_provider="generic")).name == "generic"
    with pytest.raises(ValueError, match="oidc_provider"):
        settings_of(oidc_provider="dex")


# ─── the Keycloak adapter: the bundled provider ────────────────────────────────


def test_keycloak_asks_for_the_console_scope_only_while_the_provider_lists_it():
    on = settings_of()
    assert KEYCLOAK.sign_in_scopes(on, metadata()) == "openid email profile"
    listed = metadata(scopes_supported=frozenset({"openid", "coa-console"}))
    assert KEYCLOAK.sign_in_scopes(on, listed) == "openid email profile coa-console"
    assert KEYCLOAK.sign_in_scopes(settings_of(coa_console_scope=""), listed) == (
        "openid email profile")


def test_keycloak_narrows_the_audience_by_scope_at_the_refresh():
    current = settings_of()
    delegated = KEYCLOAK.audience_request(PURPOSE_DELEGATED, current)
    # the sign-in's own scopes and no optional one: exactly the delegated audience
    assert (delegated.scope, delegated.audience, delegated.accompanying) == (
        "openid email profile", "coa-mcp-delegated", frozenset())
    for_pages = KEYCLOAK.audience_request(PURPOSE_CONSOLE, current)
    assert (for_pages.scope, for_pages.audience, for_pages.accompanying) == (
        "openid email profile coa-console", "coa-console", frozenset({"coa-mcp-delegated"}))
    assert KEYCLOAK.audience_request(PURPOSE_CONSOLE, settings_of(coa_console_scope="")) is None
    assert KEYCLOAK.audience_request("something-else", current) is None
    assert KEYCLOAK.requires_auth_time is True


@pytest.mark.parametrize(("purpose", "granted", "listed", "stale"), [
    (PURPOSE_CONSOLE, {"openid", "email"}, {"coa-console"}, True),    # older than the scope
    (PURPOSE_CONSOLE, {"openid", "coa-console"}, {"coa-console"}, False),  # granted: broken
    (PURPOSE_CONSOLE, {"openid"}, set(), False),                      # the provider has none
    (PURPOSE_DELEGATED, {"openid"}, {"coa-console"}, False),          # never a matter of scope
])
def test_keycloak_tells_a_sign_in_older_than_the_scope_from_a_broken_registration(
        monkeypatch, purpose, granted, listed, stale):
    monkeypatch.setattr(oidc, "provider", lambda _settings, **_kw: metadata(
        scopes_supported=frozenset(listed)))
    assert KEYCLOAK.stale_sign_in(purpose, frozenset(granted), settings_of()) is stale


def test_keycloak_gives_an_unreachable_provider_the_benefit_of_the_doubt(monkeypatch):
    def down(_settings, **_kw):
        raise oidc.OidcError(oidc.CODE_UNAVAILABLE, "down")

    monkeypatch.setattr(oidc, "provider", down)
    assert KEYCLOAK.stale_sign_in(PURPOSE_CONSOLE, frozenset({"openid"}), settings_of()) is True


def test_keycloak_has_everything_and_the_two_that_depend_on_the_deployment():
    everything = KEYCLOAK.capabilities(
        settings_of(oidc_directory_function="x-idp-directory",
                    oidc_applications_function="x-idp-applications"), None)
    assert everything.missing() == {}
    bare = KEYCLOAK.capabilities(settings_of(coa_console_scope=""), None)
    assert sorted(bare.missing()) == ["applications", "console_token", "directory"]


class _Directory:
    def __init__(self, answer):
        self.answer, self.asked = answer, []

    def invoke(self, **kwargs):
        self.asked.append(kwargs)
        return {"Payload": io.BytesIO(json.dumps(self.answer).encode())}


def test_keycloak_reads_a_persons_standing_from_the_identity_stacks_function():
    directory = _Directory({"exists": True, "enabled": False, "id": "sub-ada"})
    current = settings_of(oidc_directory_function="coa3-v3-idp-directory")
    standing = KEYCLOAK.standing("ada@acme-corp.com", current, client=directory)
    assert (standing.exists, standing.enabled, standing.subject) == (True, False, "sub-ada")
    assert directory.asked[0]["FunctionName"] == "coa3-v3-idp-directory"
    assert json.loads(directory.asked[0]["Payload"]) == {
        "action": "get-user", "email": "ada@acme-corp.com"}
    # no function configured: nobody to ask
    assert KEYCLOAK.standing("ada@acme-corp.com", settings_of(), client=directory) is None
    assert len(directory.asked) == 1


# ─── the generic adapter: a standard provider and nothing assumed about it ─────


def test_generic_asks_for_the_standard_scopes_whatever_the_provider_lists():
    listed = metadata(scopes_supported=frozenset({"openid", "coa-console", "offline_access"}))
    assert GENERIC.sign_in_scopes(settings_of(oidc_provider="generic"), listed) == (
        "openid email profile")


def test_generic_has_no_audience_tokens_and_no_directory():
    current = settings_of(oidc_provider="generic", oidc_directory_function="x-idp-directory")
    for purpose in (PURPOSE_CONSOLE, PURPOSE_DELEGATED):
        assert GENERIC.audience_request(purpose, current) is None
        assert GENERIC.stale_sign_in(purpose, frozenset(), current) is False
    directory = _Directory({"exists": True, "enabled": True})
    assert GENERIC.standing("ada@acme-corp.com", current, client=directory) is None
    assert directory.asked == []
    assert GENERIC.requires_auth_time is False


@pytest.mark.parametrize(("found", "lacks"), [
    (metadata(revocation_endpoint="https://idp.test/revoke"),
     ["applications", "console_token", "delegated_token", "directory", "reauthentication"]),
    (metadata(end_session_endpoint=None, backchannel_logout_supported=False),
     ["applications", "console_token", "delegated_token", "directory", "logout_notification",
      "reauthentication", "rp_logout", "token_revocation"]),
])
def test_generic_reads_the_optional_capabilities_off_the_providers_metadata(found, lacks):
    capabilities = GENERIC.capabilities(settings_of(oidc_provider="generic"), found)
    assert sorted(capabilities.missing()) == lacks
    # each with one sentence about what follows, for an operator
    assert all(len(text) > 40 for text in capabilities.missing().values())


def test_every_capability_has_its_consequence_written_down():
    names = set(identity_provider.Capabilities.__dataclass_fields__)
    assert set(identity_provider.CONSEQUENCES) == names
    nothing = identity_provider.Capabilities(**dict.fromkeys(names, False))
    assert set(nothing.missing()) == names
    assert identity_provider.Capabilities(**dict.fromkeys(names, True)).missing() == {}


# ─── a console on another provider (the generic adapter, end to end) ───────────


@pytest.fixture
def other_provider(monkeypatch, provider):
    """The console is configured for a provider that is not the bundled one. It happens
    to list the console scope and could narrow audiences — the console does not assume so."""
    monkeypatch.setenv("LAUNCHPAD_OIDC_PROVIDER", "generic")
    monkeypatch.setenv("LAUNCHPAD_OIDC_DIRECTORY_FUNCTION", "coa3-v3-idp-directory")
    provider.scope_audiences = {"coa-console": "coa-console"}
    provider.sign_in_scopes_matter = True
    identity_provider.reset()
    data_pages.reset_cache()
    yield provider
    identity_provider.reset()
    data_pages.reset_cache()


def live(client) -> bool:
    return client.get("/api/auth/status").json()["authenticated"] is True


def test_sign_in_approval_and_sign_out_work_without_what_only_keycloak_gives(
        other_provider, browser, admin):
    """An ID token without `auth_time`, a provider without an end-session endpoint."""
    other_provider.discovery_overrides = {"end_session_endpoint": None}
    plain = {**ADA, "auth_time": oidc_fakes.ABSENT, "sid": oidc_fakes.ABSENT}
    first = sso(browser, other_provider, **plain)
    assert "auth.account_pending" in first.headers["location"]
    assert other_provider.last_authorization["scope"] == "openid email profile"
    assert other_provider.last_authorization["max_age"]      # still asked for
    user = signed_in(browser, other_provider, admin, plain)
    assert user.status == "active" and user.idp_subject == ADA["sub"] and live(browser)
    out = browser.post("/api/auth/logout")
    assert out.json() == {"ok": True, "logout_url": None}    # nowhere to go at the provider
    assert not live(browser)


def test_the_same_token_is_refused_by_the_keycloak_adapter(provider, browser):
    """What the generic adapter lets pass is not let pass for the bundled provider."""
    refused_sign_in = sso(browser, provider, **{**ADA, "auth_time": oidc_fakes.ABSENT})
    assert "auth.oidc_invalid_token" in refused_sign_in.headers["location"]


def test_an_old_authentication_is_accepted_where_the_provider_is_not_known_to_honour_max_age(
        other_provider, browser, admin):
    long_ago = {**ADA, "auth_time": int(time.time()) - 30 * 86400}
    assert signed_in(browser, other_provider, admin, long_ago).status == "active"


def test_the_first_sign_in_says_once_what_this_provider_does_not_give(
        other_provider, browser, caplog):
    caplog.set_level(logging.INFO)
    sso(browser, other_provider, **ADA)
    sso(browser, other_provider, **ADA)
    said = [r.getMessage() for r in caplog.records if "identity provider adapter" in r.getMessage()]
    # (this provider's metadata does not say that it sends logout notifications)
    assert said == ["oidc: identity provider adapter generic; not available with this "
                    "provider: applications, console_token, delegated_token, directory, "
                    "logout_notification, reauthentication"]
    without = [r.getMessage() for r in caplog.records
               if r.getMessage().startswith("oidc: without ")]
    assert len(without) == 6 and all(r.split(" — ")[1] in identity_provider.CONSEQUENCES.values()
                                     for r in without)


def test_the_bundled_provider_announces_itself_without_a_warning(provider, browser, caplog):
    caplog.set_level(logging.INFO)
    identity_provider.reset()
    sso(browser, provider, **ADA)
    said = [r for r in caplog.records if "identity provider adapter" in r.getMessage()]
    assert [r.getMessage() for r in said] == [
        "oidc: identity provider adapter keycloak; not available with this provider: "
        "applications, directory"]
    identity_provider.reset()


def test_the_data_pages_say_that_this_provider_cannot_serve_them(other_provider, browser, admin):
    signed_in(browser, other_provider, admin)
    response = ask(browser)
    refused(response, 503, data_pages.CODE_NOT_SUPPORTED)
    assert "not available with this identity provider" in response.json()["message"]
    assert other_provider.refreshes == []          # nothing was traded, nobody signed out
    assert live(browser)
    # who may not ask at all is still refused first, with their own reason
    refused(ask(admin), 403, data_pages.CODE_NO_IDENTITY)


def test_the_bundled_provider_still_serves_the_data_pages(provider, browser, admin):
    provider.scope_audiences = {"coa-console": "coa-console"}
    provider.sign_in_scopes_matter = True
    data_pages.reset_cache()
    signed_in(browser, provider, admin)
    assert token_of(ask(browser))
    data_pages.reset_cache()


def test_an_agents_call_to_coa_goes_without_a_user_and_says_why(
        other_provider, browser, admin, data, carrier_on, attached):
    user = signed_in(browser, other_provider, admin)
    agent = make_agent()
    delegation = coa_delegation.for_turn(agent, principal_of(user), session_id="s" * 40,
                                         workspace=WS)
    assert delegation.token is None and "userSub" not in delegation.caller
    assert delegation.caller["noUserReason"] == "provider_unsupported"
    turn(agent, principal_of(user))
    # nothing of a data identity in the Runtime request; the principal token says why
    assert data.coa() is None
    claims = codec.decode_unverified(data.payloads()[0]["launchpad"]["principal"])[1]
    assert claims["coa"] == {"why": "provider_unsupported"}
    assert other_provider.refreshes == []
    assert live(browser) and len(oidc_rows(user.id)) == 1


def test_asking_for_a_token_anyway_is_a_503_that_names_the_provider_not_the_user(
        other_provider, browser, admin):
    user = signed_in(browser, other_provider, admin)
    for purpose in (PURPOSE_DELEGATED, PURPOSE_CONSOLE):
        assert coa_delegation.supported(purpose) is False
        with pytest.raises(AppError) as raised:
            coa_delegation.user_token(user.id, purpose=purpose)
        assert (raised.value.code, raised.value.status_code) == (
            "auth.provider_unsupported", 503)
    assert other_provider.refreshes == [] and live(browser)


def test_nobody_is_asked_about_a_persons_standing(other_provider, app, browser, admin,
                                                  monkeypatch):
    """The identity stack's function is configured (left over, say) — it belongs to the
    bundled provider and is not asked about another provider's people."""
    directory = _Directory({"exists": False})   # "this person is gone": must never be heard
    monkeypatch.setattr(identity_provider, "_lambda_client", lambda: directory)
    user = signed_in(browser, other_provider, admin)
    assert idp_directory.configured(get_settings()) is False
    assert idp_directory.lookup(user.email) is None
    assert idp_directory.reconcile_in_background(user.id) is False
    assert idp_directory.DirectoryWatch().start(get_settings()) is False
    assert directory.asked == [] and live(browser)


def test_a_logout_notification_still_ends_the_session_when_the_provider_sends_one(
        other_provider, app, browser, admin, monkeypatch):
    monkeypatch.setattr(identity_provider, "_lambda_client",
                        lambda: pytest.fail("the bundled provider's directory was asked"))
    signed_in(browser, other_provider, admin)
    with console(app) as idp:
        answer = idp.post("/api/auth/oidc/backchannel-logout", data={
            "logout_token": other_provider.logout_token(sub=ADA["sub"], sid=ADA["sid"])})
    assert answer.status_code == 200
    idp_directory.drain()
    assert not live(browser)


# ─── nothing outside the adapter assumes which provider it is ──────────────────


def test_only_the_adapter_names_what_is_the_bundled_providers_own():
    """Audiences, the directory function's action and the word for Keycloak's tenant live in
    `identity_provider.py`; the one setting that names a scope is the Keycloak adapter's."""
    from pathlib import Path

    import app

    own = {"identity_provider.py"}
    bundled = ('"coa-mcp-delegated"', '"coa-console"', '"get-user"', "realm", "DELEGATED_AUDIENCE",
               "CONSOLE_AUDIENCE")
    found = sorted(
        f"{path.relative_to(Path(app.__file__).parent)}: {literal}"
        for path in Path(app.__file__).parent.rglob("*.py") if path.name not in own
        for literal in bundled if literal in path.read_text()
    )
    assert found == [
        'core/config.py: "coa-console"',   # the default of `coa_console_scope` (Keycloak adapter)
        "core/config.py: realm",           # … and the example of an issuer in a comment
    ]
