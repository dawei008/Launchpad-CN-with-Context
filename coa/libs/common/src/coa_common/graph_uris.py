# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The base URL under which each namespace's named graphs live.

metric-service and ontology-engine both write graphs at ``{base}/{namespace}/…``, so they read the base here.

``NDB_GRAPH_URI_BASE`` is the preferred env var. For backward compat with deployments that set
``NDB_GRAPH_URI=<base>/graph/catalog`` (the legacy form), if ``NDB_GRAPH_URI_BASE`` is unset the base is derived by
stripping the trailing ``/graph/<anything>`` segment from ``NDB_GRAPH_URI``.
"""

from __future__ import annotations

import os

DEFAULT_GRAPH_URI_BASE = "https://ontology-workbench.local"


def graph_uri_base() -> str:
    """Return the base URL under which per-namespace graph URIs live."""
    base = os.getenv("NDB_GRAPH_URI_BASE", "").strip().rstrip("/")
    if base:
        return base
    legacy = os.getenv("NDB_GRAPH_URI", "").strip()
    if legacy:
        if "/graph/" in legacy:
            legacy = legacy.rsplit("/graph/", 1)[0]
        return legacy.rstrip("/")
    return DEFAULT_GRAPH_URI_BASE
