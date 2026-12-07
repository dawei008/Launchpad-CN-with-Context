"""身份源登录页的读法，和 Cookie 罐的规则。"""

from __future__ import annotations

import acceptance_fakes as fakes
import pytest

from lpcoa_acceptance import idp
from lpcoa_acceptance.http import Agent, Cookie

LOGIN = """
<html><head><title>Sign in to platform</title></head><body>
<form id="kc-form-login" action="ENTRY/idp/realms/platform/login-actions/authenticate?session_code=abc&amp;execution=e&amp;tab_id=t" method="post">
 <input tabindex="1" id="username" name="username" value="" type="text" autofocus/>
 <input id="password" name="password" type="password"/>
 <input type="hidden" id="id-hidden-input" name="credentialId" value="cred-1"/>
 <span id="input-error" class="pf-c-form__helper-text pf-m-error" aria-live="polite">
    Invalid username   or password.
 </span>
 <input name="login" id="kc-login" type="submit" value="Sign In"/>
</form></body></html>
"""
CHANGE = """
<html><head><title>Update password</title></head><body>
<div class="pf-c-alert alert-error"><span class="kc-feedback-text">You need to change your password.</span></div>
<form id="kc-passwd-update-form" action="/idp/realms/platform/login-actions/required-action?execution=UPDATE_PASSWORD" method="post">
 <input type="text" id="username" name="username" value="someone" readonly="readonly" style="display:none;"/>
 <input type="password" id="password" name="password" style="display:none;"/>
 <input type="password" id="password-new" name="password-new"/><input type="password" id="password-confirm" name="password-confirm"/>
 <br><input type="submit" value="Submit"/>
</form></body></html>
"""


def test_the_login_form_is_read_with_its_hidden_fields_and_its_error_text():
    page = idp.read_page(LOGIN)
    (form,) = page.forms
    assert form.method == "post" and "session_code=abc&execution=e" in form.action  # &amp; 还原了
    assert form.fields == {"username": ("text", ""), "password": ("password", ""), "credentialId": ("hidden", "cred-1"), "login": ("submit", "Sign In")}
    assert page.said == "Invalid username or password." and page.title == "Sign in to platform"


def test_the_change_form_is_told_from_the_login_form_although_it_has_a_password_field_too():
    page = idp.read_page(CHANGE)
    assert "password-new" in page.forms[0].fields and "password" in page.forms[0].fields
    assert page.said == "You need to change your password."


class Pages:
    """一个脚本化的传输：按顺序给出应答，记下每个请求。"""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def __call__(self, method, url, headers, body, timeout):
        self.requests.append((method, url, headers, body.decode() if body else None))
        status, response_headers, text = self.answers.pop(0)
        return status, response_headers, text


START = fakes.ISSUER + "/protocol/openid-connect/auth?client_id=x"
BACK = fakes.CONSOLE + "/api/auth/oidc/callback"
LOGIN = LOGIN.replace("ENTRY", fakes.ENTRY)


def walk(pages, account=None):
    return idp.walk(Agent(pages), START, account, BACK, issuer=fakes.ISSUER)


def test_a_sign_in_with_a_temporary_password_submits_both_forms_and_ends_at_the_callback():
    pages = Pages((200, [], LOGIN.replace("Invalid username   or password.", "")), (200, [], CHANGE), (302, [("Location", BACK + "?code=c1&state=s")], ""))
    account = idp.Account("someone@example.com", "temporary", "the-new-password")
    result = walk(pages, account)
    assert result.location == BACK + "?code=c1&state=s" and result.form_shown and result.password_changed
    assert (account.password, account.new_password) == ("the-new-password", None)  # 同一个对象之后还能登录
    _, first, second = pages.requests
    assert first[0] == "POST" and first[1].startswith(fakes.ISSUER + "/login-actions/authenticate?session_code=abc&execution=e")
    assert first[3] == "credentialId=cred-1&password=temporary&username=someone%40example.com"
    assert second[1] == fakes.ISSUER + "/login-actions/required-action?execution=UPDATE_PASSWORD"  # 相对地址补全了
    assert second[3] == "password-new=the-new-password&password-confirm=the-new-password"  # 不带那两个隐藏起来的输入框
    assert all("c1" not in hop and "session_code" not in hop for hop in result.hops)  # 经过的地址不带查询串


def test_the_login_form_again_after_submitting_is_a_refusal_with_the_pages_words():
    pages = Pages((200, [], LOGIN.replace("Invalid username   or password.", "")), (200, [], LOGIN))
    with pytest.raises(idp.Refused) as refused:
        walk(pages, idp.Account("someone", "wrong"))
    assert refused.value.said == "Invalid username or password." and "wrong" not in str(refused.value)


def test_a_form_where_none_is_expected_is_reported_not_filled():
    pages = Pages((200, [], LOGIN))
    with pytest.raises(idp.FormShown):
        walk(pages, None)
    assert len(pages.requests) == 1


def test_a_change_of_password_is_not_made_without_a_new_one():
    pages = Pages((200, [], LOGIN), (200, [], CHANGE))
    with pytest.raises(idp.NewPasswordRequired):
        walk(pages, idp.Account("someone", "temporary"))
    assert len(pages.requests) == 2  # 没有提交换密码的表单


def test_an_error_page_without_a_form_is_a_refusal():
    page = '<html><body><div class="alert-error"><span class="kc-feedback-text">Invalid parameter: redirect_uri</span></div></body></html>'
    with pytest.raises(idp.Refused) as refused:
        walk(Pages((400, [], page)), None)
    assert refused.value.said == "Invalid parameter: redirect_uri"


@pytest.mark.parametrize("answer, said", [
    ((302, [("Location", "https://elsewhere.example.internal/collect")], ""), "身份源之外"),
    ((302, [], ""), "没有 Location"),
    ((200, [], "<html><head><title>Something else</title></head><body><form action='/x'><input name='otp'></form></body></html>"), "没有认识的表单"),
    ((200, [], LOGIN.replace(fakes.ENTRY, "https://elsewhere.example.internal")), "别的地址"),
])
def test_anything_unexpected_stops_the_walk(answer, said):
    with pytest.raises(idp.IdpError) as stopped:
        walk(Pages(answer), idp.Account("someone", "password"))
    assert said in str(stopped.value) and not isinstance(stopped.value, idp.Refused)


def test_a_walk_that_never_returns_is_cut():
    loop = (302, [("Location", fakes.ISSUER + "/again")], "")
    with pytest.raises(idp.IdpError, match="还没有回到应用"):
        walk(Pages(*[loop] * 40), None)


def test_pkce_and_claims():
    verifier, challenge = idp.pkce_pair()
    assert len(verifier) >= 43 and len(challenge) == 43 and "=" not in challenge
    url = idp.authorization_url("https://x/auth", "coa-web", "https://c/authenticate/", "st", challenge)
    assert "code_challenge_method=S256" in url and "client_secret" not in url and "response_type=code" in url
    assert idp.claims("not-a-jwt") == {} and idp.safe_claims("a.b.c") == {}


# ---- Cookie 罐 -----------------------------------------------------------------------------


def jar_after(*set_cookie: str, at: str = "https://h.example.internal:8443/api/auth/login") -> Agent:
    agent = Agent(Pages((200, [("Set-Cookie", value) for value in set_cookie], "{}")))
    agent.get(at)
    return agent


def names(agent: Agent, url: str) -> list[str]:
    return [cookie.name for cookie in agent.cookies(url)]


def test_cookies_go_to_their_path_and_below_only():
    agent = jar_after("launchpad_session=s1; Path=/api; HttpOnly; Secure; SameSite=lax", "launchpad_oidc_session=o1; Path=/api/auth",
                      "KEYCLOAK_IDENTITY=k1; Path=/idp/realms/platform/")
    host = "https://h.example.internal:8443"
    assert names(agent, host + "/api/agents") == ["launchpad_session"]
    assert names(agent, host + "/api/auth/status") == ["launchpad_oidc_session", "launchpad_session"]
    assert names(agent, host + "/apix") == [] and names(agent, host + "/") == []
    assert names(agent, host + "/idp/realms/platform/protocol/openid-connect/auth") == ["KEYCLOAK_IDENTITY"]
    assert names(agent, "https://h.example.internal:9999/api/agents") == ["launchpad_session"]  # 同一个主机名，不分端口（与浏览器相同）
    assert names(agent, "https://other.example.internal:8443/api/agents") == []


def test_a_cookie_without_a_path_gets_the_directory_of_the_request():
    agent = jar_after("tx=1", at="https://h.example.internal/api/auth/oidc/login")
    assert agent.cookie("https://h.example.internal", "tx").path == "/api/auth/oidc"


@pytest.mark.parametrize("deletion", ["launchpad_session=; Max-Age=0; Path=/api", "launchpad_session=x; Max-Age=0; Path=/api",
                                      'launchpad_session=""; expires=Thu, 01 Jan 1970 00:00:00 GMT; Path=/api'])
def test_a_deleted_cookie_is_gone(deletion):
    agent = jar_after("launchpad_session=s1; Path=/api")
    agent._store("https://h.example.internal:8443/api/auth/logout", [("Set-Cookie", deletion)])
    assert agent.cookie("https://h.example.internal:8443", "launchpad_session") is None


def test_cookie_facts_carry_attributes_never_the_value():
    agent = jar_after("launchpad_session=eyJsecret; Max-Age=28800; Path=/api; HttpOnly; Secure; SameSite=Lax")
    facts = agent.cookie("https://h.example.internal:8443", "launchpad_session").facts()
    assert facts == {"path": "/api", "httpOnly": True, "secure": True, "sameSite": "lax", "maxAge": 28800, "looksLikeAToken": True}
    assert "eyJsecret" not in str(facts)


def test_a_request_can_be_sent_without_the_jar():
    pages = Pages((200, [("Set-Cookie", "a=1; Path=/")], ""), (200, [("Set-Cookie", "b=2; Path=/")], ""), (200, [], ""))
    agent = Agent(pages)
    agent.get("https://h.example.internal/")
    agent.get("https://h.example.internal/token", cookies=False)
    agent.put_cookie("https://h.example.internal", Cookie("c", "3", "/"))
    agent.get("https://h.example.internal/")
    assert "Cookie" not in pages.requests[1][2] and pages.requests[2][2]["Cookie"] == "a=1; c=3"  # b 没有存
