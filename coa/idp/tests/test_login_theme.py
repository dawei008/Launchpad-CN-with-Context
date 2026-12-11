# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The sign-in pages' look: the realm names a login theme, and the provider's image has it.

A realm that names a theme the image does not carry is shown Keycloak's default pages without
an error, so the two halves - the name in the realm's settings and the directory the image
copies - are held together here. What the pages look like is checked against the real image
(``idp/scripts/verify_oidc.py``) and by eye.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re

import idp_init
import pytest
import registration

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


def _has_chinese(text: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in text)


def test_an_english_page_says_its_tab_title_and_brand_line_in_english():
    """Keycloak prints the realm's one display name into the tab's title ("Sign in to {0}") and
    into the header (displayNameHtml through "loginTitleHtml"): an English page read
    "Sign in to 统一登录". The realm's English texts say both in English instead."""
    english = idp_init.PAGE_FRAME["en"]
    assert set(english) == {"loginTitle", "loginTitleHtml"}
    assert not any(_has_chinese(text) for text in english.values()), english
    assert english["loginTitle"] == "Sign in · Launchpad-CN with Context"
    # the same three spans as the Chinese line, the theme styles them alike
    assert re.fullmatch(r'(<span class="lp-brand-[a-z]+">[^<>&"\']+</span>){3}', english["loginTitleHtml"])
    assert re.findall(r'class="([^"]+)"', english["loginTitleHtml"]) == re.findall(
        r'class="([^"]+)"', idp_init.REALM_BRAND_HTML
    )
    # the Chinese page keeps the realm's display names in its header, and gets a title of the same shape
    assert idp_init.PAGE_FRAME["zh-CN"] == {"loginTitle": "登录 · Launchpad-CN with Context"}


def test_the_english_brand_tag_is_the_console_s():
    console = json.loads((FRONTEND_LOCALES / "en" / "common.json").read_text(encoding="utf-8"))["v2"]
    assert f'<span class="lp-brand-tag">{console["brandRegion"]}</span>' in idp_init.PAGE_FRAME["en"]["loginTitleHtml"]


def test_the_image_copies_the_theme_the_realm_names():
    dockerfile = (KEYCLOAK / "Dockerfile").read_text(encoding="utf-8")
    assert f"COPY themes/{idp_init.LOGIN_THEME} /opt/keycloak/themes/{idp_init.LOGIN_THEME}\n" in dockerfile
    admitted = (KEYCLOAK / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert f"!themes/{idp_init.LOGIN_THEME}" in admitted
    assert (THEME / "theme.properties").is_file()


def test_the_theme_is_style_sheets_and_one_page_of_its_own_on_top_of_keycloaks():
    properties = _properties()
    # Keycloak's own pages and messages underneath; of ours only the sign-in page's introduction.
    assert properties["parent"] == "keycloak.v2"
    assert properties["styles"].split() == ["css/styles.css", "css/platform.css"]
    # The console has no dark palette; without this the parent follows the browser's preference.
    assert properties["darkMode"] == "false"
    files = sorted(str(path.relative_to(THEME)) for path in THEME.rglob("*") if path.is_file())
    assert files == [
        "LICENSE-icons.txt",
        "login.ftl",
        "platform-hero.ftl",
        "resources/css/platform.css",
        "resources/fonts/LICENSE.txt",
        "resources/fonts/open-sans-400.woff2",
        "resources/fonts/open-sans-700.woff2",
        "resources/img/logo.svg",
        "theme.properties",
    ]


# keycloak.v2/login/login.ftl of the image's Keycloak, as the vendor ships it (sha256 of the file in
# org.keycloak.keycloak-themes-<version>.jar). A new Keycloak version means taking its file again.
KEYCLOAK_VERSION = "26.8.2"
KEYCLOAKS_LOGIN_FTL = "c9ec5c28a14aa30f0d6887044f431c2c04cbe1ad7732c1bf4a1c3c89250efe31"
OUR_LINE = '        <#include "platform-hero.ftl"><#-- platform: the product\'s introduction beside the card -->\n'


def test_the_sign_in_page_is_keycloaks_own_with_one_line_added():
    dockerfile = (KEYCLOAKS := KEYCLOAK / "Dockerfile").read_text(encoding="utf-8")
    assert f"quay.io/keycloak/keycloak:{KEYCLOAK_VERSION}@" in dockerfile, f"{KEYCLOAKS}: take login.ftl again"
    ours = (THEME / "login.ftl").read_text(encoding="utf-8")
    header, _, body = ours.partition("-->\n")
    assert header.startswith("<#--") and f"Keycloak {KEYCLOAK_VERSION}'s own keycloak.v2/login/login.ftl" in header
    assert body.count(OUR_LINE) == 1
    # the line sits in the "form" section, before Keycloak's form
    assert '<#elseif section = "form">\n' + OUR_LINE + '        <div id="kc-form">' in body
    assert hashlib.sha256(body.replace(OUR_LINE, "").encode("utf-8")).hexdigest() == KEYCLOAKS_LOGIN_FTL


def test_the_introduction_is_on_the_sign_in_page_only():
    including = sorted(path.name for path in THEME.glob("*.ftl") if "platform-hero.ftl" in path.read_text("utf-8"))
    assert including == ["login.ftl"]


def test_the_introduction_prints_only_the_realm_s_words_and_escapes_them():
    hero = (THEME / "platform-hero.ftl").read_text(encoding="utf-8")
    template = re.sub(r"<#--.*?-->", "", hero, flags=re.S)
    printed = re.findall(r"\$\{(.*?)\}", template)
    # every interpolation is msg() of a constant key, printed the way Keycloak prints its texts:
    # escaped (the templates' output format is HTML), never ?no_esc, never a sanitizer to let markup in
    assert printed and all(re.fullmatch(r'msg\("lp[A-Za-z]+"\)', item) for item in printed), printed
    for opening in ("?no_esc", "kcSanitize", "?html", "<#noautoesc", "<#outputformat", "url.", "login.", "message"):
        assert opening not in template, opening
    keys = set(re.findall(r'msg\("(lp[A-Za-z]+)"\)', template))
    for locale in registration.LOCALES:
        assert keys <= set(registration.SIGN_IN_PAGE[locale]), locale
        assert keys <= set(registration.MESSAGES[locale]), locale
    # left out while the realm does not have the words yet (msg() answers the key itself)
    assert template.lstrip().startswith('<#if msg("lpHeroTitle") != "lpHeroTitle">')


FRONTEND_LOCALES = pathlib.Path(__file__).resolve().parents[3] / "launchpad" / "frontend" / "src" / "locales"
STEPS = (("Create", "create"), ("Deploy", "deploy"), ("Invoke", "invoke"), ("Observe", "observe"))


@pytest.mark.parametrize("locale", registration.LOCALES)
def test_the_introduction_says_what_the_console_s_sign_in_page_says(locale):
    console = json.loads((FRONTEND_LOCALES / locale / "common.json").read_text(encoding="utf-8"))["auth"]["v2"]
    page = registration.SIGN_IN_PAGE[locale]
    assert page["lpHeroTitle"] == console["heroTitle"]
    assert page["lpHeroBody"] == console["heroBody"]
    for ours, theirs in STEPS:
        assert page[f"lpStep{ours}Title"] == console["steps"][theirs]["title"]
        assert page[f"lpStep{ours}Body"] == console["steps"][theirs]["body"]
    assert set(console["steps"]) == {theirs for _ours, theirs in STEPS}


def test_the_card_has_a_title_of_the_console_s_words():
    # Keycloak's own title is "登录到您的账户" / "Sign in to your account"; the console's card says 登录.
    assert registration.SIGN_IN_PAGE["zh-CN"]["loginAccountTitle"] == "登录"
    assert registration.SIGN_IN_PAGE["en"]["loginAccountTitle"] == "Sign in"


def test_the_drawings_are_the_console_s_and_their_license_is_carried():
    hero = (THEME / "platform-hero.ftl").read_text(encoding="utf-8")
    markup = re.sub(r"<#--.*?-->", "", hero, flags=re.S)
    assert markup.count("<svg ") == 4 and "<script" not in markup and " on" not in markup
    assert "ISC License" in (THEME / "LICENSE-icons.txt").read_text(encoding="utf-8")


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
