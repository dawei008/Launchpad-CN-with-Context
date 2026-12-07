# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the parsing of lexical-graph fact values (``fact_parsing``)."""

import pytest
from coa_ontology.inducer.unstructured.stores.fact_parsing import (
    _extract_spc_predicate_complement,
    _extract_spo_predicate,
    _is_caseless_predicate_word,
    _is_predicate_word,
    _strip_object_suffix,
    _strip_subject_prefix,
)
from coa_ontology.inducer.unstructured.stores.protocol import FactRecord

pytestmark = pytest.mark.unit


class TestStripSubjectPrefix:
    """``_strip_subject_prefix`` does case-insensitive prefix removal."""

    def test_exact_case_match(self):
        assert _strip_subject_prefix("company AUDITS Apple", "company") == "AUDITS Apple"

    def test_case_insensitive_match(self):
        # The lexical graph mixes "company" / "Company".
        assert _strip_subject_prefix("Company AUDITS Apple", "company") == "AUDITS Apple"
        assert _strip_subject_prefix("company AUDITS Apple", "Company") == "AUDITS Apple"

    def test_multiword_subject(self):
        assert (
            _strip_subject_prefix(
                "Internal Revenue Service AUDITS Company",
                "Internal Revenue Service",
            )
            == "AUDITS Company"
        )

    def test_no_match_returns_unchanged(self):
        # Defensive: extraction drift means subject isn't always at
        # the start.
        assert _strip_subject_prefix("PAID Company", "Awardee") == "PAID Company"

    def test_strips_following_whitespace(self):
        assert _strip_subject_prefix("company    AUDITS", "company") == "AUDITS"


class TestStripObjectSuffix:
    """``_strip_object_suffix`` does case-insensitive suffix removal."""

    def test_exact_case_match(self):
        assert _strip_object_suffix("AUDITS Apple", "Apple") == "AUDITS"

    def test_case_insensitive_match(self):
        assert _strip_object_suffix("EMPLOYED BY Company", "company") == "EMPLOYED BY"

    def test_no_match_returns_unchanged(self):
        assert _strip_object_suffix("AUDITS Apple", "Microsoft") == "AUDITS Apple"

    def test_strips_preceding_whitespace(self):
        assert _strip_object_suffix("AUDITS    Apple", "Apple") == "AUDITS"


class TestIsPredicateWord:
    """``_is_predicate_word`` distinguishes predicate phrase tokens
    (UPPERCASE content words and curated connectors) from complement
    tokens (lowercase, mixed case, pure numbers)."""

    @pytest.mark.parametrize(
        "tok",
        [
            "AUDITS",
            "PAYS",
            "EMPLOYED",
            "PARTICIPATES_IN",
            "INDICATOR",
            "RESPONSIBLE",
            "RESTRICTED",
            "TIME",
            "PERIOD",
            "SIGNIFICANCE",
        ],
    )
    def test_uppercase_content_words_qualify(self, tok):
        assert _is_predicate_word(tok)

    @pytest.mark.parametrize(
        "tok",
        ["OF", "IN", "ON", "TO", "BY", "FOR", "WITH", "AS", "AT"],
    )
    def test_curated_connectors_qualify(self, tok):
        assert _is_predicate_word(tok)

    @pytest.mark.parametrize(
        "tok",
        [
            "company",  # lowercase
            "Apple",  # mixed case (proper noun)
            "first",  # lowercase
            "fiscal",  # lowercase
            "2024",  # pure numeric
            "April",  # mixed case
            "the",  # lowercase
        ],
    )
    def test_complement_tokens_do_not_qualify(self, tok):
        assert not _is_predicate_word(tok)

    def test_empty_string(self):
        assert not _is_predicate_word("")

    def test_punctuation_only(self):
        assert not _is_predicate_word("...")

    def test_punctuation_stripped_around(self):
        # Trailing punctuation doesn't disqualify the token.
        assert _is_predicate_word("AUDITS,")
        assert _is_predicate_word("(EMPLOYED)")


class TestExtractSpoPredicate:
    """``_extract_spo_predicate`` recovers the predicate phrase from
    SPO fact values."""

    def test_basic_single_word_predicate(self):
        assert (
            _extract_spo_predicate(
                "Awardee EMPLOYED BY Company",
                "Awardee",
                "company",
            )
            == "EMPLOYED BY"
        )

    def test_single_word_predicate(self):
        assert (
            _extract_spo_predicate(
                "Internal Revenue Service AUDITS Company",
                "Internal Revenue Service",
                "company",
            )
            == "AUDITS"
        )

    def test_multiword_predicate(self):
        assert (
            _extract_spo_predicate(
                "Gaming GPUs POTENTIAL IMPACT ON DEMAND FOR company",
                "Gaming GPUs",
                "company",
            )
            == "POTENTIAL IMPACT ON DEMAND FOR"
        )

    def test_subject_case_drift(self):
        """Subject as ``company`` in the fact, ``Company`` in the
        entity record (or vice versa) — case-insensitive match handles
        this."""
        assert _extract_spo_predicate("Company AUDITS Apple", "company", "Apple") == "AUDITS"

    def test_object_case_drift(self):
        assert (
            _extract_spo_predicate(
                "Awardee EMPLOYED BY Company",
                "Awardee",
                "Company",  # exact case
            )
            == "EMPLOYED BY"
        )

    def test_falls_back_when_subject_doesnt_match(self):
        """Without a matching subject prefix, the input minus the object suffix is returned."""
        assert _extract_spo_predicate("PAID Company", "Awardee", "Company") == "PAID"


class TestExtractSpcPredicateComplement:
    """``_extract_spc_predicate_complement`` splits SPC fact values
    into a predicate phrase and a complement using the
    "leading uppercase tokens" heuristic."""

    def test_predicate_with_connectors(self):
        assert _extract_spc_predicate_complement(
            "company INDICATOR OF IMPAIRMENT decline in stock price",
            "company",
        ) == (
            "INDICATOR OF IMPAIRMENT",
            "decline in stock price",
        )

    def test_predicate_with_descriptive_modifier(self):
        # "DESCRIPTION" alone — single-token predicate, complement
        # follows.
        assert _extract_spc_predicate_complement(
            "company DESCRIPTION leading global software and device maker",
            "company",
        ) == (
            "DESCRIPTION",
            "leading global software and device maker",
        )

    def test_predicate_only_no_complement_returns_none(self):
        """If every token is a predicate word, the complement is
        None (Rule 4 will skip the fact)."""
        assert _extract_spc_predicate_complement(
            "Awardee ACKNOWLEDGES",
            "Awardee",
        ) == ("ACKNOWLEDGES", None)

    def test_empty_fact_value_after_subject_strip(self):
        assert _extract_spc_predicate_complement("Awardee", "Awardee") == ("", None)

    def test_complement_starting_with_number(self):
        assert _extract_spc_predicate_complement(
            "Apple FOUNDED 1976",
            "Apple",
        ) == ("FOUNDED", "1976")

    def test_complement_with_mixed_case_in_middle(self):
        assert _extract_spc_predicate_complement(
            "company RISK orders to stop noncompliant activity",
            "company",
        ) == (
            "RISK",
            "orders to stop noncompliant activity",
        )

    def test_real_dev_graph_examples(self):
        """End-to-end examples of fact values as a lexical graph holds them."""
        cases = [
            (
                "Short-term lease expenses TIME PERIOD first half of fiscal year 2024",
                "Short-term lease expenses",
                ("TIME PERIOD", "first half of fiscal year 2024"),
            ),
            (
                "Short-term lease expenses SIGNIFICANCE not significant",
                "Short-term lease expenses",
                ("SIGNIFICANCE", "not significant"),
            ),
            (
                "downstream users RESTRICTED ON resale",
                "downstream users",
                ("RESTRICTED ON", "resale"),
            ),
            (
                "industry security expectations DESCRIBED BY evolving",
                "industry security expectations",
                ("DESCRIBED BY", "evolving"),
            ),
            (
                "company RESPONSIBLE FOR hardware defects",
                "company",
                ("RESPONSIBLE FOR", "hardware defects"),
            ),
            (
                "company RISK significant expenses from safety alerts",
                "company",
                ("RISK", "significant expenses from safety alerts"),
            ),
            (
                "Company HAS ALLOWANCE income tax contingencies",
                "company",
                ("HAS ALLOWANCE", "income tax contingencies"),
            ),
            (
                "Company ALLOWANCE STATUS adequate",
                "company",
                ("ALLOWANCE STATUS", "adequate"),
            ),
            (
                "company INDICATOR OF IMPAIRMENT decline in stock price and market capitalization",
                "company",
                (
                    "INDICATOR OF IMPAIRMENT",
                    "decline in stock price and market capitalization",
                ),
            ),
        ]
        for fact_value, subject, expected in cases:
            result = _extract_spc_predicate_complement(fact_value, subject)
            assert result == expected, (
                f"Mismatch for {fact_value!r} (subject={subject!r}):\n  expected: {expected}\n  actual:   {result}"
            )


class TestCaselessPredicates:
    """Predicates in a script without case (Japanese, Chinese, Korean).

    A caseless predicate is the first token of the fact value after the
    subject, so such SPC facts still yield a datatype property.
    """

    @pytest.mark.parametrize(
        ("fact_value", "subject", "expected"),
        [
            ("プレス機 KX-7 点検周期 30日", "プレス機 KX-7", ("点検周期", "30日")),
            ("設備 担当者 田中", "設備", ("担当者", "田中")),
            ("プレス機 KX-7 設置場所 第二工場", "プレス機 KX-7", ("設置場所", "第二工場")),
            ("プレス機 KX-7 点検_周期 30 日", "プレス機 KX-7", ("点検_周期", "30 日")),
            ("压力机 安装位置 第二工厂", "压力机", ("安装位置", "第二工厂")),
            ("프레스기 설치_장소 제2공장", "프레스기", ("설치_장소", "제2공장")),
            # Full-width punctuation around the predicate is not part of it.
            ("設備 「担当者」 田中", "設備", ("担当者", "田中")),
        ],
    )
    def test_caseless_predicate_is_the_first_token(self, fact_value, subject, expected):
        assert _extract_spc_predicate_complement(fact_value, subject) == expected

    def test_caseless_predicate_without_complement(self):
        # Same contract as an English predicate-only fact: Rule 4 skips it.
        assert _extract_spc_predicate_complement("設備 稼働中", "設備") == ("稼働中", None)

    def test_uppercase_latin_predicate_after_japanese_subject_is_unchanged(self):
        assert _extract_spc_predicate_complement("プレス機 KX-7 INSPECTION_CYCLE 30日", "プレス機 KX-7") == (
            "INSPECTION_CYCLE",
            "30日",
        )

    def test_quantity_is_not_a_predicate(self):
        # Starts with a digit, so it is the complement, not a predicate.
        assert _extract_spc_predicate_complement("設備 30日", "設備") == ("", "30日")

    def test_english_complement_after_uppercase_predicate_is_unchanged(self):
        # A caseless token only starts a predicate; after an uppercase
        # predicate it is complement.
        assert _extract_spc_predicate_complement("company LOCATION 東京", "company") == ("LOCATION", "東京")

    @pytest.mark.parametrize(
        ("fact_value", "expected"),
        [
            ("設備 担当者A 田中", ("担当者A", "田中")),
            # A caseless token after it is complement, as after any uppercase predicate.
            ("設備 担当者A 点検 田中", ("担当者A", "点検 田中")),
            # A further uppercase token joins the predicate, as in English.
            ("設備 担当者A B 田中", ("担当者A B", "田中")),
        ],
    )
    def test_caseless_with_uppercase_latin_suffix_is_uppercase_predicate(self, fact_value, expected):
        # ``"担当者A".isupper()`` is True because ``A`` is its only cased
        # letter, so the token keeps the existing uppercase rule.
        assert _is_caseless_predicate_word("担当者A") is False
        assert _extract_spc_predicate_complement(fact_value, "設備") == expected

    @pytest.mark.parametrize(
        ("tok", "expected"),
        [
            ("点検周期", True),
            ("担当者", True),
            ("点検_周期", True),
            ("설치_장소", True),
            ("安装位置", True),
            ("「担当者」", True),
            ("30日", False),
            ("KX-7", False),
            ("Company", False),
            ("AUDITS", False),
            ("", False),
            ("、。", False),
        ],
    )
    def test_is_caseless_predicate_word(self, tok, expected):
        assert _is_caseless_predicate_word(tok) is expected

    def test_japanese_spc_fact_yields_a_datatype_property(self):
        """End to end through Rule 4: the parsed fact becomes a Japanese property."""
        from coa_ontology.inducer.unstructured.services.induction_rules import induce_datatype_properties
        from coa_ontology.inducer.unstructured.services.iri_resolver import InMemoryIRIResolver
        from rdflib import OWL, RDF, RDFS, Literal

        predicate, complement = _extract_spc_predicate_complement("プレス機 KX-7 点検周期 30日", "プレス機 KX-7")
        fact = FactRecord(
            subject_value="プレス機 KX-7",
            subject_class="設備",
            predicate=predicate,
            object_value=None,
            object_class=None,
            complement=complement,
        )
        resolver = InMemoryIRIResolver(namespace="n1", ontology_name="unstructured")
        graph = induce_datatype_properties(
            facts=[fact],
            class_iris={"設備": resolver.resolve("設備", "class")},
            iri_resolver=resolver,
            namespace_language="ja",
        )
        properties = list(graph.subjects(RDF.type, OWL.DatatypeProperty))
        assert len(properties) == 1, graph.serialize(format="turtle")
        labels = list(graph.objects(properties[0], RDFS.label))
        assert Literal("点検周期", lang="ja") in labels, labels
