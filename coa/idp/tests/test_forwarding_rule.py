# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The path and method rules the entry service must apply before forwarding to the identity provider.

``idp/scripts/tls_proxy.py`` is the reference implementation the local gate runs
against; docs/cn/interfaces/idp.md §4 states the rule for the real entry service.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from tls_proxy import allowed_methods, forwardable

PREFIXES = ("/idp/realms/platform/", "/idp/resources/")


@pytest.mark.parametrize(
    "target",
    [
        "/idp/realms/platform/.well-known/openid-configuration",
        "/idp/realms/platform/protocol/openid-connect/auth?client_id=coa-web&redirect_uri=https%3A%2F%2Fh%3A8443%2Fauthenticate%2F",
        "/idp/realms/platform/protocol/openid-connect/certs",
        "/idp/realms/platform/login-actions/authenticate?session_code=a%2Fb&tab_id=x",
        "/idp/realms/platform/account/",
        "/idp/resources/abc12/login/keycloak.v2/css/styles.css",
        "/idp/resources/abc12/common/keycloak/vendor/patternfly-v5/assets/fonts/Red%20Hat.woff2",
    ],
)
def test_normal_paths_under_the_two_prefixes_are_forwarded(target):
    assert forwardable(target, PREFIXES)


@pytest.mark.parametrize(
    "target",
    [
        "/idp",
        "/idp/",
        "/idp/admin/",
        "/idp/admin/realms",
        "/idp/realms/master/.well-known/openid-configuration",
        "/idp/realms/coa/.well-known/openid-configuration",
        "/idp/realms/platformX/protocol/openid-connect/certs",
        "/idp/realms/platform",
        "/idp/health/ready",
        "/idp/metrics",
        "/idp/Realms/platform/",
        "/IDP/realms/platform/",
    ],
)
def test_other_paths_under_idp_are_not_forwarded(target):
    assert not forwardable(target, PREFIXES)


@pytest.mark.parametrize(
    "target",
    [
        "/idp/realms/platform/../../admin/realms",
        "/idp/resources/../admin/realms",
        "/idp/realms/platform/./protocol",
        "/idp/realms/platform/..",
        "/idp/realms/platform/%2e%2e/%2e%2e/admin/realms",
        "/idp/realms/platform/%2E%2E/master/",
        "/idp/realms/platform/.%2e/admin",
        "/idp/realms/platform/..%2f..%2fadmin/realms",
        "/idp/realms/platform/..%2F..%2Fadmin",
        "/idp/realms/platform/..%5c..%5cadmin",
        "/idp/realms/platform/..\\..\\admin",
        "/idp/realms/platform/%252e%252e/admin/realms",
        "/idp/realms/platform/%25252e%25252e/admin",
        "/idp/realms/platform/..;/..;/admin/realms",
        "/idp/realms/platform/protocol;x=1/openid-connect/certs",
        "/idp/realms/platform//protocol/openid-connect/certs",
        "//idp/realms/platform/",
        "/idp//realms/platform/",
    ],
)
def test_paths_that_would_need_normalizing_are_refused_outright(target):
    assert not forwardable(target, PREFIXES)


def test_the_query_string_is_not_part_of_the_decision():
    assert forwardable("/idp/realms/platform/protocol/openid-connect/auth?next=/../../admin&x=%2e%2e", PREFIXES)
    assert not forwardable("/idp/admin/?p=/idp/realms/platform/", PREFIXES)


ACCOUNT = "/idp/realms/platform/account"


@pytest.mark.parametrize(
    "target",
    [
        f"{ACCOUNT}/sessions",
        f"{ACCOUNT}/sessions/f-0Y-zeXqPEwV5WgoAYlZtzo",
        f"{ACCOUNT}/sessions/0b6e8a52-7d1c-4c1e-9a35-3f1d2f6f0c11",
        f"{ACCOUNT}/applications/launchpad-web/sessions",
        f"{ACCOUNT}/applications/coa-mcp-cli/sessions",
    ],
)
def test_the_account_pages_three_sign_out_calls_take_delete(target):
    assert allowed_methods(target) == ("GET", "POST", "OPTIONS", "DELETE")


@pytest.mark.parametrize(
    "target",
    [
        f"{ACCOUNT}/",
        f"{ACCOUNT}/credentials/5f0c1d2e",
        f"{ACCOUNT}/credentials/5f0c1d2e/label",
        f"{ACCOUNT}/linked-accounts/some-provider",
        f"{ACCOUNT}/applications/launchpad-web/consent",
        f"{ACCOUNT}/resources/abc/permissions",
        f"{ACCOUNT}/sessions/",
        f"{ACCOUNT}/sessions/abc/def",
        f"{ACCOUNT}/sessions/devices/abc",
        f"{ACCOUNT}/sessions/a%62c",
        f"{ACCOUNT}/%73essions",
        f"{ACCOUNT}/Sessions",
        f"{ACCOUNT}/sessions/.hidden",
        f"{ACCOUNT}/sessions/" + "a" * 129,
        f"{ACCOUNT}/v1alpha1/sessions",
        f"{ACCOUNT}/applications/launchpad-web/sessions/",
        f"{ACCOUNT}/applications/a/b/sessions",
        f"{ACCOUNT}/credentials/abc?x={ACCOUNT}/sessions",
        f"{ACCOUNT}/sessions?current=true",
        f"{ACCOUNT}/sessions?current=false",
        f"{ACCOUNT}/sessions?",
        f"{ACCOUNT}/sessions/abc?x=1",
        f"{ACCOUNT}/applications/launchpad-web/sessions?x=1",
        f"{ACCOUNT}/organizations/abc",
        f"{ACCOUNT}/resources/abc",
        "/idp/realms/master/account/sessions",
        "/idp/realms/platform/protocol/openid-connect/token",
        "/idp/realms/platform/clients-registrations/default/launchpad-web",
        "/idp/resources/ab12c/account/sessions",
        "/idp/admin/realms/platform/users/5f0c1d2e",
    ],
)
def test_every_other_path_takes_get_post_and_options_only(target):
    assert allowed_methods(target) == ("GET", "POST", "OPTIONS")
