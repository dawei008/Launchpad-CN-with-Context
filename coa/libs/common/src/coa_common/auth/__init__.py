# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Authentication utilities — token authorizer ABC and its OIDC implementation."""

from coa_common.auth.ca_trust import resolve_oidc_ca_bundle
from coa_common.auth.delegated import DelegatedTokenPolicy, verify_delegated_token
from coa_common.auth.factory import build_token_authorizer
from coa_common.auth.oidc_authorizer import OIDCTokenAuthorizer
from coa_common.auth.token_authorizer import (
    TokenAuthorizer,
    TokenRejectedError,
    TokenType,
    TokenValidationResult,
    validate_jwks_uri,
)

__all__ = [
    "DelegatedTokenPolicy",
    "OIDCTokenAuthorizer",
    "TokenAuthorizer",
    "TokenRejectedError",
    "TokenType",
    "TokenValidationResult",
    "build_token_authorizer",
    "resolve_oidc_ca_bundle",
    "validate_jwks_uri",
    "verify_delegated_token",
]
