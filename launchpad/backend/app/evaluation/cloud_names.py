"""What a member reads of the cloud resources behind an evaluation asset.

The AWS account number is the operator's: an administrator reads it, a member has no use
for it and is not shown it (not on the evaluation-plan page's "creation result" line,
and not in a function / role ARN under it). An
ARN is the account number plus a name, so a member reads the NAME: the part of the ARN
after the account (``function:<name>:<version>``, ``role/<name>``), which is what tells
two resources apart. The judgement is made here, on the server — a payload for a member
never carries the number, whatever the page does with it.

``for_member`` is applied to whole payload subtrees (an operation's resources and
errors), so a new field with an ARN in it is covered without being listed.
"""

from __future__ import annotations

import re
from typing import Any

# arn:<partition>:<service>:<region>:<account>: — the head that is not the resource's name
_ARN_HEAD = re.compile(r"arn:[a-z0-9-]+:[a-z0-9-]*:[a-z0-9-]*:(?:\d{12})?:")
MASK = "…"


def name_of(text: str, account_id: str | None = None) -> str:
    """``text`` with every ARN cut down to its resource part and the account number,
    wherever else it stands, replaced by ``…``."""
    out = _ARN_HEAD.sub("", text)
    if account_id:
        out = out.replace(account_id, MASK)
    return out


def for_member(value: Any, account_id: str | None = None) -> Any:
    """``value`` as a member reads it: the same shape, no account number in any text.
    A member that IS the account number (``source_account``, ``account_id``) is dropped."""
    if isinstance(value, str):
        return name_of(value, account_id)
    if isinstance(value, list):
        return [for_member(v, account_id) for v in value]
    if isinstance(value, dict):
        return {k: for_member(v, account_id) for k, v in value.items()
                if not (account_id and isinstance(v, str) and v.strip() == account_id)}
    return value
