"""The persisted interceptor attach state of a gateway.

Written ONLY from ``gateway_bootstrap.set_interceptor``'s verified read-back (its ``record``
hook, wired by ``backend/scripts/attach_policy_interceptor.py``): attach sets it, detach
clears it, an update whose read-back fails writes nothing. Readers treat a missing row as
"not attached", so nothing counts as attached until an attach was proven.

The row also holds the data service's key for the gateway (amendment 20): the ARN of the
KMS key a person's COA token is encrypted under before it is sealed. ``record_data_key``
(the attach step, after its probe) sets it and ``forget_data_key`` — an explicit, journalled
command — clears it; attaching and detaching the interceptor leave it as it is, so a
gateway that sealed for the data service once does not quietly stop.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.policy import PolicyGatewayAttachment


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def gateway_interceptor_attached(db: Session, gateway_id: str | None) -> bool:
    """True only when the gateway's last verified state is "attached"."""
    if not gateway_id:
        return False
    row = db.get(PolicyGatewayAttachment, gateway_id)
    return bool(row and row.attached)


def attachment(db: Session, gateway_id: str) -> dict[str, Any] | None:
    row = db.get(PolicyGatewayAttachment, gateway_id)
    if row is None:
        return None
    return {"gateway_id": row.gateway_id, "interceptor_arn": row.interceptor_arn,
            "attached": bool(row.attached), "attached_at": _iso(row.attached_at),
            "detached_at": _iso(row.detached_at), "data_key_arn": row.data_key_arn or None,
            "data_key_at": _iso(row.data_key_at)}


def data_key(db: Session, gateway_id: str | None) -> str | None:
    """The data service's key recorded for the gateway — its ARN — or ``None``."""
    if not gateway_id:
        return None
    row = db.get(PolicyGatewayAttachment, gateway_id)
    return (row.data_key_arn or None) if row is not None else None


def gateways_with_data_key(db: Session) -> list[str]:
    """The gateways of this hub that have a data-service key recorded, by id. Not empty:
    this environment encrypts a person's token for the data service — and then a gateway
    WITHOUT a key gets nothing sealed (``coa_seal.for_workspace``): the ledger says
    "attached" for a gateway also when a policy engine was attached to it in the console,
    which records no key."""
    rows = db.execute(select(PolicyGatewayAttachment.gateway_id).where(
        PolicyGatewayAttachment.data_key_arn.is_not(None),
        PolicyGatewayAttachment.data_key_arn != "",
    ).order_by(PolicyGatewayAttachment.gateway_id)).scalars()
    return [str(gateway_id) for gateway_id in rows]


def record_data_key(db: Session, gateway_id: str, key_arn: str) -> bool:
    """Record ``key_arn`` for the gateway; True when that changed the row. A gateway that
    has no row yet gets one that is NOT attached: the key is in place before the hub seals."""
    row = db.get(PolicyGatewayAttachment, gateway_id) or PolicyGatewayAttachment(
        gateway_id=gateway_id)
    if row.data_key_arn == key_arn:
        return False
    row.data_key_arn, row.data_key_at = key_arn, datetime.now(UTC)
    db.add(row)
    db.commit()
    return True


def forget_data_key(db: Session, gateway_id: str) -> str | None:
    """Clear the gateway's data-service key; the ARN that was recorded, or ``None``. From
    then on the hub seals the clear token again (as before 1.0.11) — the caller journals it."""
    row = db.get(PolicyGatewayAttachment, gateway_id)
    if row is None or not row.data_key_arn:
        return None
    was = row.data_key_arn
    row.data_key_arn, row.data_key_at = None, None
    db.add(row)
    db.commit()
    return was


def record_attach(db: Session, gateway_id: str, interceptor_arn: str) -> None:
    row = db.get(PolicyGatewayAttachment, gateway_id) or PolicyGatewayAttachment(
        gateway_id=gateway_id)
    row.interceptor_arn, row.attached = interceptor_arn, True
    row.attached_at, row.detached_at = datetime.now(UTC), None
    db.add(row)
    db.commit()


def record_detach(db: Session, gateway_id: str) -> None:
    row = db.get(PolicyGatewayAttachment, gateway_id) or PolicyGatewayAttachment(
        gateway_id=gateway_id)
    row.attached, row.detached_at = False, datetime.now(UTC)
    db.add(row)
    db.commit()
