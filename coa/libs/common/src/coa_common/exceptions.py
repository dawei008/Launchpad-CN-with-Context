# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Base exception hierarchy for Context Ontology Accelerator."""


class SCLError(Exception):
    """Base exception for all services."""

    def __init__(self, message: str, code: str = "INTERNAL_ERROR") -> None:
        """Initialize the error with a human-readable message and machine code."""
        self.code = code
        super().__init__(message)
