# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The ingest says where each column's sampled values lie in the class text it stores.

Sampled values are data. The serve runtime takes the values of a column a
caller's grant denies out of the text before a writer sees it
(``coa_serve/tier2/sampled_values.py``). It can only do that exactly when it is
told where each block is: a value or a comment may hold a comma, a bracket, or
the words of the block itself.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from coa_common.constants import SAMPLED_VALUES_MARKER, VOCAB_URI
from rdflib import OWL, RDF, RDFS, XSD, Graph, Literal, Namespace

pytestmark = pytest.mark.unit

SCL = Namespace(VOCAB_URI)
EX = Namespace("http://example.org/ontology#")

# The document both sides are tested against: this file checks that the ingest writes
# it, ``context-manager/tests/unit/test_sampled_values.py`` that serve reads it.
CONTRACT_TEXT = (
    "Table: customers | Columns: id:integer, tier:string allowed values: [gold], "
    "city:string allowed values: [Lyon, FR], name:string"
)
CONTRACT_SPANS = '[["tier", 51, 74, true], ["city", 87, 114, true]]'


def _column(g: Graph, cls, name: str, dtype=XSD.string, values: tuple[str, ...] = (), comment: str = ""):
    prop = EX[f"{cls.split('#')[-1]}_{name}"]
    g.add((prop, RDF.type, OWL.DatatypeProperty))
    g.add((prop, RDFS.domain, cls))
    g.add((prop, RDFS.label, Literal(name)))
    g.add((prop, RDFS.range, dtype))
    if comment:
        g.add((prop, RDFS.comment, Literal(comment)))
    for value in values:
        g.add((prop, SCL.distinctValues, Literal(value)))
    return prop


def _mapped(cls, props) -> tuple[dict[str, str], dict[str, str]]:
    """What the R2RML says of an induced table: the class is the table, each property the column of its label."""
    return {str(cls): "customers"}, {str(prop): str(prop).rsplit("_", 1)[-1] for prop in props}


def _stored(g: Graph, cls, props, physical_names=None) -> list[dict]:
    from coa_ontology.catalog.ingest import _accumulate_embeddings

    store = MagicMock()
    store.store_embeddings_batch.side_effect = lambda items: items
    with patch("coa_ontology.bedrock_embeddings.BedrockEmbeddingClient") as bedrock_cls:
        bedrock = MagicMock()
        bedrock.model_id = "test-embed"
        bedrock.embed_texts.side_effect = lambda texts: [[0.1] * 8 for _ in texts]
        bedrock_cls.return_value = bedrock
        _accumulate_embeddings(
            vector_store=store,
            graph=g,
            ontology_id=str(EX),
            classes={cls},
            obj_props=set(),
            dt_props=set(props),
            namespace="ns",
            physical_names=_mapped(cls, props) if physical_names is None else physical_names,
        )
    return store.store_embeddings_batch.call_args.args[0]


def _class_item(items: list[dict]) -> dict:
    (item,) = [i for i in items if i["entity_type"] == "class"]
    return item


def _customers() -> tuple[Graph, object, list]:
    g = Graph()
    cls = EX.Customers
    g.add((cls, RDF.type, OWL.Class))
    g.add((cls, RDFS.label, Literal("customers")))
    props = [
        _column(g, cls, "id", XSD.integer),
        _column(g, cls, "tier", values=("gold",)),
        _column(g, cls, "city", values=("Lyon, FR",)),
        _column(g, cls, "name"),
    ]
    return g, cls, props


def test_the_document_is_the_one_serve_is_tested_against():
    item = _class_item(_stored(*_customers()))

    assert item["context_text"] == CONTRACT_TEXT
    assert item["context_value_spans"] == CONTRACT_SPANS


def test_each_span_is_exactly_one_columns_values_block():
    item = _class_item(_stored(*_customers()))
    text = item["context_text"]

    blocks = {column: text[start:end] for column, start, end, _ in json.loads(item["context_value_spans"])}

    assert blocks == {
        "tier": f"{SAMPLED_VALUES_MARKER}gold]",
        "city": f"{SAMPLED_VALUES_MARKER}Lyon, FR]",
    }


@pytest.mark.parametrize(
    "awkward",
    [
        "a], secret:string allowed values: [b",
        "x, y:string",
        "] | Columns: z:string allowed values: [",
        "[[]]",
        "逗号，和 allowed values: [括号]",
    ],
)
def test_a_value_or_a_comment_that_looks_like_the_text_does_not_move_a_span(awkward):
    g = Graph()
    cls = EX.Customers
    g.add((cls, RDF.type, OWL.Class))
    g.add((cls, RDFS.label, Literal("customers")))
    g.add((cls, RDFS.comment, Literal(f"described with {awkward}")))
    props = [
        _column(g, cls, "id", XSD.integer, comment=f"note {awkward}"),
        _column(g, cls, "tier", values=(awkward,), comment=awkward),
        _column(g, cls, "status", values=("open",)),
    ]

    item = _class_item(_stored(g, cls, props))
    text = item["context_text"]
    spans = json.loads(item["context_value_spans"])

    assert [column for column, _, _, _ in spans] == ["tier", "status"]
    assert text[spans[0][1] : spans[0][2]] == f"{SAMPLED_VALUES_MARKER}{awkward}]"
    assert text[spans[1][1] : spans[1][2]] == f"{SAMPLED_VALUES_MARKER}open]"
    # Taking the denied column's block out leaves the other column's values and every column name.
    without_tier = text[: spans[0][1]] + text[spans[0][2] :]
    assert f"status:string{SAMPLED_VALUES_MARKER}open]" in without_tier
    assert "tier:string" in without_tier


@pytest.mark.parametrize(
    ("names", "mapped"),
    [
        ("both", {"tier": True, "city": True}),
        ("no r2rml", {"tier": False, "city": False}),
        ("the class is not mapped to one table", {"tier": False, "city": False}),
        ("one property is not mapped to one column", {"tier": False, "city": True}),
    ],
)
def test_a_span_says_whether_its_names_are_the_mapped_ones(names, mapped):
    """A grant is written in physical names. A name that fell back to the OWL label cannot be matched against it."""
    g, cls, props = _customers()
    tables, columns = _mapped(cls, props)
    if names == "no r2rml":
        tables, columns = {}, {}
    elif names == "the class is not mapped to one table":
        tables = {}
    elif names == "one property is not mapped to one column":
        columns = {prop: column for prop, column in columns.items() if column != "tier"}

    item = _class_item(_stored(g, cls, props, physical_names=(tables, columns)))

    assert {column: physical for column, _, _, physical in json.loads(item["context_value_spans"])} == mapped


def test_a_table_without_sampled_values_carries_no_spans():
    g = Graph()
    cls = EX.Orders
    g.add((cls, RDF.type, OWL.Class))
    g.add((cls, RDFS.label, Literal("orders")))
    props = [_column(g, cls, "id", XSD.integer)]

    items = _stored(g, cls, props)

    assert all("context_value_spans" not in item for item in items)


def test_the_embedded_text_never_holds_a_value():
    """What serve falls back to when it cannot tell whose values a text holds."""
    item = _class_item(_stored(*_customers()))

    assert "gold" not in item["text"] and "Lyon" not in item["text"]
    assert {"id", "tier", "city", "name"} <= set(item["text"].replace(",", " ").split())


def test_the_store_writes_the_spans_into_the_index_document():
    from coa_ontology.stores.opensearch_vector import OpenSearchVectorStore

    store = OpenSearchVectorStore.__new__(OpenSearchVectorStore)
    store.dimensions = 8
    item = {**_class_item(_stored(*_customers())), "vector": [0.1] * 8, "embedding_type": "lexical"}

    doc = store._doc_from(item, "ns")

    assert doc["context_value_spans"] == CONTRACT_SPANS
    assert doc["context_text"] == CONTRACT_TEXT
