# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The initializer of graphrag's spawn-started build workers, isolated in a thin leaf module.

The toolkit starts its extraction and build workers with ``spawn``, which
re-imports the toolkit fresh in each one, so a patch applied in the parent does
not exist there. ``graph_build._setup_graphrag`` routes those workers through
:func:`_worker_init`, which runs the toolkit's own initializer and then the
vector-store patches. Because a spawn worker imports the module that defines the
initializer, this code lives here — a module with only light stdlib/structlog
imports — rather than in ``graph_build``, whose heavy module-level imports
(boto3, llama_index, …) would otherwise be pulled into every worker at startup.

All toolkit imports are therefore deferred into the functions.
"""

from __future__ import annotations

from collections.abc import Callable

import structlog

logger = structlog.get_logger(__name__)


# The toolkit's own initializer, captured in the parent at patch time so
# ``_worker_init`` can delegate to it. None until the parent patches.
_toolkit_init_worker: Callable[..., None] | None = None


def _worker_init(config_snapshot) -> None:
    """Spawn-worker initializer: run the toolkit's init AND the vector-store patches.

    ``run_pipeline`` starts its ProcessPoolExecutor with ``mp_context="spawn"``,
    which re-imports the toolkit fresh in every worker, so the parent's patches
    are absent there. This initializer delegates to the original ``_init_worker``
    (captured in ``_toolkit_init_worker``, or re-resolved from ``pipeline_utils``
    in a spawned worker) and re-applies them.

    MUST be a module-level function: spawn pickles the initializer by reference.
    """
    init = _toolkit_init_worker
    if init is None or init is _worker_init:
        # Spawned worker (or not yet captured): resolve the original from the
        # freshly-imported, unpatched pipeline_utils and call it directly.
        from graphrag_toolkit.lexical_graph.indexing.utils.pipeline_utils import _init_worker

        _init_worker(config_snapshot)
    else:
        init(config_snapshot)
    # The build stage writes vectors from these workers, so the signing and index
    # patches for the domain must exist here too.
    from coa_sources.documents.kg_build.vector_patches import apply_vector_store_patches

    apply_vector_store_patches()


_graphrag_worker_init_patched = False


def _patch_graphrag_worker_init() -> None:
    """Route spawn-started workers through ``_worker_init``.

    ``run_pipeline`` reads the module global ``_init_worker`` at call time, so
    rebinding it makes run_pipeline hand our initializer to the
    ProcessPoolExecutor — which is what carries the vector-store patches into
    each spawned worker (see ``_worker_init``). The original is captured first so
    the worker initializer can delegate to it.
    """
    global _graphrag_worker_init_patched, _toolkit_init_worker
    if _graphrag_worker_init_patched:
        return
    try:
        from graphrag_toolkit.lexical_graph.indexing.utils import pipeline_utils as _pu
    except (ImportError, AttributeError):
        logger.debug("graphrag worker-init patch skipped (module not available)")
        return
    _toolkit_init_worker = _pu._init_worker
    _pu._init_worker = _worker_init
    _graphrag_worker_init_patched = True
