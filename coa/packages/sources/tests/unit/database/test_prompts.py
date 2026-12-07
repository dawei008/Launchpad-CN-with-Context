# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Unit tests for prompts module."""

from __future__ import annotations

import hashlib

import pytest
from coa_common.domain_models import BusinessMetadata, Column
from coa_sources.database.enrichment.prompts import (
    SYSTEM_PROMPT,
    build_system_prompt,
    build_user_prompt,
)

# sha256 of the English SYSTEM_PROMPT bytes; an English namespace must send exactly these.
_MAIN_SYSTEM_PROMPT_SHA256 = "09819b04302a90e6f8ddfd41d8b22103382d26aa48c2aa1c7711122b547e6d18"


class TestBuildSystemPrompt:
    @pytest.mark.parametrize("language", ["en", "en-US", "en-GB"])
    def test_english_namespace_prompt_is_byte_identical_to_main(self, language) -> None:
        prompt = build_system_prompt(language)
        assert prompt == SYSTEM_PROMPT
        assert hashlib.sha256(prompt.encode()).hexdigest() == _MAIN_SYSTEM_PROMPT_SHA256

    def test_japanese_namespace_appends_fixed_instruction(self) -> None:
        prompt = build_system_prompt("ja")
        assert prompt.startswith(SYSTEM_PROMPT)
        instruction = prompt[len(SYSTEM_PROMPT) :]
        assert "Output language:" in instruction
        assert (
            "Write every newly generated description, synonym, glossary term, and tag in "
            "Japanese (BCP 47 tag `ja`)." in instruction
        )
        # Identifiers and existing source/steward text are never translated or regenerated.
        assert "Do not translate or transliterate them" in instruction
        assert "Reproduce existing metadata and source comments unchanged" in instruction

    def test_japanese_instruction_excludes_english_translations_from_synonyms(self) -> None:
        # A ja scan of Japanese-named columns (設備id, 設備区分) returned English
        # snake_case synonyms (equipment_id, equipment_type) next to Japanese ones.
        instruction = build_system_prompt("ja")[len(SYSTEM_PROMPT) :]
        assert "A synonym is another name a business user would use in Japanese (BCP 47 tag `ja`)." in instruction
        assert "Do not add an English translation of a table or column name" in instruction
        assert "(such as a snake_case name), as a synonym" in instruction
        # Source-used abbreviations and codes are still allowed verbatim.
        assert "An abbreviation or code that the source itself uses may stay as written." in instruction

    def test_instruction_interpolates_only_the_canonical_tag(self) -> None:
        assert "Japanese (BCP 47 tag `ja-JP`)" in build_system_prompt(" JA-jp ")
        assert " JA-jp " not in build_system_prompt(" JA-jp ")

    def test_user_prompt_carries_no_language_instruction(self) -> None:
        # The instruction is trusted control text; the user
        # message holds only schema and source-provided content.
        user = build_user_prompt("t", "db", [Column(name="型番", data_type="string")])
        assert "Output language" not in user


class TestBuildUserPrompt:
    def test_empty_columns(self) -> None:
        result = build_user_prompt("empty_table", "db", [])

        assert "Table: db.empty_table" in result
        assert "Columns:" in result

    def test_many_columns(self) -> None:
        columns = [Column(name=f"col_{i}", data_type="int") for i in range(100)]
        result = build_user_prompt("big_table", "warehouse", columns)

        assert "col_0 (int)" in result
        assert "col_99 (int)" in result


class TestSystemPrompt:
    def test_system_prompt_contains_json_structure(self) -> None:
        assert "primary_key" in SYSTEM_PROMPT
        assert "confidence" in SYSTEM_PROMPT

    def test_system_prompt_instructs_json_only(self) -> None:
        assert "ONLY with raw JSON" in SYSTEM_PROMPT

    def test_system_prompt_has_evidence_rule(self) -> None:
        assert "External evidence" in SYSTEM_PROMPT


_COLUMNS = [
    Column(name="id", data_type="bigint"),
    Column(
        name="status",
        data_type="varchar",
        business_metadata=BusinessMetadata(description="Order fulfillment status"),
    ),
]

_REQUIRED_LINE = (
    "\n\nREQUIRED: this table has no description yet \u2014 you MUST generate a non-empty table.description."
)

# The exact user message. The model must keep seeing these bytes.
_PROMPT_CASES = [
    pytest.param(
        ("users", "public", [Column(name="id", data_type="bigint"), Column(name="email", data_type="varchar(255)")]),
        {},
        "Table: public.users\n\nColumns:\n  - id (bigint)\n  - email (varchar(255))" + _REQUIRED_LINE,
        id="no-metadata",
    ),
    pytest.param(
        ("orders", "sales", _COLUMNS),
        {
            "existing_description": "Customer orders",
            "existing_pk": ["id"],
            "existing_fks": [{"column": "user_id", "target_table": "users", "target_column": "id"}],
        },
        "Table: sales.orders\n\nColumns:\n  - id (bigint)\n  - status (varchar)  -- Order fulfillment status"
        "\n\nExisting metadata (reproduce these fields unchanged; generate everything else):"
        "\n  description: Customer orders\n  primary_key: ['id']"
        "\n  foreign_keys: [{'column': 'user_id', 'target_table': 'users', 'target_column': 'id'}]"
        "\n  columns_with_descriptions: ['status']",
        id="comments-and-existing-metadata",
    ),
    pytest.param(
        ("orders", "sales", _COLUMNS),
        {"extra_context": "Status codes: P = pending, S = shipped"},
        "Table: sales.orders\n\nColumns:\n  - id (bigint)\n  - status (varchar)  -- Order fulfillment status"
        "\n\nExisting metadata (reproduce these fields unchanged; generate everything else):"
        "\n  columns_with_descriptions: ['status']"
        + _REQUIRED_LINE
        + "\n\nExternal evidence:\nStatus codes: P = pending, S = shipped",
        id="evidence",
    ),
]


class TestUserPromptText:
    @pytest.mark.parametrize(("args", "kwargs", "expected"), _PROMPT_CASES)
    def test_the_user_message_is_unchanged(self, args, kwargs, expected) -> None:
        assert build_user_prompt(*args, **kwargs) == expected
