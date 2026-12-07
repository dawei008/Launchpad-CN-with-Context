"""Reading an AWS listing page by page.

A listing answers with a next-page token until its last page. The loop that follows the
token must not take the answer's word for it: a token that is not text, the token that
was just sent coming back, or a listing that never ends would keep it asking for ever.
A ``MagicMock`` handed to such a loop as its client is the worst case — every answer of a
mock is another, truthy, mock — and the loop runs until the host freezes.

``pages`` is that loop for every listing in the backend, written once.
"""

from collections.abc import Callable, Iterator, Mapping
from typing import Any

from app.core.errors import AppError

# No listing the backend reads comes near this: at the smallest page it asks for (20
# items) it is 200,000 items, at S3's 1,000 keys a page ten million.
MAX_PAGES = 10_000

# S3 ListObjectsV2 (``pages(s3.list_objects_v2, request, **S3_LIST)``).
S3_LIST: dict[str, Any] = {
    "send": "ContinuationToken", "read": "NextContinuationToken", "more": "IsTruncated",
}


def _refused(call: Any, reason: str, **detail: Any) -> AppError:
    return AppError(
        "aws.bad_response",
        "AWS answered a listing in a way that cannot be followed to its next page",
        {"operation": getattr(call, "__name__", None), "reason": reason, **detail},
        status_code=502,
    )


def pages(
    call: Callable[..., Mapping[str, Any]],
    request: Mapping[str, Any],
    *,
    send: str = "nextToken",
    read: str = "nextToken",
    more: str | None = None,
    max_pages: int = MAX_PAGES,
) -> Iterator[Mapping[str, Any]]:
    """Every page of ``call(**request)``, in order.

    The token is read from ``read`` of a page and sent as ``send`` of the next request
    (``NextContinuationToken`` / ``ContinuationToken`` for S3, ``Marker`` both ways for
    IAM). ``more`` names the flag of a listing that says by itself whether another page
    follows (``IsTruncated``); a page where it is false is the last one whatever else it
    carries.

    A page without a token is the last one. A token is followed only when it is a
    non-empty ``str`` other than the one this page was asked with, and for ``max_pages``
    pages at most; anything else is 502 ``aws.bad_response`` — and so is a page that says
    more follow and names no token. Stop early by leaving the ``for`` loop: nothing is
    asked for beyond the page in hand.
    """
    token: str | None = None
    for _ in range(max_pages):
        page = call(**request, **({send: token} if token else {}))
        yield page
        if more is not None and not page.get(more):
            return
        answered = page.get(read)
        if answered is None or answered == "":
            if more is not None:
                raise _refused(call, "token_missing")
            return
        if not isinstance(answered, str):
            raise _refused(call, "token_not_text", token_type=type(answered).__name__)
        if answered == token:
            raise _refused(call, "token_repeated")
        token = answered
    raise _refused(call, "too_many_pages", max_pages=max_pages)
