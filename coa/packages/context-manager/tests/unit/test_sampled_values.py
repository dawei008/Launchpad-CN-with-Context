# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""``tier2/sampled_values.py``: which sampled values a grant leaves, and how a class text is cut.

The ways in are driven in ``test_denied_column_values_stay_out.py``. This file
pins the parts: the one reader of a class text, the span check, the match with
the grant, and that nothing else in the package reads the stored text.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import coa_serve
import pytest
from coa_common.constants import SAMPLED_VALUES_MARKER
from coa_serve.clients.base import VectorHit
from coa_serve.tier2.sampled_values import SampledValues, class_text

pytestmark = pytest.mark.unit

SRC = Path(coa_serve.__file__).resolve().parent

# The document the ingest is tested to write (``ontology-engine/tests/unit/test_class_text_value_spans.py``).
CONTRACT_TEXT = (
    "Table: customers | Columns: id:integer, tier:string allowed values: [gold], "
    "city:string allowed values: [Lyon, FR], name:string"
)
CONTRACT_SPANS = '[["tier", 51, 74, true], ["city", 87, 114, true]]'
LEAN = "Table: customers | Columns: id, tier, city, name"


def _hit(text: str = CONTRACT_TEXT, spans: object = CONTRACT_SPANS, lean: str = LEAN) -> VectorHit:
    metadata = {"context_text": text, "data_source_id": "ds-1"}
    if spans is not None:
        metadata["context_value_spans"] = spans
    return VectorHit(id="customers", text=lean, score=0.9, metadata=metadata)


def _shown(grant: dict | None, hit: VectorHit) -> str:
    values = SampledValues.withheld() if grant is None else SampledValues.for_grant(grant)
    (scoped,) = values.scope([hit])
    return class_text(scoped)


def _deny(*columns: str, table: str = "customers") -> dict:
    return {"columnDenylist": {table: list(columns)}}


class TestTheOneReader:
    def test_a_hit_that_was_never_scoped_to_a_grant_gives_the_text_without_values(self):
        assert class_text(_hit()) == LEAN

    def test_a_hit_scoped_to_an_unrestricted_grant_gives_the_stored_text(self):
        assert _shown({}, _hit()) == CONTRACT_TEXT
        assert _shown({"tableAllowlist": ["customers"]}, _hit()) == CONTRACT_TEXT
        assert _shown({"columnDenylist": {}}, _hit()) == CONTRACT_TEXT
        assert _shown({"columnDenylist": {"customers": []}}, _hit()) == CONTRACT_TEXT

    def test_scoping_does_not_change_the_hit_it_was_given(self):
        hit = _hit()

        SampledValues.for_grant(_deny("tier")).scope([hit])

        assert hit.metadata["context_text"] == CONTRACT_TEXT
        assert class_text(hit) == LEAN

    def test_a_marker_set_by_hand_is_not_a_scope(self):
        """Only ``True`` from ``scope``: a truthy value in an index document does not open the text."""
        hit = _hit()
        hit.metadata["sampled_values_scoped"] = "true"

        assert class_text(hit) == LEAN

    def test_nothing_else_in_the_package_reads_the_stored_text(self):
        """A new reader must go through ``class_text``: found by the field's name in the source."""
        readers = set()
        for path in sorted(SRC.rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Constant) and node.value in ("context_text", "context_value_spans"):
                    readers.add(path.relative_to(SRC).as_posix())
        # The client copies the two fields from the index document into the hit; this module reads them.
        assert readers == {"clients/opensearch.py", "tier2/sampled_values.py"}


class TestCuttingAClassText:
    def test_the_denied_columns_values_go_and_everything_else_stays(self):
        shown = _shown(_deny("tier"), _hit())

        assert shown == (
            "Table: customers | Columns: id:integer, tier:string, city:string allowed values: [Lyon, FR], name:string"
        )

    def test_both_columns(self):
        shown = _shown(_deny("tier", "city"), _hit())

        assert shown == "Table: customers | Columns: id:integer, tier:string, city:string, name:string"

    def test_a_column_without_values_changes_nothing(self):
        assert _shown(_deny("name"), _hit()) == CONTRACT_TEXT

    def test_another_table_changes_nothing(self):
        assert _shown(_deny("tier", table="orders"), _hit()) == CONTRACT_TEXT

    def test_values_under_a_name_that_is_not_the_mapped_one_go_for_every_restricted_caller(self):
        """An OWL label instead of the physical name cannot be matched against a grant: it may be any column."""
        unmapped = '[["tier", 51, 74, false], ["city", 87, 114, true]]'
        expected = (
            "Table: customers | Columns: id:integer, tier:string, city:string allowed values: [Lyon, FR], name:string"
        )

        assert _shown(_deny("ssn"), _hit(spans=unmapped)) == expected
        assert _shown(_deny("salary", table="payroll"), _hit(spans=unmapped)) == expected
        assert _shown({}, _hit(spans=unmapped)) == CONTRACT_TEXT

    @pytest.mark.parametrize(
        "grant",
        [
            {"CUSTOMERS": ["TIER"]},
            {'"customers"': ['"Tier"']},
            {"customers": ["tier "]},
            {"customers": ["[tier]"]},
            {"crm_db.customers": ["tier"]},
            {"awsdatacatalog.crm_db.customers": ["tier"]},
            {"customers": ["ｔｉｅｒ"]},
            {"cuſtomers": ["tıer"]},
        ],
    )
    def test_the_grant_is_read_as_the_firewall_reads_it(self, grant):
        assert "gold" not in _shown({"columnDenylist": grant}, _hit())

    @pytest.mark.parametrize("column", ["Tier", "TIER", "ｔｉｅｒ", "tier ", "tıer"])
    def test_a_column_spelled_another_way_in_the_index_is_still_the_denied_one(self, column):
        text = CONTRACT_TEXT.replace("tier:string", f"{column}:string")
        shift = len(column) - len("tier")
        spans = json.dumps([[column, 51 + shift, 74 + shift, True], ["city", 87 + shift, 114 + shift, True]])

        shown = _shown(_deny("tier"), _hit(text, spans))

        assert "gold" not in shown and "Lyon, FR" in shown

    @pytest.mark.parametrize("malformed", ["customers.tier", ["tier"], {"customers": "tier"}, {"customers": 7}])
    def test_a_malformed_denylist_withholds_every_value(self, malformed):
        assert _shown({"columnDenylist": malformed}, _hit()) == LEAN

    def test_no_grant_withholds_every_value(self):
        assert _shown(None, _hit()) == LEAN

    def test_a_text_without_values_is_given_as_it_is(self):
        text = "Table: orders | Primary key: id | Columns: id:integer, total:decimal"

        assert _shown(None, _hit(text, None, "Table: orders | Columns: id, total")) == text


class TestSpansThatCannotBeTrusted:
    """Then the text that never held a value, for every caller with a denied column: whose they are is unknown."""

    @pytest.mark.parametrize(
        "spans",
        [
            None,
            "",
            "not json",
            "{}",
            '[["tier", 51, 74]]',  # written without saying whether the names are the mapped ones
            '[["tier", 51, true]]',
            '[["tier", "51", 74, true]]',
            '[["tier", 51, 74, "true"]]',
            '[["tier", 51, 74, true]]',  # the block of ``city`` is outside every span
            '[["tier", 50, 74, true], ["city", 87, 114, true]]',  # does not start at a block
            '[["tier", 51, 73, true], ["city", 87, 114, true]]',  # does not end at a bracket
            '[["city", 87, 114, true], ["tier", 51, 74, true]]',  # not in text order
            '[["tier", 51, 74, true], ["city", 87, 9999, true]]',  # beyond the text
            '[["tier", 51, 74, true], ["tier", 51, 74, true], ["city", 87, 114, true]]',
            '[[7, 51, 74, true], ["city", 87, 114, true]]',
            '[["tier", true, 74, true], ["city", 87, 114, true]]',
        ],
    )
    def test_a_restricted_caller_gets_the_text_without_values(self, spans):
        assert _shown(_deny("tier"), _hit(spans=spans)) == LEAN
        assert _shown(_deny("tier", table="orders"), _hit(spans=spans)) == LEAN
        assert _shown({}, _hit(spans=spans)) == CONTRACT_TEXT

    def test_spans_as_a_list_are_read_too(self):
        """A store that hands the field back parsed."""
        shown = _shown(_deny("tier"), _hit(spans=json.loads(CONTRACT_SPANS)))

        assert "gold" not in shown and "Lyon, FR" in shown

    def test_a_value_that_holds_the_marker_is_inside_its_span(self):
        awkward = f"a]{SAMPLED_VALUES_MARKER}b"
        text = f"Table: customers | Columns: tier:string{SAMPLED_VALUES_MARKER}{awkward}], city:string"
        start = len("Table: customers | Columns: tier:string")
        spans = json.dumps([["tier", start, start + len(SAMPLED_VALUES_MARKER) + len(awkward) + 1, True]])

        assert _shown(_deny("tier"), _hit(text, spans)) == "Table: customers | Columns: tier:string, city:string"
        assert _shown(_deny("city"), _hit(text, spans)) == text

    def test_a_text_that_names_no_table_is_treated_as_restricted(self):
        text = f"customers tier:string{SAMPLED_VALUES_MARKER}gold]"
        spans = json.dumps([["tier", len("customers tier:string"), len(text), True]])

        assert _shown(_deny("tier", table="orders"), _hit(text, spans, "customers tier")) == "customers tier"

    def test_an_embedded_text_that_holds_values_is_not_what_is_fallen_back_to(self):
        """The ingest writes it without values. One that holds them is cut to the table's name, also for a reader
        that was never told the grant."""
        with_values = f"Table: customers | Columns: tier{SAMPLED_VALUES_MARKER}gold]"

        assert _shown(_deny("tier"), _hit(spans=None, lean=with_values)) == "Table: customers"
        assert class_text(_hit(lean=with_values)) == "Table: customers"
        assert _shown(_deny("tier"), _hit(text="", spans=None, lean=with_values)) == "Table: customers"
        assert _shown({}, _hit(text="", spans=None, lean=with_values)) == with_values

    def test_a_document_without_an_embedded_text_falls_back_to_the_table_name(self):
        assert _shown(_deny("tier"), _hit(spans=None, lean="")) == "Table: customers"
