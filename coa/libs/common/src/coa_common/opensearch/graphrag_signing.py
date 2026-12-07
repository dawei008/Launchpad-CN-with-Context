# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Make graphrag-toolkit sign for an OpenSearch Service domain.

graphrag-lexical-graph opens its own OpenSearch clients (kg-build, graph
cleanup, the serve Tier-3 retriever). In 3.20.0 both client factories in
``opensearch_vector_indexes`` hard-code the SigV4 service::

    service = 'aoss'
    auth = Urllib3AWSV4SignerAuth(credentials, region, service)   # create_os_client
    auth = AWSV4SignerAsyncAuth(credentials, region, service)     # create_os_async_client

A domain rejects that signature. :func:`patch_graphrag_vector_signing` rebinds
those two signer names *inside that module* to factories that sign for
``es``.

What is deliberately left alone:

- The ``aoss://`` URI COA hands the toolkit. The toolkit only strips the
  scheme, so a domain host passes through.
- ``DummyAuth(service='aoss')``, which puts the llama-index client in "AOSS
  mode" (documents carry an ``id`` field, ``_id`` is auto-assigned, no explicit
  refresh). The toolkit's own reads and deletes depend on that document shape,
  and a domain accepts it.

The patch depends on toolkit internals, so it is pinned: any other toolkit
version, a missing name, or a factory whose source no longer contains the
lines above raises ``RuntimeError`` before anything is changed. Upgrading the
toolkit therefore means re-reading its two factories and updating
:data:`SUPPORTED_GRAPHRAG_VERSION` here.
"""

from __future__ import annotations

import importlib
import inspect
import logging
from importlib import metadata
from typing import Any

from coa_common.vector_store import signing_service

log = logging.getLogger(__name__)

SUPPORTED_GRAPHRAG_VERSION = "3.20.0"

_TOOLKIT_DISTRIBUTION = "graphrag-lexical-graph"
_TOOLKIT_MODULE = "graphrag_toolkit.lexical_graph.storage.vector.opensearch_vector_indexes"

# Client factory -> the signer name it calls, as a module global.
_FACTORY_SIGNERS = {
    "create_os_client": "Urllib3AWSV4SignerAuth",
    "create_os_async_client": "AWSV4SignerAsyncAuth",
}
_HARD_CODED_SERVICE = "service = 'aoss'"
_SIGNER_CALL = "{signer}(credentials, region, service)"

# Set on the replacement so a second call recognises its own work.
_PATCH_MARKER = "__coa_signing_service__"


def _installed_toolkit_version() -> str | None:
    try:
        return metadata.version(_TOOLKIT_DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return None


def _is_patched(signer: Any) -> bool:
    return getattr(signer, _PATCH_MARKER, None) is not None


def _check_toolkit(module: Any) -> None:
    """Raise unless ``module`` is the toolkit this patch was written against."""
    version = _installed_toolkit_version()
    if version != SUPPORTED_GRAPHRAG_VERSION:
        raise RuntimeError(
            f"graphrag signer patch supports {_TOOLKIT_DISTRIBUTION}=={SUPPORTED_GRAPHRAG_VERSION}, but the installed "
            f"version is {version or 'unknown'}. Re-read create_os_client/create_os_async_client in {_TOOLKIT_MODULE} "
            f"and update coa_common.opensearch.graphrag_signing before running against an OpenSearch Service domain."
        )
    for factory_name, signer_name in _FACTORY_SIGNERS.items():
        factory = getattr(module, factory_name, None)
        if factory is None:
            raise RuntimeError(f"graphrag signer patch: {_TOOLKIT_MODULE} has no {factory_name}")
        if getattr(module, signer_name, None) is None:
            raise RuntimeError(f"graphrag signer patch: {_TOOLKIT_MODULE} has no {signer_name}")
        try:
            source = inspect.getsource(factory)
        except (OSError, TypeError) as exc:
            raise RuntimeError(f"graphrag signer patch: cannot read the source of {factory_name}: {exc}") from exc
        expected = (_HARD_CODED_SERVICE, _SIGNER_CALL.format(signer=signer_name))
        if not all(fragment in source for fragment in expected):
            raise RuntimeError(
                f"graphrag signer patch: {factory_name} in {_TOOLKIT_MODULE} no longer contains {expected}; "
                f"the toolkit's signing code changed and the patch would not take effect."
            )


def _signer_for(signer_cls: Any, service: str) -> Any:
    """A stand-in for ``signer_cls`` that ignores the service it is given."""

    def _signer(credentials: Any, region: str, _service: str | None = None) -> Any:
        return signer_cls(credentials, region, service)

    setattr(_signer, _PATCH_MARKER, service)
    _signer.__wrapped__ = signer_cls  # type: ignore[attr-defined]
    return _signer


def patch_graphrag_vector_signing() -> bool:
    """Make graphrag-toolkit's OpenSearch clients sign for the domain (``es``).

    Call it once before the toolkit builds a vector store. Idempotent.

    Returns:
        True if the toolkit now signs for ``es``. False if nothing was changed:
        the toolkit is not importable in this process.

    Raises:
        RuntimeError: The installed toolkit is not the version, or not the
            shape, this patch was written against.
    """
    service = signing_service()

    try:
        module = importlib.import_module(_TOOLKIT_MODULE)
    except ImportError:
        log.debug("graphrag signer patch skipped (%s not importable)", _TOOLKIT_MODULE)
        return False

    _check_toolkit(module)
    changed = False
    for signer_name in _FACTORY_SIGNERS.values():
        current = getattr(module, signer_name)
        if _is_patched(current):
            continue
        setattr(module, signer_name, _signer_for(current, service))
        changed = True
    if changed:
        log.info(
            "graphrag-toolkit OpenSearch clients now sign for %r (%s %s)",
            service,
            _TOOLKIT_DISTRIBUTION,
            SUPPORTED_GRAPHRAG_VERSION,
        )
    return True
