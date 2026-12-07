# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Create Namespace Lambda handler.

Thin entry point: validates input, delegates to NamespaceService, returns
API Gateway proxy response.
"""

from __future__ import annotations

import json
import os
from typing import Any

import structlog
from coa_common.dao import DynamoDBDAO
from coa_common.idempotency import idempotent_create
from coa_common.language_tags import LanguageTagError
from coa_common.logging import setup_logging
from coa_common.metadata_store import MetadataStoreError, build_metadata_store_client
from coa_common.response import api_response
from coa_control_plane_server.models.create_namespace_request_content import CreateNamespaceRequestContent
from pydantic import ValidationError

from . import creation
from .creation import CreationRefused
from .service import ConflictError, NamespaceService
from .validation_errors import format_validation_error

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)

_service: NamespaceService | None = None


def _get_service() -> NamespaceService:
    global _service  # noqa: PLW0603
    if _service is not None:
        return _service
    region = os.environ["AWS_REGION"]
    _service = NamespaceService(
        namespaces_dao=DynamoDBDAO(os.environ["NAMESPACES_TABLE"], region=region),
        roles_dao=DynamoDBDAO(os.environ["ROLES_TABLE"], region=region),
        mappings_dao=DynamoDBDAO(os.environ["RESOURCE_ROLE_MAPPINGS_TABLE"], region=region),
        metadata_store=build_metadata_store_client(region_name=region),
    )
    return _service


def _create(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Create a namespace from an API Gateway request.

    Rejects non-POST methods, parses and validates the request body, then
    delegates provisioning to ``NamespaceService`` and maps the outcome to an
    API Gateway proxy response. A caller who is not a platform administrator
    creates for themselves and within their limit (``creation``): refused with
    403 and a ``code`` otherwise.
    """
    logger.info("event", path=event.get("path"), method=event.get("httpMethod"))

    if event.get("httpMethod") != "POST":
        return api_response(405, {"message": "Method not allowed"}, {"Allow": "POST"})

    try:
        body = json.loads(event.get("body") or "null")
    except (json.JSONDecodeError, TypeError):
        return api_response(400, {"message": "Invalid JSON in request body"})

    if body is None:
        return api_response(400, {"message": "Request body is required"})

    try:
        request = CreateNamespaceRequestContent.model_validate(body)
    except ValidationError as exc:
        return api_response(400, {"message": format_validation_error(exc)})

    try:
        # Who is creating: the authorizer's word, never the request's. No caller, no namespace.
        ns = _get_service().create(request, created_by=creation.caller_of(event))
        return api_response(201, {"namespace": ns.model_dump(by_alias=True, exclude_none=True)})
    except CreationRefused as exc:
        logger.info("namespace_creation_refused", code=exc.code)
        return api_response(403, exc.body())
    except LanguageTagError as exc:
        logger.info("namespace_language_rejected", reason=str(exc))
        return api_response(400, {"message": f"Invalid language: {exc}"})
    except ConflictError as exc:
        return api_response(409, {"message": str(exc)})
    except MetadataStoreError as exc:
        logger.exception("datazone_error", error=str(exc))
        return api_response(
            500,
            {
                "message": (
                    "We couldn't finish creating the namespace, and the changes were "
                    "rolled back. Please try again; if it persists, contact your administrator."
                )
            },
        )
    except Exception as exc:
        logger.exception("unhandled_error", error=str(exc))
        return api_response(500, {"message": "Internal server error"})


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """CreateNamespace entry point: retry-safe when the body carries a ``clientToken``.

    The token is validated, removed from the body, and used to replay the
    original response for a retried request (see ``coa_common.idempotency``).
    """
    return idempotent_create(event, lambda ev: _create(ev, context), operation="CreateNamespace")
