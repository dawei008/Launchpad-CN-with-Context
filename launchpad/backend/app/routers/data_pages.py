"""`GET /api/coa/authorize` — nginx's question before it forwards a data-pages request.

Not for browsers: nginx answers 404 for this address itself, hides the header below on every
answer it passes on from the back end, and the route answers 404 without the subrequest
marker (`services/data_pages.py`, `infra/ec2/nginx-site.sh`,
docs/cn/interfaces/deploy.md §11.0)."""

from fastapi import APIRouter, Request, Response

from app.services import data_pages

router = APIRouter(prefix="/api/coa", tags=["data-pages"])


@router.get("/authorize", status_code=204, include_in_schema=False)
def authorize(request: Request) -> Response:
    granted = data_pages.authorize(request)
    return Response(
        status_code=204,
        headers={
            data_pages.AUTHORIZATION_HEADER: f"Bearer {granted.token}",
            data_pages.USER_HEADER: granted.user_id,
            "Cache-Control": "no-store",
        },
    )
