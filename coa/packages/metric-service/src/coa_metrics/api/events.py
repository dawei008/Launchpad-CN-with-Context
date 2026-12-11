# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The ``metric.published`` event the create, update and delete handlers put on the bus."""

from __future__ import annotations

import json
import os
from typing import Any

from coa_common.constants import EVENT_SOURCE_PREFIX


def publish_metric_event(events: Any, detail: dict[str, Any]) -> None:
    """Put one event with ``detail`` on ``EVENTBRIDGE_BUS_NAME`` (``default`` when unset) through ``events``."""
    bus_name = os.environ.get("EVENTBRIDGE_BUS_NAME", "default")
    events.put_events(
        Entries=[
            {
                "Source": f"{EVENT_SOURCE_PREFIX}.metric-service",
                "DetailType": f"{EVENT_SOURCE_PREFIX}.metric.published",
                "Detail": json.dumps(detail),
                "EventBusName": bus_name,
            }
        ]
    )
