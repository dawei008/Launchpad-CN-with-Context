# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Unit tests for the chat model name resolution in ``coa_common.bedrock``."""

from __future__ import annotations

import pytest
from coa_common.bedrock import resolve_chat_model_id

pytestmark = pytest.mark.unit


class TestChatModelNameResolution:
    """The chat model name is read from the environment; there is no built-in one."""

    def test_env_var_names_the_model(self, monkeypatch):
        monkeypatch.setenv("BEDROCK_CHAT_MODEL_ID", "chat-model-on-the-gateway")
        assert resolve_chat_model_id() == "chat-model-on-the-gateway"

    @pytest.mark.parametrize("value", [None, ""])
    def test_unset_or_empty_gives_no_name(self, monkeypatch, value):
        # No default to fall back to: the chat client refuses an empty name.
        if value is None:
            monkeypatch.delenv("BEDROCK_CHAT_MODEL_ID", raising=False)
        else:
            monkeypatch.setenv("BEDROCK_CHAT_MODEL_ID", value)
        assert resolve_chat_model_id() == ""
