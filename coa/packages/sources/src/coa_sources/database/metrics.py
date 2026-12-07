# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Minimal CloudWatch metric emitter using Embedded Metric Format (EMF).

EMF JSON written to stdout is auto-extracted into CloudWatch metrics by the
Lambda log pipeline — no PutMetricData call, so no extra IAM grant or latency.
"""

from __future__ import annotations

import json
import time

import structlog
from coa_common.metrics import metric_namespace

COMPONENT = "Sources"
"""Component part of the namespace: metrics go to ``<prefix>-<env>/Sources`` (see ``coa_common.metrics``)."""

logger = structlog.get_logger(__name__)


def emit_metric(name: str, value: float, unit: str = "None", **dimensions: str) -> None:
    """Emit a single EMF metric. Dimensions must be low-cardinality.

    Emission is best-effort: a bad dimension, JSON-encoding, or stdout error must
    never crash the scan. But the failure must be observable — a swallowed error
    darkens a dashboard widget with no trail — so it is logged rather than passed.

    Nothing is published when the deployment's namespace prefix is not configured
    (``metric_namespace`` returns ``None`` and logs that once).
    """
    namespace = metric_namespace(COMPONENT)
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
    except Exception as exc:  # noqa: BLE001 — emission must not crash the caller
        logger.warning("metric_emission_failed", metric_name=name, error=str(exc))
