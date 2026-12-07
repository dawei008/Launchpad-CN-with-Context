# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Where the caller's token arrives, by AgentCore inbound mode (``coa_common.agentcore_inbound``).

``jwt`` (stock): AgentCore validates the bearer token and passes ``Authorization`` on.

``iam``: AgentCore authenticates the calling AWS principal (the entry service).
``Authorization`` then holds a SigV4 signature and is not passed on; the user's ID
token arrives in the forwarded header. Any principal allowed to invoke the runtime
can set that header, so its content is only ever used after
``extract_caller_identity`` has verified it.
"""

from __future__ import annotations

from collections.abc import Mapping

from coa_common.agentcore_inbound import INBOUND_AUTH_JWT, forwarded_token, inbound_auth_mode


def inbound_authorization(headers: Mapping[str, str] | None) -> str | None:
    """The ``Bearer <token>`` value to verify for this request, or ``None`` when the request carries none.

    ``headers`` is the inbound request's (case-insensitive) header mapping. In ``iam``
    mode the ``Authorization`` header is ignored on purpose. An unsupported mode
    raises ``ValueError``.
    """
    if headers is None:
        return None
    if inbound_auth_mode() == INBOUND_AUTH_JWT:
        return headers.get("authorization")
    token = forwarded_token(headers)
    return f"Bearer {token}" if token else None
