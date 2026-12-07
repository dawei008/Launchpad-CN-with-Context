# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""DynamoDB implementation of MetadataStoreClient.

One table, string keys ``PK``/``SK``, no secondary index::

    project      PK = PROJECT#<projectId>   SK = #META
    member       PK = PROJECT#<projectId>   SK = MEMBER#<userIdentifier>
    asset head   PK = PROJECT#<projectId>   SK = ASSET#<name>
    asset body   PK = ASSET#<assetId>       SK = #BODY

The head is keyed by name, so a duplicate name fails a condition in the same
transaction that writes the asset, and listing by name prefix is a base-table
query. The body holds the forms and is keyed by id; it also answers "which
project and name does this id belong to". Head and body are always written
and deleted in one transaction. Every read is strongly consistent.

See ``docs/cn/interfaces/metadata-store.md`` for the schema and the access
patterns.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import random
import secrets
import time
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.config import Config
from botocore.exceptions import ClientError

from .base import AssetResult, MetadataStoreClient, ProjectResult, SearchResult
from .exceptions import (
    AssetNameConflictError,
    AssetTooLargeError,
    InvalidPageTokenError,
    MetadataStoreError,
)

logger = logging.getLogger(__name__)

PK = "PK"
SK = "SK"
PROJECT_SK = "#META"
BODY_SK = "#BODY"
_PROJECT_PREFIX = "PROJECT#"
_ASSET_PK_PREFIX = "ASSET#"
_ASSET_SK_PREFIX = "ASSET#"
_MEMBER_SK_PREFIX = "MEMBER#"

#: Largest page ``search_assets`` returns; the limit DataZone ``Search`` has and
#: every caller already respects.
MAX_PAGE_SIZE = 50
#: Longest description stored; a longer one is cut.
MAX_DESCRIPTION_CHARS = 2048
#: DataZone's limits on an asset name and on search text, in characters. Kept
#: so that nothing stored here would be invalid in DataZone. A name of 256
#: characters is at most 1024 UTF-8 bytes; with the ``ASSET#`` prefix the sort
#: key limit below is the tighter bound for names of 4-byte characters.
MAX_NAME_CHARS = 256
MAX_SEARCH_TEXT_CHARS = 512
#: DynamoDB's limit on a sort key, in UTF-8 bytes.
_MAX_SORT_KEY_BYTES = 1024

#: Forms up to this many UTF-8 bytes are stored as a native list (readable in
#: the console); larger ones are stored zlib-compressed.
INLINE_FORMS_MAX_BYTES = 256_000
#: Largest stored (compressed) form payload. DynamoDB's item limit is 400 KB
#: (409,600 bytes); the rest is left for the name, the description (at most
#: 2048 characters) and attribute names. A larger payload is refused.
STORED_FORMS_MAX_BYTES = 350_000
#: Largest form payload before compression. Repetitive JSON can compress far
#: below the stored limit; this bounds what a reader has to hold in memory for
#: one asset.
RAW_FORMS_MAX_BYTES = 2_500_000
#: Uncompressed forms returned by one ``search_assets(include_forms=True)``
#: page. A page is cut short (with a token) once it holds this much, so the
#: memory of a listing does not grow with the width of the tables. DataZone's
#: equivalent ceiling is 50 forms of 300,000 characters, 15 MB.
PAGE_FORMS_MAX_BYTES = 16_000_000

_ENCODING_INLINE = "inline"
_ENCODING_ZLIB = "zlib"

_TOKEN_VERSION = 1
_WRITE_ATTEMPTS = 5
#: Assets deleted per transaction when a project is removed (two items each;
#: a transaction takes at most 100 actions).
_CASCADE_BATCH = 25
#: A transaction is limited to 4 MB of items. Whether DynamoDB counts the
#: items a Delete removes is not documented clearly, so a delete batch is
#: also kept under this many bytes of asset bodies.
_CASCADE_BATCH_BYTES = 3_000_000
#: Allowance per asset for everything in its two items except the forms.
_ASSET_OVERHEAD_BYTES = 16_000
_FORMS_ATTRIBUTES = ("formsEncoding", "forms", "formsZ", "formsBytes", "formsRawBytes")
_RETRY_CONFIG = Config(retries={"max_attempts": 10, "mode": "standard"})
_SERIALIZER = TypeSerializer()
_DESERIALIZER = TypeDeserializer()
_PREFIX_QUERY = "PK = :pk AND begins_with(SK, :prefix)"


def _wire(item: dict[str, Any]) -> dict[str, Any]:
    """Python values to DynamoDB's wire format."""
    return {key: _SERIALIZER.serialize(value) for key, value in item.items()}


def _plain(item: dict[str, Any]) -> dict[str, Any]:
    """DynamoDB's wire format to Python values."""
    return {key: _DESERIALIZER.deserialize(value) for key, value in item.items()}


def table_definition(table_name: str) -> dict[str, Any]:
    """``CreateTable`` arguments for the metadata table (tests and local tools).

    The deployed table is created by ``infra/lib/constructs/cn/metadata-table.ts``
    with the same keys.
    """
    return {
        "TableName": table_name,
        "KeySchema": [{"AttributeName": PK, "KeyType": "HASH"}, {"AttributeName": SK, "KeyType": "RANGE"}],
        "AttributeDefinitions": [
            {"AttributeName": PK, "AttributeType": "S"},
            {"AttributeName": SK, "AttributeType": "S"},
        ],
        "BillingMode": "PAY_PER_REQUEST",
    }


def _new_id() -> str:
    """A new project or asset id: 128 random bits as 32 hexadecimal characters."""
    return secrets.token_hex(16)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _project_pk(project_id: str) -> str:
    return f"{_PROJECT_PREFIX}{project_id}"


def _head_key(project_id: str, name: str) -> dict[str, str]:
    return {PK: _project_pk(project_id), SK: f"{_ASSET_SK_PREFIX}{name}"}


def _body_key(asset_id: str) -> dict[str, str]:
    return {PK: f"{_ASSET_PK_PREFIX}{asset_id}", SK: BODY_SK}


def _error_code(exc: ClientError) -> str:
    return str(exc.response.get("Error", {}).get("Code", ""))


def _truncate_description(description: str, name: str) -> str:
    if len(description) > MAX_DESCRIPTION_CHARS:
        logger.warning(
            "Truncating asset description from %d chars to %d for asset=%s",
            len(description),
            MAX_DESCRIPTION_CHARS,
            name,
        )
        return description[:MAX_DESCRIPTION_CHARS]
    return description


def _invalid_token_error() -> InvalidPageTokenError:
    """Build the error for a refused page token.

    Its cause is a ``ClientError`` with code ``ValidationException`` and status
    400: the shape the sources API recognises as "the caller's token was
    refused" and answers with HTTP 400 (``database_routes._is_search_validation_error``).
    """
    response: Any = {
        "Error": {"Code": "ValidationException", "Message": "Invalid pagination token"},
        "ResponseMetadata": {"HTTPStatusCode": 400},
    }
    cause = ClientError(response, "Query")
    error = InvalidPageTokenError("Failed to search assets: Invalid pagination token")
    error.__cause__ = cause
    return error


def encode_page_token(project_id: str, search_text: str, page_size: int, last_sort_key: str) -> str:
    """Opaque cursor: the sort key of the last returned head, bound to its listing.

    The listing is the project, the search text and the page size. The token
    is not signed: it grants nothing, because it is accepted only for the
    listing it names and its key must lie inside that listing's prefix.
    """
    payload = {"v": _TOKEN_VERSION, "p": project_id, "t": search_text, "n": page_size, "k": last_sort_key}
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_page_token(token: str, project_id: str, search_text: str, page_size: int) -> str:
    """Return the sort key to resume after, or raise ``InvalidPageTokenError``.

    A token is accepted only if it has exactly the shape this store mints, for
    the same project, search text and page size, and its key is a possible
    sort key inside the listing's prefix. A token can therefore never move a
    query outside what the caller is already reading.
    """
    payload: Any = None
    try:
        padded = token + "=" * (-len(token) % 4)
        payload = json.loads(base64.b64decode(padded, altchars=b"-_", validate=True).decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeError):
        # Raised below, outside the handler, so that the error's cause stays
        # the ValidationException the caller looks for.
        payload = None
    if (
        not isinstance(payload, dict)
        or set(payload) != {"v", "p", "t", "n", "k"}
        # ``type(...) is int``: JSON ``true`` equals 1 in Python and must not pass.
        or type(payload["v"]) is not int
        or payload["v"] != _TOKEN_VERSION
        or payload["p"] != project_id
        or payload["t"] != search_text
        or type(payload["n"]) is not int
        or payload["n"] != page_size
        or not isinstance(payload["k"], str)
        or not payload["k"].startswith(f"{_ASSET_SK_PREFIX}{search_text}")
        or len(payload["k"].encode("utf-8")) > _MAX_SORT_KEY_BYTES
    ):
        raise _invalid_token_error()
    return str(payload["k"])


#: How a member of a caller's form (``formsInput``) is named in the stored form
#: that readers get back (``formsOutput``).
_STORED_FORM_MEMBERS = (("formName", "formName"), ("typeIdentifier", "typeName"), ("content", "content"))


def _stored_forms(forms_input: list[dict[str, str]] | None) -> list[dict[str, str]]:
    """Convert the forms a caller writes into the forms a reader gets back."""
    stored: list[dict[str, str]] = []
    for written in forms_input or ():
        form: dict[str, str] = {}
        for written_member, stored_member in _STORED_FORM_MEMBERS:
            form[stored_member] = str(written.get(written_member, ""))
        stored.append(form)
    return stored


def encode_forms(forms: list[dict[str, str]], asset_name: str) -> dict[str, Any]:
    """Body attributes that hold ``forms``; raises ``AssetTooLargeError`` past the limit.

    Small forms are stored as they are. Larger ones are compressed. A payload
    that is still too large for one item is refused as a whole.
    """
    inline_bytes = sum(len(value.encode("utf-8")) + len(key) for form in forms for key, value in form.items())
    if inline_bytes <= INLINE_FORMS_MAX_BYTES:
        return {
            "formsEncoding": _ENCODING_INLINE,
            "forms": forms,
            "formsBytes": inline_bytes,
            "formsRawBytes": inline_bytes,
        }
    raw = json.dumps(forms, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > RAW_FORMS_MAX_BYTES:
        raise AssetTooLargeError(
            f"Asset {asset_name!r} is too large to store: its forms are {len(raw)} bytes "
            f"and the limit is {RAW_FORMS_MAX_BYTES} bytes before compression. "
            "Reduce the table's column metadata (for example long descriptions or sample values).",
            stored_bytes=len(raw),
            limit_bytes=RAW_FORMS_MAX_BYTES,
            raw_bytes=len(raw),
            measure="before compression",
        )
    blob = zlib.compress(raw, 9)
    if len(blob) > STORED_FORMS_MAX_BYTES:
        raise AssetTooLargeError(
            f"Asset {asset_name!r} is too large to store: its forms are {len(raw)} bytes "
            f"({len(blob)} compressed) and the limit is {STORED_FORMS_MAX_BYTES} compressed bytes. "
            "Reduce the table's column metadata (for example long descriptions or sample values).",
            stored_bytes=len(blob),
            limit_bytes=STORED_FORMS_MAX_BYTES,
            raw_bytes=len(raw),
            measure="after compression",
        )
    return {"formsEncoding": _ENCODING_ZLIB, "formsZ": blob, "formsBytes": len(blob), "formsRawBytes": len(raw)}


def decode_forms(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Inverse of :func:`encode_forms`."""
    if body.get("formsEncoding") == _ENCODING_ZLIB:
        blob = body["formsZ"]
        data = bytes(blob.value) if hasattr(blob, "value") else bytes(blob)
        return list(json.loads(zlib.decompress(data).decode("utf-8")))
    return [dict(form) for form in body.get("forms", [])]


@contextmanager
def _wrapped(action: str) -> Iterator[None]:
    """Turn any failure into ``MetadataStoreError``, keeping the cause."""
    try:
        yield
    except MetadataStoreError:
        raise
    except Exception as exc:
        raise MetadataStoreError(f"Failed to {action}: {exc}") from exc


class DynamoDBMetadataStore(MetadataStoreClient):
    """MetadataStoreClient backed by one DynamoDB table.

    Authorization is IAM on the table; there is no role to assume and no
    project membership to register.

    One instance may be shared by threads (the scan writer and the bulk-review
    loader do that): it holds only a low-level boto3 client, which is
    thread-safe, and no per-call state.

    Args:
        table_name: Name of the metadata table.
        region_name: AWS region. Defaults to the SDK default chain.
    """

    def __init__(self, table_name: str, region_name: str | None = None) -> None:
        """Bind to the table. No request is made until the first operation."""
        if not table_name:
            raise MetadataStoreError("DynamoDB metadata store: table name is not configured")
        self._table_name = table_name
        # A client, not a resource: boto3 resources must not be shared across threads.
        self._client = boto3.client("dynamodb", region_name=region_name, config=_RETRY_CONFIG)

    # ------------------------------------------------------------------
    # Low-level helpers
    # ------------------------------------------------------------------

    def _get(self, key: dict[str, str], **kwargs: Any) -> dict[str, Any] | None:
        response = self._client.get_item(TableName=self._table_name, Key=_wire(key), ConsistentRead=True, **kwargs)
        item = response.get("Item")
        return _plain(item) if item else None

    def _query_prefix(self, project_id: str, sort_key_prefix: str, **kwargs: Any) -> dict[str, Any]:
        """Strongly consistent query of one project's items whose sort key has a prefix."""
        return dict(
            self._client.query(
                TableName=self._table_name,
                KeyConditionExpression=_PREFIX_QUERY,
                ExpressionAttributeValues=_wire({":pk": _project_pk(project_id), ":prefix": sort_key_prefix}),
                ConsistentRead=True,
                **kwargs,
            )
        )

    def _transact(self, actions: list[dict[str, Any]]) -> list[str] | None:
        """Run a write transaction. ``None`` on success, else one reason code per action."""
        try:
            self._client.transact_write_items(TransactItems=actions)
        except ClientError as exc:
            if _error_code(exc) != "TransactionCanceledException":
                raise
            reasons = exc.response.get("CancellationReasons") or []
            return [str(reason.get("Code") or "None") for reason in reasons] or ["Unknown"]
        return None

    @staticmethod
    def _backoff(attempt: int) -> None:
        time.sleep(min(0.05 * (2**attempt), 0.5) + random.uniform(0.0, 0.05))

    def _put(self, item: dict[str, Any], condition: str | None = None, **kwargs: Any) -> dict[str, Any]:
        put: dict[str, Any] = {"TableName": self._table_name, "Item": _wire(item), **kwargs}
        if condition:
            put["ConditionExpression"] = condition
        return {"Put": put}

    def _delete(self, key: dict[str, str], condition: str | None = None, **kwargs: Any) -> dict[str, Any]:
        delete: dict[str, Any] = {"TableName": self._table_name, "Key": _wire(key), **kwargs}
        if condition:
            delete["ConditionExpression"] = condition
        return {"Delete": delete}

    def _active_project(self, project_id: str) -> dict[str, Any]:
        """The project item, or raise when it does not exist or is being deleted."""
        project = self._get({PK: _project_pk(project_id), SK: PROJECT_SK}) if project_id else None
        if project is None:
            raise MetadataStoreError(f"Project {project_id!r} not found")
        if project.get("deletingAt"):
            raise MetadataStoreError(f"Project {project_id!r} is being deleted")
        return project

    # ------------------------------------------------------------------
    # Projects
    # ------------------------------------------------------------------

    def create_project(self, *, name: str, description: str = "") -> ProjectResult:
        """Write the project row for a new namespace and return its id.

        The id is 32 random hexadecimal characters; it is what the namespace
        row keeps as ``dataZoneProjectId``.

        Raises:
            MetadataStoreError: If the write fails.
        """
        project_id = _new_id()
        item = {
            PK: _project_pk(project_id),
            SK: PROJECT_SK,
            "entity": "PROJECT",
            "projectId": project_id,
            "name": name,
            "description": description,
            "createdAt": _now(),
        }
        with _wrapped("create project"):
            self._client.put_item(
                TableName=self._table_name, Item=_wire(item), ConditionExpression="attribute_not_exists(PK)"
            )
        return ProjectResult(project_id=project_id, name=name)

    def _mark_deleting(self, project_id: str) -> tuple[bool, bool]:
        """Flag the project so no new asset or member is accepted.

        Returns ``(exists, newly_flagged)``: whether the project exists, and
        whether this call set the flag (False if a delete was already under way).
        """
        try:
            response = self._client.update_item(
                TableName=self._table_name,
                Key=_wire({PK: _project_pk(project_id), SK: PROJECT_SK}),
                UpdateExpression="SET deletingAt = if_not_exists(deletingAt, :now)",
                ConditionExpression="attribute_exists(PK)",
                ExpressionAttributeValues=_wire({":now": _now()}),
                ReturnValues="ALL_OLD",
            )
        except ClientError as exc:
            if _error_code(exc) == "ConditionalCheckFailedException":
                return False, False
            raise
        return True, "deletingAt" not in response.get("Attributes", {})

    def _first_asset_heads(self, project_id: str, limit: int) -> list[dict[str, Any]]:
        response = self._query_prefix(
            project_id, _ASSET_SK_PREFIX, ProjectionExpression="SK, assetId, formsBytes", Limit=limit
        )
        return [_plain(item) for item in response.get("Items", [])]

    def _delete_members(self, project_id: str) -> None:
        kwargs: dict[str, Any] = {"ProjectionExpression": "PK, SK"}
        while True:
            response = self._query_prefix(project_id, _MEMBER_SK_PREFIX, **kwargs)
            for item in response.get("Items", []):
                self._client.delete_item(TableName=self._table_name, Key={PK: item[PK], SK: item[SK]})
            if not response.get("LastEvaluatedKey"):
                return
            kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]

    def _delete_all_assets(self, project_id: str) -> int:
        """Delete every asset of the project, head and body together. Returns the count."""
        deleted = 0
        while True:
            heads = self._first_asset_heads(project_id, _CASCADE_BATCH)
            if not heads:
                return deleted
            # Cut the batch by the stored size of its bodies; a head written
            # without a size is assumed to have the largest body.
            batch: list[dict[str, Any]] = []
            batch_bytes = 0
            for head in heads:
                size = int(head.get("formsBytes", STORED_FORMS_MAX_BYTES)) + _ASSET_OVERHEAD_BYTES
                if batch and batch_bytes + size > _CASCADE_BATCH_BYTES:
                    break
                batch.append(head)
                batch_bytes += size
            heads = batch
            actions: list[dict[str, Any]] = []
            for head in heads:
                actions.append(self._delete({PK: _project_pk(project_id), SK: head[SK]}))
                if head.get("assetId"):
                    actions.append(self._delete(_body_key(str(head["assetId"]))))
            reasons: list[str] | None = None
            for attempt in range(_WRITE_ATTEMPTS):
                reasons = self._transact(actions)
                if reasons is None:
                    break
                # Unconditional deletes are cancelled only by a concurrent
                # write to one of the items; wait for it and try again.
                self._backoff(attempt)
            else:
                raise MetadataStoreError(f"Could not delete assets of project {project_id!r}: {reasons}")
            deleted += len(heads)

    def _delete_project_item(self, project_id: str) -> None:
        self._client.delete_item(TableName=self._table_name, Key=_wire({PK: _project_pk(project_id), SK: PROJECT_SK}))

    def delete_project(self, *, project_id: str) -> None:
        """Delete a project that owns no assets (rollback of a half-created namespace).

        A project that does not exist is success. A project that still owns
        assets is refused, as DataZone refuses it without ``skipDeletionCheck``.

        Raises:
            MetadataStoreError: If the project owns assets or a request fails.
        """
        with _wrapped("delete project"):
            exists, newly_flagged = self._mark_deleting(project_id)
            if not exists:
                return
            if self._first_asset_heads(project_id, 1):
                # Leave the flag alone if a cascade delete had already set it.
                if newly_flagged:
                    self._client.update_item(
                        TableName=self._table_name,
                        Key=_wire({PK: _project_pk(project_id), SK: PROJECT_SK}),
                        UpdateExpression="REMOVE deletingAt",
                    )
                raise MetadataStoreError(
                    f"Failed to delete project: project {project_id!r} still owns assets (a dependency exists)"
                )
            self._delete_members(project_id)
            self._delete_project_item(project_id)

    def delete_project_cascade(self, *, project_id: str) -> None:
        """Delete the project with all its assets and members; safe to repeat.

        Order: flag the project (new assets are refused from here on), delete
        assets, delete members, look for assets once more (a create that read
        the project just before the flag may have landed meanwhile), delete
        the project item last. Interrupted anywhere, a repeat finishes the job;
        a project that is already gone is success.

        Raises:
            MetadataStoreError: If a request fails; call again to resume.
        """
        with _wrapped("delete project"):
            existed, _ = self._mark_deleting(project_id)
            removed = self._delete_all_assets(project_id)
            self._delete_members(project_id)
            removed += self._delete_all_assets(project_id)
            if existed:
                self._delete_project_item(project_id)
            logger.info("Deleted project %s (existed=%s, assets_removed=%d)", project_id, existed, removed)

    def create_project_membership(
        self, *, project_id: str, user_identifier: str, designation: str = "PROJECT_CONTRIBUTOR"
    ) -> None:
        """Record a member. Repeating it is success; access itself is governed by IAM.

        Raises:
            MetadataStoreError: If the project does not exist or the write fails.
        """
        with _wrapped("create project membership"):
            self._active_project(project_id)
            member = {
                PK: _project_pk(project_id),
                SK: f"{_MEMBER_SK_PREFIX}{user_identifier}",
                "entity": "MEMBER",
                "projectId": project_id,
                "userIdentifier": user_identifier,
                "designation": designation,
                "createdAt": _now(),
            }
            self._client.put_item(TableName=self._table_name, Item=_wire(member))

    # ------------------------------------------------------------------
    # Assets
    # ------------------------------------------------------------------

    def create_asset(
        self,
        *,
        project_id: str,
        name: str,
        type_identifier: str,
        description: str = "",
        forms_input: list[dict[str, str]] | None = None,
    ) -> AssetResult:
        """Create an asset; its name must be new in the project.

        Raises:
            AssetNameConflictError: If the project already has an asset of that name.
            AssetTooLargeError: If the forms do not fit in one item even compressed.
            MetadataStoreError: If the project does not exist or the write fails.
        """
        if not name or len(name) > MAX_NAME_CHARS or len(f"{_ASSET_SK_PREFIX}{name}".encode()) > _MAX_SORT_KEY_BYTES:
            raise MetadataStoreError(
                f"Failed to create asset: name must be 1 to {MAX_NAME_CHARS} characters "
                f"and at most {_MAX_SORT_KEY_BYTES - len(_ASSET_SK_PREFIX)} UTF-8 bytes"
            )
        asset_id = _new_id()
        now = _now()
        common = {
            "assetId": asset_id,
            "name": name,
            "projectId": project_id,
            "typeIdentifier": type_identifier,
            "revision": 1,
            "createdAt": now,
            "updatedAt": now,
        }
        encoded = encode_forms(_stored_forms(forms_input), name)
        head = {
            **_head_key(project_id, name),
            "entity": "ASSET",
            **common,
            "formsBytes": encoded["formsBytes"],
            "formsRawBytes": encoded["formsRawBytes"],
        }
        body = {
            **_body_key(asset_id),
            "entity": "ASSET_BODY",
            **common,
            "description": _truncate_description(description, name),
            **encoded,
        }
        with _wrapped("create asset"):
            self._active_project(project_id)
            reasons: list[str] | None = None
            for attempt in range(_WRITE_ATTEMPTS):
                reasons = self._transact(
                    [
                        self._put(head, "attribute_not_exists(PK)"),
                        self._put(body, "attribute_not_exists(PK)"),
                    ]
                )
                if reasons is None:
                    self._undo_if_project_went_away(project_id, name, asset_id)
                    return AssetResult(asset_id=asset_id, name=name, project_id=project_id)
                if "ConditionalCheckFailed" in reasons:
                    raise AssetNameConflictError(
                        f"Failed to create asset: an asset named {name!r} already exists in project {project_id!r}"
                    )
                self._backoff(attempt)
            raise MetadataStoreError(f"Failed to create asset: transaction cancelled ({reasons})")

    def _undo_if_project_went_away(self, project_id: str, name: str, asset_id: str) -> None:
        """Remove a just-created asset if its project was deleted meanwhile.

        The project is checked by a read before the write, not inside the
        transaction (parallel creates would cancel each other on the shared
        project item). A teardown can therefore begin between the check and
        the write. Reading the project again after the write closes that gap:

        * if the write landed before the teardown flagged the project, the
          teardown's sweeps, which run after the flag, remove the asset;
        * if it landed after, this read sees the flag (or no project) and the
          asset is removed here.

        Raises:
            MetadataStoreError: Always, when the asset had to be removed.
        """
        project = self._get({PK: _project_pk(project_id), SK: PROJECT_SK})
        if project is not None and not project.get("deletingAt"):
            return
        for attempt in range(_WRITE_ATTEMPTS):
            reasons = self._transact(
                [
                    self._delete(
                        _head_key(project_id, name),
                        "attribute_not_exists(PK) OR assetId = :id",
                        ExpressionAttributeValues=_wire({":id": asset_id}),
                    ),
                    self._delete(_body_key(asset_id)),
                ]
            )
            if reasons is None:
                break
            self._backoff(attempt)
        raise MetadataStoreError(
            f"Failed to create asset: project {project_id!r} was deleted while the asset was written"
        )

    def create_asset_revision(
        self,
        *,
        asset_id: str,
        name: str,
        description: str = "",
        forms_input: list[dict[str, str]] | None = None,
    ) -> AssetResult:
        """Replace the asset's forms (and description) in one atomic write.

        ``name`` must be the asset's current name: renaming is not supported.
        An empty ``description`` or ``forms_input`` keeps the stored value
        (no caller relies on either; DataZone's behaviour for an omitted
        value is not established).

        Raises:
            AssetTooLargeError: If the forms do not fit in one item even compressed.
            MetadataStoreError: If the asset does not exist, the name differs or the write fails.
        """
        with _wrapped("create asset revision"):
            reasons: list[str] | None = None
            for attempt in range(_WRITE_ATTEMPTS):
                body = self._get(_body_key(asset_id)) if asset_id else None
                if body is None:
                    raise MetadataStoreError(f"Failed to create asset revision: asset {asset_id!r} not found")
                if name != body["name"]:
                    raise MetadataStoreError(
                        "Failed to create asset revision: renaming an asset is not supported "
                        f"(asset {asset_id!r} is named {body['name']!r})"
                    )
                project_id = str(body["projectId"])
                revision = int(body["revision"])
                now = _now()
                new_body = {key: value for key, value in body.items() if key not in _FORMS_ATTRIBUTES}
                new_body.update(revision=revision + 1, updatedAt=now)
                if description:
                    new_body["description"] = _truncate_description(description, name)
                if forms_input:
                    new_body.update(encode_forms(_stored_forms(forms_input), name))
                else:
                    new_body.update({key: body[key] for key in _FORMS_ATTRIBUTES if key in body})
                forms_bytes = int(new_body.get("formsBytes", STORED_FORMS_MAX_BYTES))
                raw_bytes = int(new_body.get("formsRawBytes", RAW_FORMS_MAX_BYTES))
                reasons = self._transact(
                    [
                        {
                            "Update": {
                                "TableName": self._table_name,
                                "Key": _wire(_head_key(project_id, name)),
                                "UpdateExpression": (
                                    "SET #rev = :next, updatedAt = :now, formsBytes = :size, formsRawBytes = :raw"
                                ),
                                "ConditionExpression": "assetId = :id",
                                "ExpressionAttributeNames": {"#rev": "revision"},
                                "ExpressionAttributeValues": _wire(
                                    {
                                        ":next": revision + 1,
                                        ":now": now,
                                        ":id": asset_id,
                                        ":size": forms_bytes,
                                        ":raw": raw_bytes,
                                    }
                                ),
                            }
                        },
                        self._put(
                            new_body,
                            "#rev = :current",
                            ExpressionAttributeNames={"#rev": "revision"},
                            ExpressionAttributeValues=_wire({":current": revision}),
                        ),
                    ]
                )
                if reasons is None:
                    return AssetResult(asset_id=asset_id, name=name, project_id=project_id)
                # Another writer revised or deleted the asset in between: read again.
                self._backoff(attempt)
            raise MetadataStoreError(f"Failed to create asset revision: concurrent modification ({reasons})")

    def delete_asset(self, *, asset_id: str) -> None:
        """Delete an asset. Deleting one that does not exist is success.

        Raises:
            MetadataStoreError: If a request fails.
        """
        with _wrapped("delete asset"):
            reasons: list[str] | None = None
            for attempt in range(_WRITE_ATTEMPTS):
                body = (
                    self._get(
                        _body_key(asset_id),
                        ProjectionExpression="projectId, #n",
                        ExpressionAttributeNames={"#n": "name"},
                    )
                    if asset_id
                    else None
                )
                if body is None:
                    return
                reasons = self._transact(
                    [
                        # The condition keeps a same-named asset created after
                        # this one was removed out of harm's way.
                        self._delete(
                            _head_key(str(body["projectId"]), str(body["name"])),
                            "attribute_not_exists(PK) OR assetId = :id",
                            ExpressionAttributeValues=_wire({":id": asset_id}),
                        ),
                        self._delete(_body_key(asset_id)),
                    ]
                )
                if reasons is None:
                    return
                if reasons[:1] == ["ConditionalCheckFailed"]:
                    # The name now belongs to another asset; only the body is ours.
                    self._client.delete_item(TableName=self._table_name, Key=_wire(_body_key(asset_id)))
                    return
                self._backoff(attempt)
            raise MetadataStoreError(f"Failed to delete asset: transaction cancelled ({reasons})")

    def get_asset_forms(self, *, asset_id: str) -> dict[str, Any]:
        """Return the asset with its forms, in the shape of DataZone's ``GetAsset``.

        Keys: ``id``, ``name``, ``owningProjectId``, ``typeIdentifier``,
        ``description``, ``revision`` (string) and ``formsOutput`` (list of
        ``{"formName", "typeName", "content"}``).

        Raises:
            MetadataStoreError: If the asset does not exist or the read fails.
        """
        with _wrapped("get asset forms"):
            body = self._get(_body_key(asset_id)) if asset_id else None
            if body is None:
                raise MetadataStoreError(f"Failed to get asset forms: asset {asset_id!r} not found")
            return {
                "id": str(body["assetId"]),
                "name": str(body["name"]),
                "owningProjectId": str(body["projectId"]),
                "typeIdentifier": str(body.get("typeIdentifier", "")),
                "description": str(body.get("description", "")),
                "revision": str(int(body["revision"])),
                "formsOutput": decode_forms(body),
            }

    def _bodies(self, asset_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Strongly consistent batch read of asset bodies, keyed by asset id."""
        bodies: dict[str, dict[str, Any]] = {}
        pending: list[dict[str, Any]] = [_wire(_body_key(asset_id)) for asset_id in asset_ids]
        attempt = 0
        while pending:
            batch, pending = pending[:100], pending[100:]
            response = self._client.batch_get_item(
                RequestItems={self._table_name: {"Keys": batch, "ConsistentRead": True}}
            )
            for item in response.get("Responses", {}).get(self._table_name, []):
                body = _plain(item)
                bodies[str(body["assetId"])] = body
            unprocessed = response.get("UnprocessedKeys", {}).get(self._table_name, {}).get("Keys", [])
            if unprocessed:
                # A response is capped at 16 MB; the rest comes back as unprocessed.
                if len(unprocessed) == len(batch):
                    attempt += 1
                    if attempt >= _WRITE_ATTEMPTS:
                        raise MetadataStoreError("Failed to search assets: asset bodies could not be read")
                    self._backoff(attempt)
                else:
                    attempt = 0
                pending = [*unprocessed, *pending]
        return bodies

    def search_assets(
        self,
        *,
        project_id: str,
        search_text: str,
        max_results: int = MAX_PAGE_SIZE,
        next_token: str | None = None,
        include_forms: bool = False,
        search_in_attributes: list[str] | None = None,  # accepted and ignored: only names are searchable
    ) -> SearchResult:
        """List the project's assets whose name starts with ``search_text``, in name order.

        This is a prefix match on the name, not a full-text search:
        ``search_in_attributes`` is accepted and ignored. ``max_results`` must
        be 1 to 50 and ``search_text`` at most 512 characters, as in DataZone.
        A ``next_token`` is returned only when another asset follows, and is
        valid only for the same project, search text and ``max_results``.

        With ``include_forms`` a page can hold fewer than ``max_results``
        assets: it is cut once its forms reach ``PAGE_FORMS_MAX_BYTES``, and
        the token continues from there.

        Raises:
            InvalidPageTokenError: If ``next_token`` is not a token of this
                listing. Its ``__cause__`` is a ``ClientError`` with code
                ``ValidationException`` and status 400.
            MetadataStoreError: If a request fails.
        """
        if not 1 <= max_results <= MAX_PAGE_SIZE:
            raise MetadataStoreError(f"Failed to search assets: max_results must be between 1 and {MAX_PAGE_SIZE}")
        if len(search_text) > MAX_SEARCH_TEXT_CHARS:
            raise MetadataStoreError(
                f"Failed to search assets: search_text must be at most {MAX_SEARCH_TEXT_CHARS} characters"
            )
        limit = max_results
        prefix = f"{_ASSET_SK_PREFIX}{search_text}"
        kwargs: dict[str, Any] = {
            "ProjectionExpression": "SK, assetId, #n, projectId, formsRawBytes",
            "ExpressionAttributeNames": {"#n": "name"},
            # One more than the page, so a token is handed out only if a next row exists.
            "Limit": limit + 1,
        }
        if next_token is not None:
            kwargs["ExclusiveStartKey"] = _wire(
                {PK: _project_pk(project_id), SK: decode_page_token(next_token, project_id, search_text, limit)}
            )
        try:
            response = self._query_prefix(project_id, prefix, **kwargs)
        except ClientError as exc:
            if next_token is not None and _error_code(exc) == "ValidationException":
                raise InvalidPageTokenError(f"Failed to search assets: {exc}") from exc
            raise MetadataStoreError(f"Failed to search assets: {exc}") from exc
        except Exception as exc:
            raise MetadataStoreError(f"Failed to search assets: {exc}") from exc

        read = [_plain(item) for item in response.get("Items", [])]
        heads = read[:limit]
        if include_forms:
            # Cut the page once its forms reach the memory budget (always at
            # least one asset). A head without a recorded size counts as the largest.
            total = 0
            for count, head in enumerate(heads):
                total += int(head.get("formsRawBytes", RAW_FORMS_MAX_BYTES))
                if count and total > PAGE_FORMS_MAX_BYTES:
                    heads = heads[:count]
                    break
        token: str | None = None
        if len(heads) < len(read):
            token = encode_page_token(project_id, search_text, limit, str(heads[-1][SK]))
        elif response.get("LastEvaluatedKey"):
            token = encode_page_token(project_id, search_text, limit, str(_plain(response["LastEvaluatedKey"])[SK]))

        bodies: dict[str, dict[str, Any]] = {}
        if include_forms and heads:
            with _wrapped("search assets"):
                bodies = self._bodies([str(head["assetId"]) for head in heads])

        items: list[AssetResult] = []
        for head in heads:
            asset_id = str(head["assetId"])
            forms_output: list[dict[str, Any]] | None = None
            if include_forms:
                body = bodies.get(asset_id)
                if body is None:
                    # Deleted between the two reads: it is no longer part of the listing.
                    continue
                with _wrapped("search assets"):
                    forms_output = decode_forms(body)
            items.append(
                AssetResult(
                    asset_id=asset_id,
                    name=str(head["name"]),
                    project_id=str(head.get("projectId", project_id)),
                    forms_output=forms_output,
                )
            )
        return SearchResult(items=items, next_token=token)

    def find_asset_by_name(self, *, project_id: str, name: str, max_pages: int = 20) -> AssetResult | None:
        """Return the asset with exactly this name, or ``None``: one consistent key lookup.

        Raises:
            MetadataStoreError: If the read fails.
        """
        with _wrapped("find asset by name"):
            head = self._get(_head_key(project_id, name)) if project_id and name else None
        if head is None:
            return None
        return AssetResult(asset_id=str(head["assetId"]), name=str(head["name"]), project_id=project_id)
