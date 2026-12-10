# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Context Ontology Accelerator — Serve layer Context Manager."""

from coa_common.sql_parse_limits import install as _install_sql_parse_limits

# Before any module of this package can parse a statement: no statement may cost
# the parser more than a set number of steps (coa_common.sql_parse_limits).
_install_sql_parse_limits()

__version__ = "1.0.10"

# Every statement the service reads goes through sqlglot: a decimal literal must be read with
# the type of its digits before the first of them is (see the module).
from . import decimal_literals as _decimal_literals  # noqa: E402, F401

# And a grouping with subtotals followed by a row limit must be readable: every statement gets a row cap.
from . import grouping_keys as _grouping_keys  # noqa: E402, F401
