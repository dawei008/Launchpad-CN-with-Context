# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The provider's own account page for an account without an e-mail address.

Such an account carries ``<login name>@<realm>.invalid`` (``idp_init.placeholder_email``), the
address COA keys the person by. The console and the data pages never show it; the one page
of Keycloak's that would is the account page's personal information. The realm names an
account theme, the image has it, and the theme's one script stands between the page and
the account API: the page is given "no e-mail set" in place of the address, and what the
page sends back reaches the provider with the address as it is held. Nothing stored
changes.

The script is run here by ``node`` against the page's two requests
(``tests/account_page/drive.mjs``); that the real page loads it is checked against the real
image (``idp/scripts/verify_oidc.py``, group ``theme``).
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess

import idp_init
import pytest
import registration

IDP = pathlib.Path(__file__).resolve().parents[1]
THEME = IDP / "keycloak" / "themes" / idp_init.ACCOUNT_THEME / "account"
SCRIPT = THEME / "resources" / "js" / "no-mailbox.js"
DRIVER = pathlib.Path(__file__).resolve().parent / "account_page" / "drive.mjs"

EMAIL_FIELD = {"name": "email", "displayName": "${email}", "readOnly": True, "annotations": {}}
OTHER_FIELDS = [
    {"name": "username", "displayName": "${username}", "readOnly": True},
    {"name": registration.CONTACT_ATTRIBUTE, "displayName": "${applicationContactEmail}", "readOnly": False},
]


def account(email: str | None, *, username: str = "zhangsan") -> dict:
    held = {
        "id": "5f0c0f6e-0001",
        "username": username,
        "emailVerified": True,
        "attributes": {registration.CONTACT_ATTRIBUTE: ["zhang.san@corp.example"]},
        "userProfileMetadata": {"attributes": [OTHER_FIELDS[0], EMAIL_FIELD, OTHER_FIELDS[1]]},
    }
    return held if email is None else {**held, "email": email}


NO_EMAIL = registration.MESSAGES["zh-CN"][registration.MESSAGE_NO_EMAIL]
# What the page is served as its texts: Keycloak's own and the realm's, as a list.
TEXTS = [{"key": "email", "value": "Email"}, {"key": registration.MESSAGE_NO_EMAIL, "value": NO_EMAIL}]


def page(
    held: dict,
    *,
    edits: dict | None = None,
    realm: str = idp_init.REALM,
    status: int = 200,
    texts: list | None = TEXTS,
) -> dict:
    """What the account page is given for *held*, and what the provider is sent when it saves."""
    node = shutil.which("node")
    assert node, "node is needed to run the account theme's script (the same one the console's gate uses)"
    scenario = {"realm": realm, "account": held, "status": status, "texts": texts}
    if edits is not None:
        scenario["edits"] = edits
    done = subprocess.run(
        [node, str(DRIVER), str(SCRIPT), json.dumps(scenario)], capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout)


def field(shown: dict, name: str) -> dict:
    return next(item for item in shown["userProfileMetadata"]["attributes"] if item["name"] == name)


def _properties() -> dict[str, str]:
    lines = (THEME / "theme.properties").read_text(encoding="utf-8").splitlines()
    pairs = (line.split("=", 1) for line in lines if "=" in line and not line.lstrip().startswith("#"))
    return {key.strip(): value.strip() for key, value in pairs}


# --- the realm, the image and the theme belong together ------------------------------------


def test_the_realm_names_the_account_theme_the_image_carries(config):
    assert idp_init.realm_settings(config)["accountTheme"] == idp_init.ACCOUNT_THEME
    dockerfile = (IDP / "keycloak" / "Dockerfile").read_text(encoding="utf-8")
    assert f"COPY themes/{idp_init.ACCOUNT_THEME} /opt/keycloak/themes/{idp_init.ACCOUNT_THEME}\n" in dockerfile
    assert (THEME / "theme.properties").is_file()


def test_the_theme_is_keycloaks_own_page_and_one_script():
    properties = _properties()
    # Keycloak's single-page application underneath: no template of ours to carry across an upgrade.
    assert properties == {"parent": "keycloak.v3", "scripts": "js/no-mailbox.js"}
    files = sorted(str(path.relative_to(THEME)) for path in THEME.rglob("*") if path.is_file())
    assert files == ["resources/js/no-mailbox.js", "theme.properties"]


def test_what_stands_for_the_address_is_a_text_of_the_realm_in_both_languages():
    assert registration.MESSAGES["zh-CN"][registration.MESSAGE_NO_EMAIL] == "未设置邮箱"
    assert registration.MESSAGES["en"][registration.MESSAGE_NO_EMAIL] == "No e-mail set"
    # the script names the key and no sentence of its own
    script = SCRIPT.read_text(encoding="utf-8")
    assert f'"{registration.MESSAGE_NO_EMAIL}"' in script
    assert "未设置邮箱" not in script and "No e-mail set" not in script


def test_the_script_takes_the_domain_from_the_realm_it_runs_in():
    # one definition of the made-up address: the initializer's (<login name>@<realm>.invalid)
    assert idp_init.placeholder_email("zhangsan") == f"zhangsan@{idp_init.REALM}.invalid"
    assert f"{idp_init.REALM}.invalid" not in SCRIPT.read_text(encoding="utf-8")


# --- what the page is given -----------------------------------------------------------------


@pytest.mark.parametrize(
    "address", ["zhangsan@platform.invalid", "admin@platform.invalid", "Zhang.San-2@Platform.Invalid"]
)
def test_an_account_without_a_mailbox_is_shown_no_address(address):
    held = account(address)
    shown = page(held)["shown"]
    assert shown["email"] == "未设置邮箱"
    assert "invalid" not in json.dumps(shown).lower()
    # everything else is as the provider answered it: the field is still not the person's to change
    assert {**shown, "email": address} == held
    assert field(shown, "email")["readOnly"] is True


def test_the_field_is_empty_when_the_page_s_texts_cannot_be_had():
    shown = page(account("zhangsan@platform.invalid"), texts=None)["shown"]
    assert shown["email"] == ""
    assert page(account("zhangsan@platform.invalid"), texts=[])["shown"]["email"] == ""


@pytest.mark.parametrize(
    "address",
    [
        "zhang.san@corp.example",
        "someone@platform.invalid.example",
        "someone@notplatform.invalid",
        "@platform.invalid",
        "",
        None,
    ],
)
def test_any_other_account_is_shown_what_the_provider_holds(address):
    held = account(address)
    assert page(held)["shown"] == held


def test_the_rule_follows_the_realm_and_not_a_name_written_into_the_script():
    held = account("zhangsan@staging.invalid")
    assert page(held, realm="staging")["shown"]["email"] == NO_EMAIL
    assert page(held)["shown"] == held


def test_a_refused_read_and_the_page_s_other_requests_pass_untouched():
    refused = page({"error": "unauthorized"}, status=401)
    assert refused["status"] == 401 and refused["shown"] is None
    result = page(account("zhangsan@platform.invalid"))
    assert result["other"] == [{"type": "password"}]
    assert result["asked"] == [
        "GET /account/",
        f"GET /idp/resources/{idp_init.REALM}/account/zh-CN",
        "GET /account/credentials",
    ]


# --- what the provider is sent --------------------------------------------------------------


@pytest.mark.parametrize("texts", [TEXTS, None])
def test_saving_the_form_sends_the_address_back_as_it_is_held(texts):
    edits = {registration.CONTACT_ATTRIBUTE: ["new.contact@corp.example"], "locale": ["en"]}
    saved = page(account("zhangsan@platform.invalid"), edits=edits, texts=texts)["saved"]
    assert saved["email"] == "zhangsan@platform.invalid"
    assert saved["attributes"] == edits
    assert saved["username"] == "zhangsan"


def test_saving_the_form_of_an_account_with_a_mailbox_sends_what_the_page_sent():
    held = account("zhang.san@corp.example")
    saved = page(held, edits={"locale": ["en"]})["saved"]
    assert saved["email"] == "zhang.san@corp.example"
    assert saved["attributes"]["locale"] == ["en"]
