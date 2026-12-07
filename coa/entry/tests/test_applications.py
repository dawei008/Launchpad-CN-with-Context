"""The registration form of the bundled identity provider behind the entry (docs/cn/interfaces/idp.md, section 8a).

A submission creates an account, so the entry bounds how many it forwards and refuses the login names nobody may
apply for; everything else under the provider's prefixes is forwarded as it is.
"""

from __future__ import annotations

from urllib.parse import urlencode

import pytest
from coa_entry import applications
from coa_entry.applications import Refusal, SubmissionWindow, screen
from yarl import URL

from .conftest import World, WorldFactory
from .rawhttp import raw_request

FORM = "/idp/realms/platform/login-actions/registration"
QUERY = "?session_code=abc&execution=e1&client_id=launchpad-web&tab_id=t1"
URLENCODED = {"Content-Type": "application/x-www-form-urlencoded"}


def body(username: str = "zhangsan", **extra: str) -> bytes:
    fields = {
        "username": username,
        "password": "correct-horse-battery",
        "password-confirm": "correct-horse-battery",
        "contactEmail": "zhang.san@example.com",
        **extra,
    }
    return urlencode(fields).encode()


async def submit(world: World, data: bytes, *, path: str = FORM + QUERY, headers: dict[str, str] | None = None):
    return await world.client.post(URL(path, encoded=True), data=data, headers=headers or URLENCODED)


# ── what is forwarded ────────────────────────────────────────────────────────


async def test_an_application_is_forwarded_byte_for_byte(world: World) -> None:
    sent_body = body("zhangsan", locale="zh-CN")
    response = await submit(world, sent_body)

    assert response.status == 200
    (sent,) = world.idp.requests
    assert sent.raw_path == FORM + QUERY
    assert sent.body == sent_body
    assert sent.header("content-length") == str(len(sent_body))
    assert sent.header("content-type") == "application/x-www-form-urlencoded"
    # The address the provider records as where the application came from is the one the entry saw.
    assert sent.headers["x-forwarded-for"] == ["127.0.0.1"]


async def test_a_chunked_submission_is_read_decided_and_forwarded_with_a_length(world: World) -> None:
    async def pieces():
        yield b"username=zhang"
        yield b"san&password=correct-horse-battery&password-confirm=correct-horse-battery"

    response = await world.client.post(URL(FORM + QUERY, encoded=True), data=pieces(), headers=URLENCODED)
    assert response.status == 200
    assert world.idp.requests[0].body.startswith(b"username=zhangsan&")


async def test_the_page_itself_and_every_other_form_are_not_screened(world: World) -> None:
    # Fetching the form, signing in and the token endpoint take whatever they are sent.
    assert (await world.client.get(URL(FORM + QUERY, encoded=True))).status == 200
    for path in (
        "/idp/realms/platform/login-actions/authenticate?execution=e1",
        "/idp/realms/platform/protocol/openid-connect/token",
    ):
        response = await world.client.post(
            URL(path, encoded=True), data=b"username=Admin&password=x", headers=URLENCODED
        )
        assert response.status == 200
    assert len(world.idp.requests) == 3


# ── which login names ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "name",
    [
        "admin",
        "local-admin",
        "enduser-smoke",
        "root",
        "administrator",
        "service-account-launchpad-web",
        # a name that contains one of them reads as an authority just the same
        "admin2",
        "sysadmin1",
        "launchpad-admin",
        "it-support",
        "security.team",
    ],
)
async def test_a_reserved_login_name_never_reaches_the_provider(world: World, name: str) -> None:
    response = await submit(world, body(name))

    assert response.status == 400
    assert world.idp.requests == []
    page = await response.text()
    # The provider's own sentence for a name that is taken: a reserved one is not told apart from it.
    assert "这个登录名不能用，请换一个。" in page
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "name",
    [
        "Admin",  # the provider would lower it to a reserved name
        "ZhangSan",
        "zhang san",
        "ab",
        "a" * 33,
        "zhang@example.com",  # the provider answers "taken" for an address that has an account
        "-zhang",
        "张三",
        "admin\n",
        " admin",
        "",
    ],
)
async def test_a_login_name_outside_the_rule_never_reaches_the_provider(world: World, name: str) -> None:
    response = await submit(world, body(name))

    assert response.status == 400
    assert world.idp.requests == []
    assert "3 到 32 位" in await response.text()


async def test_the_refusal_is_in_the_language_of_the_page_the_form_came_from(world: World) -> None:
    response = await submit(world, body("Admin", locale="en"))
    page = await response.text()
    assert "A login name is 3 to 32 characters" in page
    assert 'lang="en"' in page


async def test_the_refusal_echoes_nothing_the_client_sent(world: World) -> None:
    response = await submit(world, body("<script>alert(1)</script>", locale='"><img src=x>'))
    page = await response.text()
    assert "alert" not in page and "img" not in page
    assert page == applications.refusal_page(applications.Refusal(400, "name_form")).text
    assert response.headers["Content-Type"].startswith("text/html")
    assert response.headers["X-Content-Type-Options"] == "nosniff"


# ── the same form, spelled so that two readers could disagree ────────────────


@pytest.mark.parametrize(
    "data",
    [
        b"username=zhangsan&username=admin",  # which of two a server takes is its own business
        b"username=admin&username=zhangsan",
        b"password=correct-horse-battery",  # no login name at all
        b"Username=admin&password=x",  # not the field the provider reads
        b"x=1;username=admin&username=zhangsan&password=x",  # ";" read as a separator by some servers
        b"username=zhangsan;x&password=x",
        b"username=zhangsan&password",  # a field without "="
        b"username=%ff%fe&password=x",  # not UTF-8
        b"\xff\xfeusername=zhangsan",
        b"",
        b"&".join(b"f%d=1" % i for i in range(40)) + b"&username=zhangsan",  # more fields than a form has
    ],
)
async def test_a_body_that_is_not_one_plain_form_with_one_login_name_is_refused(world: World, data: bytes) -> None:
    response = await submit(world, data)
    assert response.status == 400
    assert world.idp.requests == []


@pytest.mark.parametrize(
    "content_type",
    [
        "multipart/form-data; boundary=x",
        "application/json",
        "text/plain",
        "application/x-www-form-urlencoded; charset=utf-16",
        "application/x-www-form-urlencoded; boundary=x",
        "",
    ],
)
async def test_another_content_type_is_refused(world: World, content_type: str) -> None:
    response = await submit(world, body(), headers={"Content-Type": content_type})
    assert response.status == 415
    assert world.idp.requests == []


async def test_two_content_types_are_refused_whatever_the_first_says(world: World) -> None:
    data = body("admin2")
    head = (
        f"POST {FORM} HTTP/1.1\r\nHost: x\r\nContent-Type: application/x-www-form-urlencoded\r\n"
        f"Content-Type: multipart/form-data; boundary=x\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n"
    ).encode()
    status, _headers, answer = await raw_request(world.client.server.port, head + data)
    # (the HTTP layer already refuses a request that states its type twice; the screen would, too)
    assert status in (400, 415), answer[:200]
    assert world.idp.requests == []


@pytest.mark.parametrize(
    "content_type", ["application/x-www-form-urlencoded; charset=UTF-8", "Application/X-WWW-Form-Urlencoded"]
)
async def test_the_ways_a_browser_names_the_form_are_accepted(world: World, content_type: str) -> None:
    assert (await submit(world, body(), headers={"Content-Type": content_type})).status == 200


@pytest.mark.parametrize(
    "path",
    [
        FORM,
        FORM + "/",
        FORM + "/" + QUERY,
        "/idp/realms/platform/login-actions/registratio%6e" + QUERY,  # the provider decodes an escaped letter
        "/idp/realms/platform/login-actions/%72egistration",
        "/idp/realms/platform/login-%61ctions/registration",
        FORM + "/extra",
        # (the provider tells upper from lower case and would not find these; they are screened all the same)
        "/idp/realms/platform/login-actions/Registration",
        "/idp/realms/platform/LOGIN-ACTIONS/REGISTRATION/",
        "/idp/realms/platform/login-actions/%52egistration",
    ],
)
async def test_the_form_is_screened_however_its_address_is_spelled(world: World, path: str) -> None:
    response = await submit(world, body("admin"), path=path)
    assert response.status == 400
    assert world.idp.requests == []


@pytest.mark.parametrize(
    ("target", "screened"),
    [
        (FORM, True),
        (FORM + "/", True),
        (FORM + "//", True),
        (FORM + "/?x=1", True),
        (FORM + "//extra", True),
        ("/idp/realms/platform//login-actions/registration", True),
        ("/IDP/Realms/Platform/Login-Actions/Registration", True),
        ("/idp/realms/platform/login-actions/registration%2F", True),
        # other forms of the provider, and a name that merely begins like it
        ("/idp/realms/platform/login-actions/registrations", False),
        ("/idp/realms/platform/login-actions/authenticate", False),
        ("/idp/realms/platform/protocol/openid-connect/registrations", False),
        ("/idp/realms/platform/login-actions/registration-other", False),
    ],
)
def test_every_spelling_of_the_form_s_address_is_one_address(target: str, screened: bool) -> None:
    """The decision itself, apart from the router: no spelling the router might one day let through slips by."""
    from coa_entry.forward import _is_registration

    assert _is_registration(target) is screened


def test_two_content_types_are_refused_by_the_screen_itself() -> None:
    """The HTTP layer refuses such a request first today; the screen does not rely on that."""
    from coa_entry.forward import _stated_content_type
    from multidict import CIMultiDict

    form, other = "application/x-www-form-urlencoded", "multipart/form-data; boundary=x"
    assert _stated_content_type(CIMultiDict([("Content-Type", form)])) == form
    assert _stated_content_type(CIMultiDict()) == ""
    for pair in ((form, other), (other, form), (form, form)):
        stated = _stated_content_type(CIMultiDict([("Content-Type", pair[0]), ("content-type", pair[1])]))
        assert stated == ""
        refusal, _locale = screen(stated, body("zhangsan"))
        assert refusal is not None and refusal.status == 415


@pytest.mark.parametrize(
    "path",
    [
        "/idp/realms/platform/login-actions/registration%2F",
        "/idp/realms/platform/login-actions//registration",
        "/idp/realms/platform/login-actions/registration;x=1",
        "/idp/realms/platform/login-actions/registration%252f",
        # another spelling of the prefix is not the provider's prefix at all
        "/idp/realms/Platform/login-actions/registration",
        "/IDP/realms/platform/login-actions/registration",
    ],
)
async def test_a_spelling_the_router_refuses_reaches_neither_the_screen_nor_the_provider(
    world: World, path: str
) -> None:
    response = await submit(world, body("zhangsan"), path=path)
    assert response.status in (400, 404)
    assert world.idp.requests == []


async def test_a_body_over_the_limit_is_refused(make_world: WorldFactory) -> None:
    world = await make_world(env={"ENTRY_MAX_IDP_BODY_BYTES": "256"})
    response = await submit(world, body(contactEmail="x" * 400 + "@example.com"))
    assert response.status == 413
    assert world.idp.requests == []


# ── how often ────────────────────────────────────────────────────────────────


async def test_one_source_is_bounded_and_told_when_to_come_back(make_world: WorldFactory) -> None:
    world = await make_world(env={"ENTRY_REGISTRATION_PER_ADDRESS": "2", "ENTRY_REGISTRATION_TOTAL": "50"})
    assert (await submit(world, body("zhangsan"))).status == 200
    assert (await submit(world, body("lisi"))).status == 200

    refused = await submit(world, body("wangwu"))

    assert refused.status == 429
    assert 0 < int(refused.headers["Retry-After"]) <= 3601
    page = await refused.text()
    assert "申请过于频繁" in page
    # ... and the page says the same wait the header does, in minutes
    minutes = -(-int(refused.headers["Retry-After"]) // 60)
    assert f"请在约 {minutes} 分钟后再试" in page
    assert len(world.idp.requests) == 2


async def test_a_submission_refused_for_its_name_counts_so_trying_names_is_bounded_too(
    make_world: WorldFactory,
) -> None:
    world = await make_world(env={"ENTRY_REGISTRATION_PER_ADDRESS": "2"})
    assert (await submit(world, body("admin"))).status == 400
    assert (await submit(world, body("root"))).status == 400
    assert (await submit(world, body("zhangsan"))).status == 429
    assert world.idp.requests == []


async def test_submissions_refused_for_their_content_take_nothing_from_the_others(make_world: WorldFactory) -> None:
    """Junk uses up its own source's share, never what is there for everybody."""
    world = await make_world(env={"ENTRY_REGISTRATION_PER_ADDRESS": "10", "ENTRY_REGISTRATION_TOTAL": "2"})
    for name in ("admin", "root", "Not A Name"):
        assert (await submit(world, body(name))).status == 400
    # The total is for what reaches the provider: the three above took nothing of it. Two get through ...
    assert (await submit(world, body("zhangsan"))).status == 200
    assert (await submit(world, body("lisi"))).status == 200
    assert len(world.idp.requests) == 2
    # ... and the third is told to come back, although its source still has room of its own.
    refused = await submit(world, body("wangwu"))
    assert refused.status == 429 and "申请过于频繁" in await refused.text()
    assert 0 < int(refused.headers["Retry-After"]) <= 3601
    assert len(world.idp.requests) == 2
    # Junk is still answered for what it is while the source has room: the total is not what refuses it.
    assert (await submit(world, body("admin"))).status == 400


async def test_the_source_is_the_peer_of_the_connection_whatever_a_header_says(make_world: WorldFactory) -> None:
    world = await make_world(env={"ENTRY_REGISTRATION_PER_ADDRESS": "2"})
    for n, claimed in enumerate(("203.0.113.1", "203.0.113.2", "203.0.113.3")):
        response = await submit(
            world,
            body(f"zhang{n}"),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Forwarded-For": claimed,
                "X-Real-IP": claimed,
                "Forwarded": f"for={claimed}",
            },
        )
        assert response.status == (200 if n < 2 else 429), n
    assert len(world.idp.requests) == 2


async def test_signing_in_is_not_bounded_by_the_applications_window(make_world: WorldFactory) -> None:
    world = await make_world(env={"ENTRY_REGISTRATION_PER_ADDRESS": "1", "ENTRY_REGISTRATION_TOTAL": "1"})
    assert (await submit(world, body("zhangsan"))).status == 200
    assert (await submit(world, body("lisi"))).status == 429
    for _ in range(3):
        response = await world.client.post(
            "/idp/realms/platform/login-actions/authenticate", data=b"username=zhangsan&password=x", headers=URLENCODED
        )
        assert response.status == 200
    assert (await world.client.get(URL(FORM + QUERY, encoded=True))).status == 200


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class TestSubmissionWindow:
    def test_each_source_has_its_own_bound(self) -> None:
        window = SubmissionWindow(per_address=2, total=100, window_seconds=3600, clock=Clock())
        assert [window.admit("198.51.100.1") for _ in range(3)] == [0, 0, 3601]
        assert window.admit("198.51.100.2") == 0

    def test_what_is_forwarded_is_bounded_for_all_sources_together(self) -> None:
        window = SubmissionWindow(per_address=2, total=3, window_seconds=3600, clock=Clock())
        assert [window.admit(f"198.51.100.{i}") for i in range(4)] == [0, 0, 0, 0]
        assert [window.admit_forward() for _ in range(4)] == [0, 0, 0, 3601]

    def test_one_source_cannot_use_up_the_total_however_much_it_sends(self) -> None:
        window = SubmissionWindow(per_address=3, total=5, window_seconds=3600, clock=Clock())
        forwarded = 0
        for _ in range(500):
            if window.admit("198.51.100.1") == 0 and window.admit_forward() == 0:
                forwarded += 1
        assert forwarded == 3
        # Somebody else still gets through: two of the five are left.
        assert window.admit("198.51.100.2") == 0 and window.admit_forward() == 0
        assert window.admit("198.51.100.2") == 0 and window.admit_forward() == 0

    def test_a_submission_that_is_not_forwarded_does_not_count_in_all(self) -> None:
        window = SubmissionWindow(per_address=10, total=1, window_seconds=3600, clock=Clock())
        for i in range(60):
            assert window.admit(f"198.51.100.{i}") == 0  # read, found wanting, never forwarded
        assert window.admit_forward() == 0

    def test_a_submission_leaves_the_window_after_its_length(self) -> None:
        clock = Clock()
        window = SubmissionWindow(per_address=1, total=1, window_seconds=3600, clock=clock)
        assert window.admit("198.51.100.1") == 0 and window.admit_forward() == 0
        clock.now += 3599
        assert window.admit("198.51.100.1") == 2
        assert window.admit_forward() == 2
        clock.now += 1
        assert window.admit("198.51.100.1") == 0 and window.admit_forward() == 0

    def test_a_refused_submission_does_not_push_the_window_out(self) -> None:
        clock = Clock()
        window = SubmissionWindow(per_address=1, total=1, window_seconds=60, clock=clock)
        window.admit("198.51.100.1")
        window.admit_forward()
        for _ in range(50):
            clock.now += 1
            window.admit("198.51.100.1")
            window.admit_forward()
        clock.now += 10
        assert window.admit("198.51.100.1") == 0 and window.admit_forward() == 0

    def test_what_it_remembers_is_bounded_whatever_arrives(self) -> None:
        window = SubmissionWindow(per_address=5, total=20, window_seconds=3600, clock=Clock(), max_tracked=300)
        waits = []
        for i in range(5000):
            waits.append(window.admit(f"203.0.113.{i}"))
            window.admit_forward()
        assert len(window._tried) == 300  # noqa: SLF001
        assert len(window._forwarded) == 20  # noqa: SLF001
        # Past that many sources in one window nobody is admitted, and each is told how long.
        assert waits[:300] == [0] * 300 and all(wait == 3601 for wait in waits[300:])

    def test_the_wait_is_until_the_bound_that_refused_has_room(self) -> None:
        clock = Clock()
        window = SubmissionWindow(per_address=1, total=2, window_seconds=100, clock=clock)
        window.admit("198.51.100.1")
        window.admit_forward()
        clock.now += 50
        window.admit("198.51.100.2")
        window.admit_forward()
        # Its own bound frees when its submission leaves the window, in 50 s.
        assert window.admit("198.51.100.1") == 51
        # A newcomer is read at once; forwarding waits until the oldest forwarded one leaves, also in 50 s.
        assert window.admit("198.51.100.3") == 0
        assert window.admit_forward() == 51


class TestScreen:
    def test_a_good_form_is_let_through(self) -> None:
        assert screen("application/x-www-form-urlencoded", body("zhang.san-1_x")) == (None, "zh-CN")

    def test_the_login_name_is_read_after_decoding_like_the_provider_reads_it(self) -> None:
        refusal, _locale = screen("application/x-www-form-urlencoded", b"username=%61dmin&password=x")
        assert refusal == Refusal(400, "name_reserved")
        assert screen("application/x-www-form-urlencoded", b"user%6eame=zhangsan&password=x")[0] is None
        assert screen("application/x-www-form-urlencoded", b"username=zhang+san&password=x")[0] == Refusal(
            400, "name_form"
        )

    def test_an_unknown_language_falls_back_to_chinese(self) -> None:
        assert screen("application/x-www-form-urlencoded", body("Admin", locale="fr"))[1] == "zh-CN"

    def test_the_refusal_page_wears_the_sign_in_pages_look_and_loads_nothing(self) -> None:
        import base64
        import hashlib
        import re

        page = applications.refusal_page(Refusal(400, "name_reserved"), "zh-CN")
        (style,) = re.findall(r"<style>(.*?)</style>", page.text)
        # The console's page colour, hairline, ink and small radius; no shadow, no image, no file.
        for value in ("#f9f9f9", "#e3e1de", "#201e1b", "#161512", "border-radius:2px", "width:400px"):
            assert value in style, value
        assert "url(" not in style and "shadow" not in style and "style=" not in page.text
        digest = base64.b64encode(hashlib.sha256(style.encode()).digest()).decode()
        policy = page.headers["Content-Security-Policy"]
        assert policy.startswith(f"default-src 'none'; style-src 'sha256-{digest}';")
        # Nothing is loaded: no file, no address, no handler in the markup.
        assert "src=" not in page.text and "href=" not in page.text and "http" not in page.text
        assert not re.search(r"\son[a-z]+=", page.text)

    def test_the_one_thing_that_runs_is_the_back_button_and_it_is_admitted_by_its_hash(self) -> None:
        import base64
        import hashlib
        import re

        for reason in ("too_often", "malformed", "name_form", "name_reserved"):
            page = applications.refusal_page(Refusal(400, reason, retry_after=90), "zh-CN")
            # One script, the same constant on every page: it goes back one page and reads nothing.
            (script,) = re.findall(r"<script>(.*?)</script>", page.text)
            assert script == applications._BACK_SCRIPT  # noqa: SLF001
            assert "history.back()" in script
            for reads in ("location", "cookie", "fetch", "XMLHttp", "innerHTML", "eval", "document.write"):
                assert reads not in script, reads
            digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
            policy = page.headers["Content-Security-Policy"]
            assert f"script-src 'sha256-{digest}'" in policy
            assert "unsafe" not in policy and policy.count("script-src") == 1
            # The button says what it does, in the page's language, and is a button, not a link.
            (button,) = re.findall(r'<button type="button" id="back">(.*?)</button>', page.text)
            assert button == "返回上一页"
        english = applications.refusal_page(Refusal(400, "name_form"), "en")
        assert '<button type="button" id="back">Back</button>' in english.text

    def test_too_often_says_how_long_to_wait(self) -> None:
        # Rounded up to whole minutes: "in about 21 minutes" is what a person plans by.
        for seconds, minutes in ((1, 1), (60, 1), (61, 2), (1250, 21), (3600, 60)):
            page = applications.refusal_page(Refusal(429, "too_often", retry_after=seconds), "zh-CN")
            assert f"请在约 {minutes} 分钟后再试" in page.text, seconds
            assert page.headers["Retry-After"] == str(seconds)
        english = applications.refusal_page(Refusal(429, "too_often", retry_after=1250), "en")
        assert "Try again in about 21 minutes" in english.text
        # Without a wait to name, the sentence names none.
        bare = applications.refusal_page(Refusal(429, "too_often"), "zh-CN")
        assert "申请过于频繁，请稍后再试。" in bare.text and "分钟" not in bare.text

    def test_every_reason_has_a_text_in_both_languages(self) -> None:
        for reason in ("too_often", "malformed", "name_form", "name_reserved"):
            for locale in ("zh-CN", "en"):
                page = applications.refusal_page(Refusal(400, reason), locale)
                assert page.text and applications._TEXTS[locale][reason] in page.text  # noqa: SLF001
