"""``GET /files/<ticket>``: downloads by one-time ticket (docs/cn/interfaces/api-auth.md section 7.3).

Tickets are minted with the backend half's own code (``coa_common.download_tickets.mint_download_ticket``) into
buckets that moto serves, so what is redeemed here is what the API hands out.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest
from botocore.exceptions import ClientError
from coa_common import download_tickets

from .conftest import DOWNLOAD_BUCKETS, World, WorldFactory
from .rawhttp import raw_request
from .test_api_auth import request_bytes

NS = "0b6f5c0e-1111-4222-8333-444455556666"
TURTLE = b"@prefix ex: <http://example.org/> .\nex:Order a ex:Class .\n"
ONTOLOGY_KEY = f"proposals/{NS}/p-1/latest/ontology.ttl"
EXPORT_KEY = f"{NS}/exports/e-1/metrics.osi.yaml"
FIXED = {
    "content-disposition": "attachment",
    "x-content-type-options": "nosniff",
    "content-security-policy": "sandbox; default-src 'none'",
    "cache-control": "no-store",
}


def mint(
    world: World, *, store: str = "ontology", key: str = ONTOLOGY_KEY, body: bytes = TURTLE, **options: Any
) -> str:
    """Put an object and mint a ticket for it with the backend half's code; returns the reference path."""
    bucket = DOWNLOAD_BUCKETS[store]
    world.s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType=options.pop("content_type", "text/turtle"))
    authz = options.pop("authz", None) or (
        download_tickets.proposal_authz(NS, "p-1") if store == "ontology" else download_tickets.osi_export_authz(NS)
    )
    return download_tickets.mint_download_ticket(
        world.s3,
        bucket=bucket,
        store=store,
        key=key,
        authz=authz,
        expires_in=options.pop("expires_in", 3600),
        **options,
    )


async def get(world: World, target: str, *headers: str, method: str = "GET") -> tuple[int, dict[str, str], bytes]:
    return await raw_request(world.port, request_bytes(method, target, *headers))


def claimed(world: World, store: str = "ontology") -> int:
    listing = world.s3.list_objects_v2(Bucket=DOWNLOAD_BUCKETS[store], Prefix="download-tickets/")
    return sum(
        1 for item in listing.get("Contents", []) if item["Key"].endswith(".used") and "self-test" not in item["Key"]
    )


async def test_a_ticket_is_redeemed_once_with_exactly_the_contracts_headers(iam_world: World) -> None:
    reference = mint(iam_world)
    assert reference.startswith("/files/ontology.")
    status, headers, body = await get(iam_world, reference, "Authorization: Bearer alice")
    assert (status, body) == (200, TURTLE)
    assert {name: headers[name] for name in FIXED} == FIXED
    assert headers["content-type"] == "text/turtle" and headers["content-length"] == str(len(TURTLE))
    assert "etag" not in headers and "last-modified" not in headers and "accept-ranges" not in headers
    # The authorizer was asked about the operation that handed the reference out.
    (event,) = iam_world.authorizer.events
    assert (event["httpMethod"], event["resource"]) == ("GET", "/namespaces/{namespaceId}/proposals/{proposalId}")
    assert event["pathParameters"] == {"namespaceId": NS, "proposalId": "p-1"}
    assert event["headers"] == {"Authorization": "Bearer alice"}

    # Replay: the ticket is spent, for its owner and for anybody else.
    for token in ("Bearer alice", "Bearer bob"):
        status, _, body = await get(iam_world, reference, f"Authorization: {token}")
        assert (status, json.loads(body)) == (410, {"message": "Download link expired or already used"})
    assert claimed(iam_world) == 1


async def test_a_ticket_is_redeemed_when_the_authorizer_answer_and_the_record_arrive_in_pieces(
    moto_aws: None, make_world: WorldFactory
) -> None:
    """/files/ reads in pieces too: the same authorizer client, and a stored record whose reads come back short."""

    class _ShortReads:
        def __init__(self, body: Any) -> None:
            self._body = body

        def read(self, amt: int | None = None) -> bytes:
            return self._body.read(amt=7 if amt is None else min(amt, 7))  # never more than seven bytes

        def close(self) -> None:
            self._body.close()

    class _Wrapped:
        def __init__(self, real: Any) -> None:
            self._real = real

        def __getattr__(self, name: str) -> Any:
            real = getattr(self._real, name)
            if name != "get_object":
                return real

            def get_object(**kwargs: Any) -> Any:
                response = real(**kwargs)
                if kwargs["Key"].endswith(".json"):
                    response["Body"] = _ShortReads(response["Body"])
                return response

            return get_object

    world = await make_world(iam=True, s3_wrap=_Wrapped)
    world.authorizer.pieces = (40, 40)
    reference = mint(world)
    status, _, body = await get(world, reference, "Authorization: Bearer alice")
    assert (status, body) == (200, TURTLE)


async def test_of_two_simultaneous_redemptions_exactly_one_gets_the_file(iam_world: World) -> None:
    for _ in range(5):
        reference = mint(iam_world)
        results = await asyncio.gather(*(get(iam_world, reference, "Authorization: Bearer alice") for _ in range(6)))
        statuses = sorted(status for status, _, _ in results)
        assert statuses == [200, 410, 410, 410, 410, 410]
        assert [body for status, _, body in results if status == 200] == [TURTLE]
    assert claimed(iam_world) == 5


async def test_a_metric_export_bound_to_a_user_is_that_users_only(iam_world: World) -> None:
    reference = mint(
        iam_world,
        store="metric",
        key=EXPORT_KEY,
        body=b"version: 1\n",
        content_type="application/x-yaml",
        subject="sub-alice",
    )
    status, _, body = await get(iam_world, reference, "Authorization: Bearer bob")  # allowed by the authorizer
    assert (status, json.loads(body)) == (403, {"message": "Forbidden"})
    assert claimed(iam_world, "metric") == 0  # ...and the ticket is intact for its owner
    status, headers, body = await get(iam_world, reference, "Authorization: Bearer alice")
    assert (status, body, headers["content-type"]) == (200, b"version: 1\n", "application/x-yaml")
    assert iam_world.authorizer.events[-1]["resource"] == "/namespaces/{namespaceId}/export-osi"


async def test_a_user_the_authorizer_refuses_cannot_redeem_or_burn_a_ticket(iam_world: World) -> None:
    reference = mint(iam_world)
    status, _, body = await get(iam_world, reference, "Authorization: Bearer mallory")
    assert (status, json.loads(body)) == (403, {"message": "Forbidden"})
    assert claimed(iam_world) == 0
    assert (await get(iam_world, reference, "Authorization: Bearer alice"))[0] == 200


@pytest.mark.parametrize("method", ["HEAD", "OPTIONS", "POST", "PUT", "DELETE", "PATCH"])
async def test_only_get_redeems_and_a_head_never_spends_a_ticket(iam_world: World, method: str) -> None:
    reference = mint(iam_world)
    status, headers, _ = await get(iam_world, reference, "Authorization: Bearer alice", method=method)
    assert status == 405 and headers["allow"] == "GET"
    assert iam_world.authorizer.events == [] and claimed(iam_world) == 0
    assert (await get(iam_world, reference, "Authorization: Bearer alice"))[0] == 200


@pytest.mark.parametrize(
    "authorization",
    [
        None,
        "Authorization: ",
        "Authorization: Bearer",
        "Authorization: Bearer ",
        "Authorization: Basic YWxpY2U6cHc=",
        "Authorization: bearer alice",
        "Authorization: alice",
        "Authorization: AWS4-HMAC-SHA256 Credential=x",
    ],
)
async def test_without_a_bearer_token_the_answer_is_401_and_nothing_is_read_or_claimed(
    iam_world: World, authorization: str | None
) -> None:
    reference = mint(iam_world)
    status, _, body = await get(iam_world, reference, *([authorization] if authorization else []))
    assert (status, json.loads(body)) == (401, {"message": "Unauthorized"})
    assert iam_world.authorizer.events == [] and claimed(iam_world) == 0


async def test_an_authorization_header_over_8192_bytes_is_431(iam_world: World) -> None:
    reference = mint(iam_world)
    status, _, body = await get(iam_world, reference, "Authorization: Bearer " + "a" * 8186)
    assert (status, json.loads(body)) == (431, {"message": "Request header too large"})
    assert iam_world.authorizer.events == [] and claimed(iam_world) == 0


@pytest.mark.parametrize(
    "mangle",
    [
        lambda ref: ref + "?download=1",
        lambda ref: ref + "?",
        lambda ref: ref + "/",
        lambda ref: ref + "/extra",
        lambda ref: ref + "x",
        lambda ref: ref[:-1],
        lambda ref: ref[:-1] + ("A" if ref[-1] != "A" else "B"),  # one character of the secret changed
        lambda ref: ref.replace("/files/ontology.", "/files/metric."),  # the other store
        lambda ref: ref.replace("/files/ontology.", "/files/Ontology."),
        lambda ref: ref.replace("/files/ontology.", "/files/coa-dev-ontology-artifacts."),  # a bucket name
        lambda ref: ref.replace("/files/ontology.", "/files/"),
        lambda ref: ref.replace(".", "%2E"),
        lambda ref: "/files/ontology." + "A" * 43,  # well-formed, never minted
        lambda ref: "/files/",
    ],
)
async def test_anything_that_is_not_exactly_a_minted_ticket_is_404(iam_world: World, mangle) -> None:
    reference = mint(iam_world)
    status, _, body = await get(iam_world, mangle(reference), "Authorization: Bearer alice")
    assert (status, json.loads(body)) == (404, {"message": "Not found"})
    assert iam_world.authorizer.events == [] and claimed(iam_world) == 0
    assert (await get(iam_world, reference, "Authorization: Bearer alice"))[0] == 200  # the real one still works


async def test_a_tampered_record_is_not_a_ticket(iam_world: World) -> None:
    """Whoever can write under the prefix still cannot point a ticket elsewhere (rule 8 of the contract)."""
    bucket = DOWNLOAD_BUCKETS["ontology"]
    other = "ffffffff-1111-4222-8333-444455556666"
    iam_world.s3.put_object(
        Bucket=bucket, Key=f"proposals/{other}/p-9/latest/ontology.ttl", Body=b"secret of another namespace"
    )
    reference = mint(iam_world)
    secret = reference.rsplit(".", 1)[1]
    key = download_tickets._record_key(secret)  # noqa: SLF001
    record = json.loads(iam_world.s3.get_object(Bucket=bucket, Key=key)["Body"].read())
    for change in (
        {"key": f"proposals/{other}/p-9/latest/ontology.ttl"},  # another namespace's object, own namespace's authz
        {"key": "download-tickets/whatever.json"},
        {"key": f"proposals/{NS}/p-1/latest/../../../../x.ttl"},
        {"authz": {"httpMethod": "GET", "resource": "/namespaces", "pathParameters": {}}},  # allowed to everyone
        {"authz": {"httpMethod": "GET", "resource": "/system-health", "pathParameters": {}}},
        {"exp": record["exp"] + 86400},
        {"store": "metric"},
        {"v": 2},
        {"extra": 1},
        # A valid key with something after it, a control character DEL, one member too many in authz.
        {"key": record["key"] + ".bak"},
        {"key": record["key"] + "/x"},
        {"key": record["key"].replace("/p-1/", "/p-1\x7f/")},
        {"authz": {**record["authz"], "extra": "1"}},
    ):
        iam_world.s3.put_object(Bucket=bucket, Key=key, Body=json.dumps({**record, **change}).encode())
        status, _, body = await get(iam_world, reference, "Authorization: Bearer alice")
        assert (status, json.loads(body)) == (404, {"message": "Not found"}), change
    assert iam_world.authorizer.events == [] and claimed(iam_world) == 0


async def test_a_key_with_a_control_character_is_not_a_ticket_in_any_store(iam_world: World) -> None:
    """DEL (U+007F) included: the metric store's key pattern would accept it in the export's segment."""
    bucket = DOWNLOAD_BUCKETS["metric"]
    reference = mint(iam_world, store="metric", key=EXPORT_KEY, body=b"v: 1\n", content_type="application/x-yaml")
    key = download_tickets._record_key(reference.rsplit(".", 1)[1])  # noqa: SLF001
    record = json.loads(iam_world.s3.get_object(Bucket=bucket, Key=key)["Body"].read())
    for character in ("\x7f", "\x1f", "\x00", "\n"):
        tampered = {**record, "key": EXPORT_KEY.replace("/exports/e-1/", f"/exports/e-1{character}/")}
        iam_world.s3.put_object(Bucket=bucket, Key=key, Body=json.dumps(tampered).encode())
        status, _, body = await get(iam_world, reference, "Authorization: Bearer alice")
        assert (status, json.loads(body)) == (404, {"message": "Not found"}), repr(character)
    assert iam_world.authorizer.events == [] and claimed(iam_world, "metric") == 0


async def test_an_expired_ticket_is_410_and_the_authorizer_is_not_asked(
    moto_aws: None, make_world: WorldFactory
) -> None:
    now = [1_795_000_000.0]
    world = await make_world(iam=True, clock=lambda: now[0])
    reference = mint(world, expires_in=900, now=int(now[0]))
    now[0] += 899
    assert (await get(world, mint(world, expires_in=900, now=int(now[0]) - 899), "Authorization: Bearer alice"))[
        0
    ] == 200
    now[0] += 1
    status, _, body = await get(world, reference, "Authorization: Bearer alice")
    assert (status, json.loads(body)) == (410, {"message": "Download link expired or already used"})
    assert len(world.authorizer.events) == 1 and claimed(world) == 1


async def test_range_requests_get_the_whole_object(iam_world: World) -> None:
    reference = mint(iam_world)
    status, headers, body = await get(
        iam_world, reference, "Authorization: Bearer alice", "Range: bytes=0-9", 'If-Range: "abc"'
    )
    assert (status, body) == (200, TURTLE)
    assert "content-range" not in headers and "accept-ranges" not in headers


@pytest.mark.parametrize(
    ("stored", "served"),
    [
        ("text/html", "application/octet-stream"),
        ("text/html; charset=utf-8", "application/octet-stream"),
        ("image/svg+xml", "application/octet-stream"),
        ("application/javascript", "application/octet-stream"),
        ("Text/Turtle; charset=UTF-8", "text/turtle"),
        ("application/json", "application/json"),
    ],
)
async def test_nothing_stored_on_the_object_decides_how_a_browser_treats_it(
    iam_world: World, stored: str, served: str
) -> None:
    """A namespace editor chooses the stored type of a proposal artifact; the entry's origin holds every token."""
    bucket = DOWNLOAD_BUCKETS["ontology"]
    page = b"<html><script>fetch('/api/namespaces')</script></html>"
    iam_world.s3.put_object(
        Bucket=bucket,
        Key=ONTOLOGY_KEY,
        Body=page,
        ContentType=stored,
        ContentDisposition='inline; filename="evil.html"',
        ContentEncoding="identity",
        CacheControl="public, max-age=31536000",
        Metadata={"note": "x"},
    )
    reference = download_tickets.mint_download_ticket(
        iam_world.s3,
        bucket=bucket,
        store="ontology",
        key=ONTOLOGY_KEY,
        authz=download_tickets.proposal_authz(NS, "p-1"),
        expires_in=600,
    )
    status, headers, body = await get(iam_world, reference, "Authorization: Bearer alice")
    assert (status, body) == (200, page)
    assert headers["content-type"] == served
    assert {name: headers[name] for name in FIXED} == FIXED
    assert "content-encoding" not in headers and not any(name.startswith("x-amz-") for name in headers)


async def test_an_object_that_disappeared_is_404_and_the_ticket_stays_spent(iam_world: World, caplog) -> None:
    reference = mint(iam_world)
    iam_world.s3.delete_object(Bucket=DOWNLOAD_BUCKETS["ontology"], Key=ONTOLOGY_KEY)
    status, _, body = await get(iam_world, reference, "Authorization: Bearer alice")
    assert (status, json.loads(body)) == (404, {"message": "Not found"})
    assert claimed(iam_world) == 1 and "download_object_missing" in caplog.text
    assert (await get(iam_world, reference, "Authorization: Bearer alice"))[0] == 410


class _Failing:
    """An S3 client whose named operation fails with a given error; everything else goes to the real one."""

    def __init__(self, real: Any, operation: str, code: str, *, when: Any = lambda **_: True) -> None:
        self._real, self._operation, self._code, self._when = real, operation, code, when
        self.armed = False

    def __getattr__(self, name: str) -> Any:
        real = getattr(self._real, name)
        if name != self._operation:
            return real

        def call(**kwargs: Any) -> Any:
            if self.armed and self._when(**kwargs):
                raise ClientError({"Error": {"Code": self._code, "Message": "x"}}, name)
            return real(**kwargs)

        return call


@pytest.mark.parametrize(
    ("operation", "code", "when"),
    [
        ("get_object", "AccessDenied", lambda **kw: kw["Key"].endswith(".json")),  # the record
        ("get_object", "SlowDown", lambda **kw: kw["Key"].endswith(".json")),
        ("put_object", "AccessDenied", lambda **kw: kw["Key"].endswith(".used")),  # the claim
        ("put_object", "InternalError", lambda **kw: kw["Key"].endswith(".used")),
        ("get_object", "AccessDenied", lambda **kw: kw["Key"].endswith(".ttl")),  # the object
    ],
)
async def test_a_storage_error_is_502_never_a_bad_ticket(
    moto_aws: None, make_world: WorldFactory, operation: str, code: str, when: Any, caplog
) -> None:
    failing: list[_Failing] = []

    def wrap(real: Any) -> Any:
        failing.append(_Failing(real, operation, code, when=when))
        return failing[0]

    world = await make_world(iam=True, s3_wrap=wrap)
    reference = mint(world)
    failing[0].armed = True
    status, _, body = await get(world, reference, "Authorization: Bearer alice")
    assert (status, json.loads(body)) == (502, {"message": "Bad gateway"})
    assert "download_storage_error" in caplog.text


class _IgnoresCondition:
    """A store that accepts ``If-None-Match`` and ignores it: every create-only write succeeds."""

    def __init__(self, real: Any, bucket: str) -> None:
        self._real, self._bucket = real, bucket

    def __getattr__(self, name: str) -> Any:
        real = getattr(self._real, name)
        if name != "put_object":
            return real

        def put(**kwargs: Any) -> Any:
            if kwargs["Bucket"] == self._bucket:
                kwargs.pop("IfNoneMatch", None)
            return real(**kwargs)

        return put


async def test_a_store_that_does_not_enforce_create_only_writes_serves_no_download(
    moto_aws: None, make_world: WorldFactory, caplog
) -> None:
    """Single use rests on the condition; without the self-test nothing at run time would notice."""
    world = await make_world(iam=True, s3_wrap=lambda real: _IgnoresCondition(real, DOWNLOAD_BUCKETS["ontology"]))
    assert "download_store_self_test_failed" in caplog.text
    reference = mint(world)
    status, _, body = await get(world, reference, "Authorization: Bearer alice")
    assert (status, json.loads(body)) == (503, {"message": "Downloads are not available"})
    assert world.authorizer.events == [] and claimed(world) == 0
    # The other store passed its own test and works.
    other = mint(world, store="metric", key=EXPORT_KEY, body=b"version: 1\n", content_type="application/x-yaml")
    assert (await get(world, other, "Authorization: Bearer alice"))[0] == 200


async def test_the_self_test_writes_only_under_the_ticket_prefix_and_is_run_per_bucket(iam_world: World) -> None:
    for bucket in DOWNLOAD_BUCKETS.values():
        keys = [item["Key"] for item in iam_world.s3.list_objects_v2(Bucket=bucket).get("Contents", [])]
        assert len(keys) == 1 and keys[0].startswith("download-tickets/self-test-") and keys[0].endswith(".used")


async def test_a_store_whose_bucket_is_not_registered_answers_503(moto_aws: None, make_world: WorldFactory) -> None:
    world = await make_world(iam=True, parameters={"/coa/dev/entry/download-bucket-metric": ""})
    reference = mint(world, store="metric", key=EXPORT_KEY, body=b"v: 1\n", content_type="application/x-yaml")
    status, _, body = await get(world, reference, "Authorization: Bearer alice")
    assert (status, json.loads(body)) == (503, {"message": "Downloads are not available"})
    assert (await get(world, mint(world), "Authorization: Bearer alice"))[0] == 200


async def test_the_authorizer_being_unavailable_is_a_500_and_the_ticket_is_not_spent(iam_world: World) -> None:
    reference = mint(iam_world)
    iam_world.authorizer.function_error = True
    status, _, body = await get(iam_world, reference, "Authorization: Bearer alice")
    assert (status, json.loads(body)) == (500, {"message": "Internal server error"})
    assert claimed(iam_world) == 0
    iam_world.authorizer.function_error = False
    assert (await get(iam_world, reference, "Authorization: Bearer alice"))[0] == 200


async def test_an_object_that_ends_short_is_not_ended_as_a_complete_download(
    moto_aws: None, make_world: WorldFactory, caplog
) -> None:
    """The head has gone out with the full length; if storage then delivers less, the connection is cut."""

    class _Short:
        def __init__(self, body: Any) -> None:
            self._body, self._given = body, False

        def read(self, amt: int | None = None) -> bytes:
            if self._given:
                return b""
            self._given = True
            return self._body.read(amt=10)

        def close(self) -> None:
            self._body.close()

    class _Wrapped:
        def __init__(self, real: Any) -> None:
            self._real = real

        def __getattr__(self, name: str) -> Any:
            real = getattr(self._real, name)
            if name != "get_object":
                return real

            def get_object(**kwargs: Any) -> Any:
                response = real(**kwargs)
                if not kwargs["Key"].endswith(".json"):
                    response["Body"] = _Short(response["Body"])
                return response

            return get_object

    world = await make_world(iam=True, s3_wrap=_Wrapped)
    reader, writer = await asyncio.open_connection("127.0.0.1", world.port)
    writer.write(f"GET {mint(world)} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer alice\r\n\r\n".encode())
    data = await asyncio.wait_for(reader.read(), timeout=5)  # keep-alive was asked for: only a cut ends this read
    writer.close()
    head, _, body = data.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200 ") and f"Content-Length: {len(TURTLE)}".encode() in head
    assert body == TURTLE[:10]
    assert "download_truncated" in caplog.text


async def test_a_large_download_arrives_whole(iam_world: World) -> None:
    big = bytes(range(256)) * 4096 * 5  # 5 MiB, larger than one chunk and than the socket buffers
    reference = mint(
        iam_world, body=big, content_type="application/json", key=f"proposals/{NS}/p-1/latest/matches.json"
    )
    status, headers, body = await get(iam_world, reference, "Authorization: Bearer alice")
    assert status == 200 and body == big and headers["content-length"] == str(len(big))


async def test_no_ticket_token_or_object_key_is_logged(iam_world: World, caplog, capsys) -> None:
    caplog.set_level(logging.DEBUG)
    reference = mint(iam_world)
    secret = reference.rsplit(".", 1)[1]
    await get(iam_world, reference, "Authorization: Bearer alice")
    await get(iam_world, reference, "Authorization: Bearer alice")  # 410
    await get(iam_world, reference + "x", "Authorization: Bearer alice-other-token")  # 404
    # Other spellings of the prefix are not routes (404), and the ticket in them is still unspent and valid:
    # it must not be written down either.
    unspent = mint(iam_world)
    for spelling in ("/FILES/", "/Files/", "/%66iles/", "/files./", "/files%20/"):
        status, _, _ = await get(iam_world, spelling + unspent.removeprefix("/files/"), "Authorization: Bearer alice")
        assert status in (400, 404), spelling
    captured = capsys.readouterr()
    # Everything the entry and its libraries logged. aiohttp.access is the test servers' own request log (the
    # fakes and the test harness); the entry disables that logger and writes its own access line.
    records = [record for record in caplog.records if record.name != "aiohttp.access"]
    assert any(record.name == "coa_entry.access" for record in records)
    haystack = (
        captured.out
        + captured.err
        + "".join(record.getMessage() + json.dumps(getattr(record, "fields", {}), default=str) for record in records)
    )
    assert "/files/<ticket>" in haystack
    assert haystack.count("/files/<ticket>") >= 7
    for secret_text in (
        unspent.rsplit(".", 1)[1],
        secret,
        secret[:20],
        "Bearer alice",
        "alice-other-token",
        ONTOLOGY_KEY,
        "alice@example.com",
    ):
        assert secret_text not in haystack


async def test_in_the_default_mode_the_files_prefix_serves_nothing(moto_aws: None, make_world: WorldFactory) -> None:
    world = await make_world(site={"index.html": b"<!doctype html><title>COA</title>"})
    status, _, body = await get(world, "/files/ontology." + "A" * 43, "Authorization: Bearer alice")
    assert status == 404 and b"<!doctype html>" not in body
