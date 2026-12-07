# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Custom resource — non-destructively registers an IAM role as an LF data-lake admin.

On Create/Update: reads the target role ARN from SSM, then GetDataLakeSettings ->
append the role to DataLakeAdmins if absent -> PutDataLakeSettings (full settings
object), so existing admins and other settings are preserved.

On Delete: removes the role recorded in this physical resource's own
``PhysicalResourceId`` (``lf-admin-{arn}``) — deliberately NOT the current SSM
value, which under CloudFormation replacement semantics points at the *new* role
by the time the old resource's cleanup Delete arrives. A Delete that cannot take
the role off the list fails: the stack then keeps the role and the delete can be
run again, instead of leaving the list naming a role that no longer exists.

The settings are one object for the whole account, and every deployment's stack
reads it whole and writes it whole. So each write is read back a moment later and
repeated when another writer's version has replaced it, and each write also drops
the entries of this product's provisioner roles that no longer exist (see
``_gone_provisioner_roles``).

Returns the Provider-framework OnEventResponse shape.
"""

from __future__ import annotations

import logging
import random
import re
import time

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)

_ssm = boto3.client("ssm")
_lf = boto3.client("lakeformation")
_sts = boto3.client("sts")
_iam = boto3.client("iam")

# Writes of the whole list one request makes before it gives up.
_WRITE_TRIES = 4
# A writer that read the list before this write lands its own version right after it. Reading
# back at once would miss that; its read and its write are about a second apart.
_SETTLE_SECONDS = 3

# A role CloudFormation named for the federation provisioner function of a sources stack:
# "<stack name>-<logical id>-<suffix>", the logical id starting with the construct's id.
_PROVISIONER_ROLE_RE = re.compile(
    r"^arn:aws[a-z-]*:iam::(\d{12}):role/([\w+=,.@-]*-FederationProvisionerFn[A-Za-z0-9]*-[A-Za-z0-9]+)$"
)

# Same-account IAM role ARN. The target becomes a Lake Formation data-lake admin,
# so it must be a role we own — validating the format + account guards against a
# misconfigured/compromised SSM parameter escalating an arbitrary principal.
_ROLE_ARN_RE = re.compile(r"^arn:aws[a-z-]*:iam::(\d{12}):role/.+")


_PHYSICAL_ID_PREFIX = "lf-admin-"


def _validate(arn: str, source: str) -> str:
    """Validate ``arn`` is a same-account IAM role ARN, or raise."""
    m = _ROLE_ARN_RE.match(arn or "")
    if not m:
        raise ValueError(f"{source} is not an IAM role ARN: {arn!r}")
    try:
        account = _sts.get_caller_identity()["Account"]
    except ClientError as e:
        raise ValueError(f"Failed to retrieve AWS account id: {e}") from e
    if m.group(1) != account:
        raise ValueError(f"Refusing to register cross-account principal as LF admin: {arn!r}")
    return arn


def _target(event: dict) -> str:
    """Resolve and validate the target role ARN from the SSM parameter."""
    name = event["ResourceProperties"]["RoleArnSsmParameterName"]
    try:
        arn = _ssm.get_parameter(Name=name)["Parameter"]["Value"]
    except ClientError as e:
        raise ValueError(f"Failed to read SSM parameter {name!r}: {e}") from e
    return _validate(arn, f"SSM parameter {name!r}")


def _delete_target(event: dict) -> str | None:
    """Resolve the ARN this physical resource registered, from its own id.

    Delete must deregister the principal this physical resource created, encoded in
    ``PhysicalResourceId`` (``lf-admin-{arn}``), not the current SSM value: when an update
    changes the role ARN, CloudFormation sends a cleanup Delete for the OLD id.

    Returns ``None`` when the id carries no ARN (the ``"lf-admin"`` fallback a failed
    Create returns, or a resource created before the id carried the ARN), in which case
    Delete is a no-op.
    """
    physical_id = event.get("PhysicalResourceId") or ""
    if not physical_id.startswith(_PHYSICAL_ID_PREFIX):
        return None
    arn = physical_id[len(_PHYSICAL_ID_PREFIX) :]
    if not arn:
        return None
    # Still validate: the id is round-tripped through CloudFormation, and this
    # keeps the cross-account guard on the deregister path too.
    return _validate(arn, f"PhysicalResourceId {physical_id!r}")


def _admin_ids(settings: dict) -> list[str]:
    return [a.get("DataLakePrincipalIdentifier") for a in settings.get("DataLakeAdmins") or []]


def _gone_provisioner_roles(ids: list[str], target: str) -> set[str]:
    """Entries naming a provisioner role of this product, in this account, that no longer exists.

    A sources stack deleted without its entry coming off the list leaves one. Both marks
    must hold: the name CloudFormation gives that role, and IAM saying the role is not
    there. An entry that only looks like one, or whose lookup fails, stays; so does every
    entry of another shape, whoever it belongs to.
    """
    account = _sts.get_caller_identity()["Account"]
    gone = set()
    for arn in ids:
        named = _PROVISIONER_ROLE_RE.match(arn or "")
        if not named or arn == target or named.group(1) != account:
            continue
        try:
            _iam.get_role(RoleName=named.group(2))
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NoSuchEntity":
                gone.add(arn)
            else:
                logger.warning("could not tell whether %s still exists: %s", arn, e)
    return gone


def _apply(request_type: str, target: str) -> None:
    """Put ``target`` on the list (Create/Update) or take it off (Delete), and see that it held."""
    wanted = request_type != "Delete"
    for attempt in range(1, _WRITE_TRIES + 1):
        # Read-modify-write: preserve existing admins and all other settings.
        settings = _lf.get_data_lake_settings().get("DataLakeSettings", {})
        before = _admin_ids(settings)
        gone = _gone_provisioner_roles(before, target)
        after = [arn for arn in before if arn not in gone and (wanted or arn != target)]
        if wanted and target not in after:
            after.append(target)
        if after == before:
            return
        settings["DataLakeAdmins"] = [{"DataLakePrincipalIdentifier": arn} for arn in after]
        try:
            _lf.put_data_lake_settings(DataLakeSettings=settings)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code")
            if code == "AccessDeniedException":
                # NOT a missing data-lake-admin registration: PutDataLakeSettings is authorized
                # by the IAM action, so a denial means the ACTION is blocked (an SCP, a
                # permission boundary, or the grant removed from the role).
                raise PermissionError(
                    f"lakeformation:PutDataLakeSettings denied for this Lambda role — check for an SCP or "
                    f"permission boundary denying the action (data-lake admin membership is NOT required): {e}"
                ) from e
            if code == "InvalidInputException":
                raise RuntimeError(
                    f"Lake Formation refused the data lake settings: {e}. The administrators written were "
                    f"{after}; an entry whose IAM principal no longer exists is a known cause, and only the "
                    f"entries of this product's own deleted provisioner roles are removed here."
                ) from e
            raise
        if gone:
            logger.info("dropped the entries of provisioner roles that no longer exist: %s", sorted(gone))
        time.sleep(_SETTLE_SECONDS)
        if (target in _admin_ids(_lf.get_data_lake_settings().get("DataLakeSettings", {}))) == wanted:
            return
        logger.warning("another write replaced the data lake settings (try %d of %d)", attempt, _WRITE_TRIES)
        time.sleep(attempt + random.random())  # noqa: S311 - spreads two writers apart, nothing more
    raise RuntimeError(
        f"the data lake settings were overwritten by another writer after each of {_WRITE_TRIES} writes; "
        f"{target} is {'not on' if wanted else 'still on'} the administrators list"
    )


def handler(event: dict, context: object = None) -> dict:
    """Register or deregister the target IAM role as a Lake Formation admin."""
    if event["RequestType"] == "Delete":
        # Deregister the principal recorded in this physical resource's id; see _delete_target.
        try:
            target = _delete_target(event)
        except ValueError:
            # An id this resource never returned: there is nothing of its own to take off.
            logger.warning("not deregistering: the physical id names no role of this account", exc_info=True)
            target = None
        if target is not None:
            _apply("Delete", target)
        return {"PhysicalResourceId": event.get("PhysicalResourceId", "lf-admin")}
    target = _target(event)
    _apply(event["RequestType"], target)
    return {"PhysicalResourceId": f"{_PHYSICAL_ID_PREFIX}{target}"}
