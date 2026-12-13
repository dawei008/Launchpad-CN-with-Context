"""`POST /api/data-grants/{namespace_id}/by-login` — a data domain's grant to a login name.

For the Permissions page of somebody who may not read the console's accounts: the back end
finds the active account with that login name and sends the data service the grant, as the
caller and with the caller's token, under the address the data service knows that person
by. The data service decides it (`services/login_grants.py`).
"""

from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.services import login_grants

router = APIRouter(prefix="/api/data-grants", tags=["data-pages"])


class LoginGrant(BaseModel):
    """The grant form's fields, with a login name where the principal would be. The role
    and the restrictions go to the data service as they came: it checks them."""

    model_config = ConfigDict(extra="forbid")

    login: str = Field(min_length=1, max_length=256, pattern=r"^[^@\s]+$")
    role: str = Field(min_length=1, max_length=128)
    table_allowlist: list[str] | None = Field(default=None, max_length=1000)
    column_denylist: dict[str, list[str]] | None = None
    allowed_metrics: list[str] | None = Field(default=None, max_length=1000)

    def data_service_body(self) -> dict[str, Any]:
        """The data service's `CreateGrant` fields, each one given sent exactly as it came: an
        empty `tableAllowlist` or `allowedMetrics` means "none" there, and leaving it out
        would grant without the restriction."""
        body: dict[str, Any] = {"role": self.role}
        for name, value in (("tableAllowlist", self.table_allowlist),
                            ("columnDenylist", self.column_denylist),
                            ("allowedMetrics", self.allowed_metrics)):
            if value is not None:
                body[name] = value
        return body


@router.post("/{namespace_id}/by-login", status_code=201)
def grant_by_login(
    namespace_id: str, payload: LoginGrant, request: Request, db: Session = Depends(get_db)
) -> dict[str, bool]:
    login_grants.grant(
        request, db, namespace_id, login=payload.login,
        grant_body=payload.data_service_body(),
    )
    # nothing of the data service's answer: the grant names the principal, and so does its
    # id (the data service builds it from the principal). The data domain's member list,
    # read from the data service, shows the grant.
    return {"granted": True}
