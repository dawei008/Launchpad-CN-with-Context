# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The sign-in pages' look: the realm names a login theme, and the provider's image has it.

A realm that names a theme the image does not carry is shown Keycloak's default pages without
an error, so the two halves - the name in the realm's settings and the directory the image
copies - are held together here. What the pages look like is checked against the real image
(``idp/scripts/verify_oidc.py``) and by eye.
"""

from __future__ import annotations

import pathlib
import re

import idp_init

KEYCLOAK = pathlib.Path(__file__).resolve().parents[1] / "keycloak"
THEME = KEYCLOAK / "themes" / idp_init.LOGIN_THEME / "login"


def _properties() -> dict[str, str]:
    lines = (THEME / "theme.properties").read_text(encoding="utf-8").splitlines()
    pairs = (line.split("=", 1) for line in lines if "=" in line and not line.lstrip().startswith("#"))
    return {key.strip(): value.strip() for key, value in pairs}


def test_the_realm_names_the_theme_and_its_brand_line(config):
    settings = idp_init.realm_settings(config)
    assert settings["loginTheme"] == "platform"
    assert settings["displayName"] == "统一登录"
    # The product's name, the small tag next to it, then what this page is: three spans the theme styles.
    assert settings["displayNameHtml"] == (
        '<span class="lp-brand-name">Launchpad-CN with Context</span>'
        '<span class="lp-brand-tag">中国区专用</span>'
        '<span class="lp-brand-realm">统一登录</span>'
    )


def test_the_brand_line_is_constant_markup_and_nothing_else():
    # Keycloak prints displayNameHtml as it is: it must never carry anything that came from outside.
    assert re.fullmatch(r'(<span class="lp-brand-[a-z]+">[^<>&"\']+</span>){3}', idp_init.REALM_BRAND_HTML)


def test_the_image_copies_the_theme_the_realm_names():
    dockerfile = (KEYCLOAK / "Dockerfile").read_text(encoding="utf-8")
    assert f"COPY themes/{idp_init.LOGIN_THEME} /opt/keycloak/themes/{idp_init.LOGIN_THEME}\n" in dockerfile
    admitted = (KEYCLOAK / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert f"!themes/{idp_init.LOGIN_THEME}" in admitted
    assert (THEME / "theme.properties").is_file()


def test_the_theme_is_style_sheets_on_top_of_keycloaks_own_pages():
    properties = _properties()
    # Keycloak's own pages and messages underneath: no template of ours to carry across an upgrade.
    assert properties["parent"] == "keycloak.v2"
    assert properties["styles"].split() == ["css/styles.css", "css/platform.css"]
    # The console has no dark palette; without this the parent follows the browser's preference.
    assert properties["darkMode"] == "false"
    files = sorted(str(path.relative_to(THEME)) for path in THEME.rglob("*") if path.is_file())
    assert files == [
        "resources/css/platform.css",
        "resources/fonts/LICENSE.txt",
        "resources/fonts/open-sans-400.woff2",
        "resources/fonts/open-sans-700.woff2",
        "resources/img/logo.svg",
        "theme.properties",
    ]


def test_the_sheet_refers_to_files_the_theme_has_and_to_nothing_outside_it():
    sheet = (THEME / "resources" / "css" / "platform.css").read_text(encoding="utf-8")
    referred = re.findall(r'url\("([^"]+)"\)', sheet)
    assert sorted(set(referred)) == ["../fonts/open-sans-400.woff2", "../fonts/open-sans-700.woff2", "../img/logo.svg"]
    for relative in referred:
        assert (THEME / "resources" / "css" / relative).resolve().is_file(), relative
    # Nothing is fetched from another origin, and nothing is imported.
    assert "http://" not in sheet and "https://" not in sheet and "@import" not in sheet


def test_what_the_reference_rules_out_is_not_in_the_sheet():
    sheet = re.sub(
        r"/\*.*?\*/", "", (THEME / "resources" / "css" / "platform.css").read_text(encoding="utf-8"), flags=re.S
    )
    # The console's look: no shadow, no gradient, radii of at most 4.
    assert "gradient" not in sheet
    assert set(re.findall(r"box-shadow:\s*([^;]+);", sheet)) <= {"none", "0 0 0 1px var(--lp-link)"}
    radii = re.findall(r"--lp-radius-[a-z]+:\s*(\d+)px", sheet) + re.findall(r"border-radius:\s*(\d+)px", sheet)
    assert radii and max(int(value) for value in radii) <= 4


def test_the_application_form_shows_a_login_name_outside_the_rule_before_it_is_submitted():
    sheet = (THEME / "resources" / "css" / "platform.css").read_text(encoding="utf-8")
    # Keycloak's form switches the browser's own validation off (novalidate), so nothing stops the
    # submission; the field and the rule beneath it turn red as soon as the field is left.
    assert "#kc-register-form .pf-v5-c-form-control:has(> input#username:invalid:not(:focus))" in sheet
    assert "#form-help-text-after-username" in sheet


def test_the_application_form_states_the_password_s_length_and_it_is_the_realm_s():
    sheet = (THEME / "resources" / "css" / "platform.css").read_text(encoding="utf-8")
    (length,) = re.findall(r"length\((\d+)\)", idp_init.PASSWORD_POLICY)
    # Beside the label of the password field, on the application form only, in the page's language.
    chinese = re.search(r'#kc-register-form label\[for="password"\]::after \{\s*content: "([^"]+)";', sheet)
    english = re.search(
        r'html\[lang="en"\] #kc-register-form label\[for="password"\]::after \{\s*content: "([^"]+)";', sheet
    )
    assert chinese and chinese.group(1) == f"（至少 {length} 位，不能与登录名相同）"
    assert english and english.group(1) == f" (at least {length} characters, not the login name)"
    # The sign-in page's password field has no such note: the selector names the application form.
    assert sheet.count('label[for="password"]::after') == 2
