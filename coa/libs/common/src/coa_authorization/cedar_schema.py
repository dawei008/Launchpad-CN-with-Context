# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Cedar schema constants for the Context Ontology Accelerator (COA)."""

import json
from pathlib import Path
from typing import Any

# Load the canonical JSON schema
_SCHEMA_PATH = Path(__file__).parent / "cedar-schema.json"
DATA_SCHEMA: dict[str, Any] = json.loads(_SCHEMA_PATH.read_text())

SCL_SCHEMA = "SCL"
"""Cedar namespace prefix used to qualify all entity and action references."""
