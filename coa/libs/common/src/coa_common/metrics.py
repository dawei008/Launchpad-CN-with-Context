# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Minimal CloudWatch metric emitter using Embedded Metric Format (EMF).

EMF JSON written to stdout is auto-extracted into CloudWatch metrics by the
Lambda log pipeline — no PutMetricData call, so no extra IAM grant or latency.

Shared across packages (e.g. ``sources``, ``control-plane``) that need
low-overhead custom metrics from within a Lambda handler. Package-specific
wrappers may set their own namespace and default dimensions on top of this.

Namespaces
----------
A CloudWatch namespace is shared by the whole account and region, so every
deployment publishes under its own: ``<prefix>-<env>/<Component>``, for example
``coa3-v3/Ontology``. The part before the slash comes from the environment
variable :data:`METRIC_NAMESPACE_PREFIX_ENV`, which the CDK app gives to every
Lambda function, ECS container and the serve runtime, and which it also uses
for the alarms, dashboards and ``cloudwatch:namespace`` IAM conditions
(``infra/lib/utils/metric-namespace.ts``). :func:`metric_namespace` is the only
place that builds one.

Without the variable nothing is published: :func:`metric_namespace` returns
``None``, the emitters skip the metric, and one error is logged per process and
component. There is no fallback namespace on purpose. A fixed one would be
shared with every other deployment in the account and feed their alarms and
dashboards, which is the fault this scheme removes. Refusing to start instead
would turn a missing observability setting into an outage of the service; the
infra tests already fail a template that leaves the variable out.
"""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import suppress

import structlog

logger = structlog.get_logger(__name__)

METRIC_NAMESPACE_PREFIX_ENV = "COA_METRIC_NAMESPACE_PREFIX"
"""Environment variable holding ``<prefix>-<env>``, the deployment's namespace prefix."""

_missing_logged: set[str] = set()
_missing_lock = threading.Lock()


def metric_namespace(component: str) -> str | None:
    """Return this deployment's CloudWatch namespace for ``component``, or ``None``.

    ``<COA_METRIC_NAMESPACE_PREFIX>/<component>``. ``None`` when the variable is
    unset or blank: the caller must then publish nothing. The first such call
    per process and component logs ``metric_namespace_prefix_missing`` at error
    level; later ones are silent, since emitters run once per request. Never
    raises: several emitters sit on paths that must not fail.
    """
    prefix = os.environ.get(METRIC_NAMESPACE_PREFIX_ENV, "").strip()
    if prefix:
        return f"{prefix}/{component}"
    with _missing_lock:
        first = component not in _missing_logged
        _missing_logged.add(component)
    if first:
        with suppress(Exception):
            logger.error(
                "metric_namespace_prefix_missing",
                component=component,
                variable=METRIC_NAMESPACE_PREFIX_ENV,
                effect="metrics of this component are not published by this process",
            )
    return None


def emit_metric(namespace: str | None, name: str, value: float, unit: str = "None", **dimensions: str | None) -> None:
    """Emit a single EMF metric. Dimensions must be low-cardinality.

    ``namespace`` is what :func:`metric_namespace` returned; ``None`` (no prefix
    configured) publishes nothing.
    """
    if namespace is None:
        return
    try:
        dims = {k: str(v) for k, v in dimensions.items() if v is not None}
        doc = {
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [
                    {
                        "Namespace": namespace,
                        "Dimensions": [list(dims.keys())],
                        "Metrics": [{"Name": name, "Unit": unit}],
                    }
                ],
            },
            name: value,
            **dims,
        }
        print(json.dumps(doc))
    except Exception:  # noqa: BLE001
        pass
