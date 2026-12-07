"""The entry against the identity provider node's own code (docs/cn/interfaces/idp.md), not against a copy.

``idp/scripts/tls_proxy.forwardable`` is the reference implementation of the forwarding rule and
``idp/tests/test_forwarding_rule.py`` holds its cases; ``coa_common.auth.validate_jwks_uri`` is the rule every
Python verifier applies to a JWKS URL. The entry cannot import either at run time (its image has neither), so
these tests hold the entry's own implementations to them.
"""

from __future__ import annotations

import importlib.util
import itertools
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest
from coa_common.auth import validate_jwks_uri
from coa_entry import bundled_idp
from coa_entry.bundled_idp import IDP_PATH_PREFIX, IDP_PREFIXES, IDP_REALM
from coa_entry.config import _jwks_uri_is_acceptable
from coa_entry.routing import Target, classify

IDP_DIR = Path(__file__).resolve().parents[2] / "idp"
PREFIXES = ("/idp/realms/platform/", "/idp/resources/")


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


tls_proxy = _load("tls_proxy", IDP_DIR / "scripts" / "tls_proxy.py")
# The initializer imports this sibling by its bare name, as it does in the function it is deployed as.
idp_registration = _load("registration", IDP_DIR / "init" / "registration.py")
idp_init = _load("idp_init", IDP_DIR / "init" / "idp_init.py")
reference_cases = _load("idp_forwarding_rule_cases", IDP_DIR / "tests" / "test_forwarding_rule.py")


def _cases(test_name: str) -> list[str]:
    """The parameters the reference implementation gave one of its own tests."""
    (mark,) = [m for m in getattr(reference_cases, test_name).pytestmark if m.name == "parametrize"]
    return list(mark.args[1])


FORWARDED = _cases("test_normal_paths_under_the_two_prefixes_are_forwarded")
NOT_FORWARDED = _cases("test_other_paths_under_idp_are_not_forwarded")
REFUSED = _cases("test_paths_that_would_need_normalizing_are_refused_outright")


DELETE_TAKEN = _cases("test_the_account_pages_three_sign_out_calls_take_delete")
DELETE_REFUSED = _cases("test_every_other_path_takes_get_post_and_options_only")


def test_the_reference_cases_were_found() -> None:
    assert len(FORWARDED) >= 7 and len(NOT_FORWARDED) >= 11 and len(REFUSED) >= 18
    assert len(DELETE_TAKEN) >= 5 and len(DELETE_REFUSED) >= 30


def _entry_methods(target: str) -> tuple[str, ...]:
    """What the entry lets through for a target, the way forward.py asks: path and query as received."""
    return bundled_idp.idp_methods(target)


@pytest.mark.parametrize("target", [*DELETE_TAKEN, *DELETE_REFUSED, *FORWARDED])
def test_the_entry_lets_through_the_methods_the_reference_does(target: str) -> None:
    assert _entry_methods(target) == tls_proxy.allowed_methods(target)
    assert ("DELETE" in _entry_methods(target)) == (target in DELETE_TAKEN)


def test_over_generated_spellings_the_entry_opens_delete_exactly_where_the_reference_does() -> None:
    """Every spelling of the three calls a person could try: one segment changed, escaped, doubled or cut.

    The two rules are written twice on purpose (the entry's image cannot import the gate's stand-in); what
    keeps them one rule is this comparison, and that DELETE is opened for the plain spelling alone.
    """
    account = f"{IDP_PREFIXES[0]}account"
    ids = [
        "abc",
        "f-0Y-zeXqPEwV5WgoAYlZtzo",
        "a.b",
        ".",
        "..",
        ".a",
        "a%62c",
        "a%2fb",
        "a;b",
        "a b",
        "a/b",
        "",
        "é",
        "a" * 129,
        "abc\n",
        # every printable character the rule does not name, one at a time: the two copies agree on each
        *(f"a{ch}b" for ch in map(chr, range(0x21, 0x7F)) if not (ch.isascii() and ch.isalnum()) and ch not in "._~-"),
    ]
    heads = [
        account,
        account.replace("account", "Account"),
        account + "/v1alpha1",
        account.replace("platform", "master"),
        account.replace("/idp/", "/idp/admin/"),
        account + "/.",
        "/idp/resources/x/account",
        account.replace("a", "%61", 1),
    ]
    tails = [
        "/sessions",
        "/sessions/",
        "/sessions/{id}",
        "/sessions/{id}/",
        "/sessions/{id}/{id}",
        "/applications/{id}/sessions",
        "/applications/{id}/sessions/",
        "/applications/{id}/consent",
        "/applications/{id}",
        "/credentials/{id}",
        "/linked-accounts/{id}",
        "/resources/{id}/permissions",
        "/resources/{id}",
        "/organizations/{id}",
        "/sessions?current=true",
        "/sessions?",
        "/sessions/{id}?x=1",
        "/applications/{id}/sessions?x=1",
        "/Sessions/{id}",
        "/applications/{id}/Sessions",
        "",
    ]
    opened = set()
    for head, tail, ident in itertools.product(heads, tails, ids):
        target = head + tail.replace("{id}", ident)
        assert _entry_methods(target) == tls_proxy.allowed_methods(target), target
        if "DELETE" in _entry_methods(target):
            opened.add((head, tail, ident))
    plain = {"abc", "f-0Y-zeXqPEwV5WgoAYlZtzo", "a.b"}
    assert {head for head, _, _ in opened} == {account}
    assert {tail for _, tail, _ in opened} == {"/sessions", "/sessions/{id}", "/applications/{id}/sessions"}
    assert {ident for _, tail, ident in opened if "{id}" in tail} == plain
    # ...and whatever DELETE is opened for is a path the router forwards to the provider at all.
    for head, tail, ident in opened:
        assert classify(head + tail.replace("{id}", ident)).target is Target.IDP


@pytest.mark.parametrize("target", FORWARDED)
def test_what_the_reference_forwards_the_entry_forwards_unchanged(target: str) -> None:
    route = classify(target)
    assert route.target is Target.IDP
    assert route.upstream_target == target  # no rewriting: Keycloak is mounted at /idp


@pytest.mark.parametrize("target", NOT_FORWARDED + REFUSED)
def test_what_the_reference_refuses_never_reaches_the_identity_provider(target: str) -> None:
    assert not tls_proxy.forwardable(target, PREFIXES)
    assert classify(target).target in {Target.NOT_FOUND, Target.BAD_REQUEST}


def test_the_query_string_is_not_part_of_the_decision_for_the_entry_either() -> None:
    forwarded = "/idp/realms/platform/protocol/openid-connect/auth?next=/../../admin&x=%2e%2e"
    assert tls_proxy.forwardable(forwarded, PREFIXES) and classify(forwarded).target is Target.IDP
    assert classify(forwarded).upstream_target == forwarded
    refused = "/idp/admin/?p=/idp/realms/platform/"
    assert not tls_proxy.forwardable(refused, PREFIXES) and classify(refused).target is Target.NOT_FOUND


def _variants() -> list[str]:
    """Spellings built from the reference cases: each segment separator and dot re-encoded, cases flipped."""
    seeds = FORWARDED + NOT_FORWARDED + REFUSED
    replacements = [
        ("/", "%2f"),
        ("/", "%2F"),
        ("/", "//"),
        ("/", "\\"),
        ("/", "/./"),
        ("/", "/../"),
        (".", "%2e"),
        ("..", "%252e%252e"),
        ("/idp/", "/IDP/"),
        ("/idp/", "/idp;x/"),
        ("coa", "master"),
        ("realms", "Realms"),
        ("/idp/realms/platform/", "/idp/realms/platform/../../admin/"),
        ("/idp/realms/platform/", "/idp/realms/platform/..;/..;/admin/"),
    ]
    out = set()
    for seed, (old, new) in itertools.product(seeds, replacements):
        path = seed.split("?", 1)[0]
        for index in range(path.count(old)):
            parts = path.split(old)
            out.add(old.join(parts[: index + 1]) + new + old.join(parts[index + 1 :]))
    return sorted(out)


VARIANTS = _variants()


def test_over_generated_spellings_the_entry_is_never_looser_than_the_reference() -> None:
    assert len(VARIANTS) > 500
    looser = [v for v in VARIANTS if classify(v).target is Target.IDP and not tls_proxy.forwardable(v, PREFIXES)]
    assert looser == []
    # ...and where the two agree on forwarding, the entry forwards the target byte for byte.
    both = [v for v in VARIANTS if classify(v).target is Target.IDP]
    assert all(classify(v).upstream_target == v for v in both)
    # Nothing that the reference refuses is routed anywhere else that has a backend behind it.
    elsewhere = [
        v
        for v in VARIANTS
        if not tls_proxy.forwardable(v, PREFIXES) and classify(v).target in {Target.API, Target.AGENTCORE_SERVE}
    ]
    assert elsewhere == []


JWKS_URIS = [
    "https://203.0.113.10:8443/idp/realms/platform/protocol/openid-connect/certs",
    "https://idp.example.com/certs",
    "http://idp.coa-dev.local:8081/idp/realms/platform/protocol/openid-connect/certs",
    "http://IDP.COA-DEV.LOCAL:8081/certs",
    "http://idp.coa-dev.local.:8081/certs",
    "http://coa-dev.local:8081/certs",
    "http://idp.coa-dev.local.evil.example/certs",
    "http://evilcoa-dev.local/certs",
    "http://idp.other.local:8081/certs",
    "http://localhost:8081/certs",
    "http://LOCALHOST:8081/certs",
    "http://localhost.evil.example/certs",
    "http://notlocalhost/certs",
    "http://10.0.3.7:8081/certs",
    "http://172.16.0.9:8081/certs",
    "http://172.32.0.9:8081/certs",
    "http://192.168.1.1/certs",
    "http://127.0.0.1:8081/certs",
    "http://169.254.169.254/certs",
    "http://203.0.113.10:8081/certs",
    "http://8.8.8.8/certs",
    "http://[::1]:8081/certs",
    "http://[fd00::1]:8081/certs",
    "http://[fe80::1]:8081/certs",
    "http://[2001:db8::1]:8081/certs",
    "http://[::ffff:203.0.113.10]/certs",
    "http://2130706433/certs",
    "http://0x7f.0.0.1/certs",
    "http:///certs",
    "ftp://idp.coa-dev.local/certs",
    "idp.coa-dev.local:8081/certs",
    "",
]
DOMAIN_SETS = [(), ("coa-dev.local",), ("other.local", "coa-dev.local"), (".coa-dev.local.",), ("", " ")]


@pytest.mark.parametrize("domains", DOMAIN_SETS, ids=[",".join(d) or "none" for d in DOMAIN_SETS])
def test_the_entry_accepts_exactly_the_jwks_urls_the_shared_verifier_accepts(domains: tuple[str, ...]) -> None:
    def library(uri: str) -> bool:
        try:
            validate_jwks_uri(uri, list(domains))
        except ValueError:
            return False
        return True

    differing = {
        uri: (library(uri), _jwks_uri_is_acceptable(uri, domains))
        for uri in JWKS_URIS
        if uri and library(uri) != _jwks_uri_is_acceptable(uri, domains)
    }
    assert differing == {}, f"(shared library, entry): {differing}"


def test_the_one_realm_has_the_same_name_everywhere_it_is_written() -> None:
    """The realm's name is fixed, not a setting, so it is a literal in each component that needs it.

    Nothing hands the name from one to the other; what keeps the entry forwarding the realm the
    identity provider was initialized with, and the verifiers fetching that realm's keys, is that these
    literals are equal. This test is what holds them together.
    """
    infra = IDP_DIR.parent / "infra/lib/constructs/cn/idp/oidc-settings.ts"
    settings = infra.read_text()
    prefix = re.search(r'export const IDP_PATH_PREFIX = "([^"]+)"', settings)
    realm = re.search(r'export const IDP_REALM = "([^"]+)"', settings)
    assert prefix and realm
    assert prefix.group(1) == IDP_PATH_PREFIX
    assert realm.group(1) == idp_init.REALM == IDP_REALM == tls_proxy.REALM == "platform"
    expected = (f"{prefix.group(1)}/realms/{realm.group(1)}/", f"{prefix.group(1)}/resources/")
    assert IDP_PREFIXES == expected == PREFIXES == tls_proxy.FORWARDED_PREFIXES
    # The JWKS-only listener serves that realm's key document, and the acceptance harness looks there.
    listener = (IDP_DIR / "jwks-proxy" / "default.conf.template").read_text()
    assert f"location = {prefix.group(1)}/realms/{realm.group(1)}/protocol/openid-connect/certs {{" in listener
    assert re.findall(r"/realms/([^/\s]+)/", listener) == [realm.group(1)] * 2
    harness = (IDP_DIR.parent / "e2e-cn" / "lib" / "config.py").read_text()
    assert f'IDP_REALM = "{realm.group(1)}"' in harness


def test_the_entry_and_the_initializer_agree_on_who_may_apply_under_which_name() -> None:
    """Two copies of one rule, in two images that cannot import each other.

    The entry refuses a login name on the form; the initializer refuses it again when an application is
    approved. A name only one of them knew would either be refused for no reason the applicant is told, or
    accepted on the form and then impossible to approve.
    """
    assert bundled_idp.LOGIN_NAME.pattern == idp_registration.LOGIN_NAME.pattern
    assert bundled_idp.RESERVED_LOGIN_NAMES == idp_registration.RESERVED_LOGIN_NAMES
    assert bundled_idp.RESERVED_LOGIN_PREFIXES == idp_registration.RESERVED_LOGIN_PREFIXES
    assert bundled_idp.RESERVED_LOGIN_FRAGMENTS == idp_registration.RESERVED_LOGIN_FRAGMENTS
    from coa_entry import applications

    for name in ["zhangsan", "admin", "Admin", "service-account-x", "a@b.example", "ab", "local-admin", "0day"]:
        assert (applications.login_name_problem(name) is None) == (idp_registration.login_name_problem(name) is None)
    # The path the entry screens is the realm's registration action, and the two sentences an applicant may
    # read for "this name cannot be had" - the provider's and the entry's - are one sentence.
    assert f"{IDP_PATH_PREFIX}/realms/{idp_init.REALM}/login-actions/registration" == bundled_idp.REGISTRATION_PATH
    for locale in ("zh-CN", "en"):
        assert (
            applications._TEXTS[locale]["name_reserved"]  # noqa: SLF001
            == idp_registration.MESSAGES[locale]["usernameExistsMessage"]
        )


REALM_SETTINGS = [
    "SCL_IDP_REALM",
    "SCL_IDP_REALM_DISPLAY_NAME",
    "idp_realm",
    "idp_realm_display_name",
    "IDP_REALM_DISPLAY_NAME",
    "ENTRY_IDP_REALM",
    "JWKS_REALM",
    "E2E_IDP_REALM",
    "IdpRealm",
]
# Code that runs in a deployment or deploys one. Tests are not here: they name these settings to prove
# that setting them changes nothing.
DEPLOYED_CODE = [
    "infra/lib",
    "infra/bin",
    "idp/init",
    "idp/keycloak",
    "idp/jwks-proxy",
    "idp/scripts",
    "entry/src",
    "scripts",
    "e2e-cn/lib",
    "e2e-cn/items",
    "e2e-cn/tools",
]


@pytest.mark.parametrize("setting", REALM_SETTINGS)
def test_nothing_reads_a_realm_setting(setting: str) -> None:
    """The realm is fixed: no code path takes its name from a setting of one of these names."""
    root = IDP_DIR.parent
    word = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(setting)}(?![A-Za-z0-9_])")
    hits = []
    for directory in DEPLOYED_CODE:
        for file in sorted((root / directory).rglob("*")):
            if not file.is_file() or file.suffix not in {".py", ".ts", ".sh", ".template", ""}:
                continue
            if "__pycache__" in file.parts or "node_modules" in file.parts:
                continue
            try:
                text = file.read_text()
            except UnicodeDecodeError:
                continue
            hits += [
                f"{file.relative_to(root)}:{n}" for n, line in enumerate(text.splitlines(), 1) if word.search(line)
            ]
    assert hits == []


def test_the_administration_realm_is_never_forwarded() -> None:
    """Whatever else changes, ``master`` stays unreachable through the entry, in every spelling."""
    assert IDP_REALM != "master" and idp_init.MASTER_REALM == "master"
    for target in (
        "/idp/realms/master/",
        "/idp/realms/master/protocol/openid-connect/token",
        "/idp/realms/master/.well-known/openid-configuration",
        "/idp/admin/master/console/",
        "/idp/admin/realms/master",
        "/idp/realms/Master/",
        "/idp/realms/master",
    ):
        assert classify(target).target is Target.NOT_FOUND, target
        assert not tls_proxy.forwardable(target, tls_proxy.FORWARDED_PREFIXES), target
    for target in (
        "/idp/realms/platform/../master/",
        "/idp/realms/platform/..%2fmaster/",
        "/idp/realms/platform/%2e%2e/master/",
        "/idp/realms/platform/..;/master/",
        "/idp/realms//master/",
    ):
        assert classify(target).target in {Target.NOT_FOUND, Target.BAD_REQUEST}, target
        assert not tls_proxy.forwardable(target, tls_proxy.FORWARDED_PREFIXES), target


@pytest.mark.parametrize("other", ["coa", "lab", "workspace-1", "platformx", "xplatform", "PLATFORM", "platform-2"])
def test_no_other_realm_is_forwarded(other: str) -> None:
    for target in FORWARDED:
        renamed = target.replace(f"/realms/{IDP_REALM}", f"/realms/{other}")
        if renamed == target:
            continue
        assert classify(renamed).target is Target.NOT_FOUND, renamed
        assert not tls_proxy.forwardable(renamed, tls_proxy.FORWARDED_PREFIXES), renamed
