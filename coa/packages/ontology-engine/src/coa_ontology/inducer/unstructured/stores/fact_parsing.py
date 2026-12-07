# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Parsing of ``__Fact__`` values in a graphrag-toolkit lexical graph.

A fact node carries one ``value`` string, ``"<subject> <PREDICATE PHRASE>
<object or complement>"``; the functions here recover the predicate (and, for
subject-predicate-complement facts, the complement) from it. They are used by
:class:`~coa_ontology.inducer.unstructured.stores.ndb_lexical.NeptuneDatabaseLexicalStore`.
"""

from __future__ import annotations

# ── Fact value parsing ─────────────────────────────────────────────────
#
# The graphrag-toolkit lexical graph stores each ``__Fact__`` node with
# a single ``value`` property holding the full fact string formatted
# as ``"<subject_value> <PREDICATE_PHRASE> <object_or_complement>"``.
# There is no separate ``predicate`` or ``complement`` field on the
# node — they have to be parsed out of ``value``. The two helpers
# below implement that parsing.
#
# Why these heuristics work:
#
# 1. The graphrag-toolkit's extraction prompt asks the LLM to format
#    facts as Subject + UPPERCASE_PREDICATE + Object/Complement, and
#    the LLM follows that convention in practice (verified against a
#    populated development graph: 100% of the 20 sampled SPO facts
#    and 20 sampled SPC facts followed this shape).
#
# 2. For SPO facts the object value is also stored on the
#    ``__Entity__`` node connected via ``__OBJECT__``, so we can
#    deterministically strip both the subject prefix AND the object
#    suffix to recover the predicate phrase exactly. The case-only
#    drift the LLM occasionally introduces (``"company"`` vs
#    ``"Company"``) is handled with a case-insensitive match.
#
# 3. For SPC facts no separate object exists, so we fall back to a
#    "longest leading uppercase-words run" heuristic: predicates
#    like ``"TIME PERIOD"`` or ``"INDICATOR OF IMPAIRMENT"`` are
#    consistently uppercase (with a small set of allowed connector
#    tokens — ``OF``, ``IN``, ``ON``, ``TO``, ``BY``, ``FOR``,
#    ``WITH``, ``AS``, ``AT``, ``AND``), and complements like
#    ``"first half of fiscal year 2024"`` are mixed-case starting
#    with a lowercase letter or a number. This is a heuristic and
#    can fail for edge cases (e.g. an all-uppercase complement like
#    ``"USA"``); when it fails, the function returns the entire
#    post-subject string as the predicate and ``None`` for the
#    complement, and Rule 4 will skip the fact.
#
# These parsing rules live here in the store rather than in the
# induction pipeline because the parsing is specific to how the
# graphrag-toolkit encodes facts. A different lexical-graph backend
# might store predicate / complement as separate properties; in
# that case the corresponding store implementation can populate
# ``FactRecord`` directly.

# Stopwords / connectors allowed inside a predicate phrase between
# uppercase content words. These are ALL-CAPS in the lexical graph's
# extraction format. The set is curated from observation of the
# dev graph; expand cautiously (over-permissive entries cause the
# heuristic to swallow part of the complement).
_PREDICATE_CONNECTORS: frozenset[str] = frozenset(
    {
        "OF",
        "IN",
        "ON",
        "TO",
        "BY",
        "FOR",
        "WITH",
        "AS",
        "AT",
        "AND",
        "OR",
        "FROM",
        "INTO",
        "ABOUT",
        "OVER",
        "UNDER",
        "THE",
        "A",
        "AN",
    }
)


def _strip_subject_prefix(fact_value: str, subject_value: str) -> str:
    """Strip the subject prefix from the start of ``fact_value``.

    Performs a case-insensitive prefix match. If the prefix doesn't
    match (e.g. extraction drift), returns ``fact_value`` unchanged.
    Whitespace immediately following the prefix is stripped.

    Examples::

        >>> _strip_subject_prefix("company AUDITS", "company")
        'AUDITS'
        >>> _strip_subject_prefix("Company AUDITS", "company")
        'AUDITS'
        >>> _strip_subject_prefix("AUDITS", "company")
        'AUDITS'
    """
    if fact_value.lower().startswith(subject_value.lower()):
        return fact_value[len(subject_value) :].lstrip()
    return fact_value


def _strip_object_suffix(remainder: str, object_value: str) -> str:
    """Strip the object suffix from the end of ``remainder``.

    Performs a case-insensitive suffix match. If the suffix doesn't
    match, returns ``remainder`` unchanged. Whitespace immediately
    preceding the suffix is stripped.
    """
    if remainder.lower().endswith(object_value.lower()):
        return remainder[: -len(object_value)].rstrip()
    return remainder


def _is_predicate_word(token: str) -> bool:
    """Return True iff ``token`` looks like part of a predicate phrase.

    A token belongs to a predicate phrase if it is either:

    - all-uppercase content (e.g. ``"AUDITS"``, ``"PAYS"``,
      ``"PARTICIPATES_IN"``, ``"INDICATOR"``); OR
    - one of the curated connector words in ``_PREDICATE_CONNECTORS``,
      written in UPPERCASE in the source (e.g. ``"OF"``, ``"FOR"``,
      ``"BY"``). A lowercase ``"of"`` or ``"the"`` belongs to the
      complement, not the predicate — predicates are conventionally
      ALL-CAPS in the lexical graph's extraction format.

    Pure numeric tokens (``"42"``) and tokens with mixed case
    (``"Company"``, ``"first"``) do NOT count — those start the
    complement. Tokens with internal punctuation are stripped of
    surrounding punctuation before the check.
    """
    if not token:
        return False
    # Strip surrounding punctuation but keep internal underscores
    # (predicates like ``RESPONSIBLE_FOR`` are valid).
    stripped = token.strip(",.;:()[]{}\"'")
    if not stripped:
        return False
    # Source must be UPPERCASE (predicates are ALL-CAPS by convention).
    # A lowercase "the" or "of" is part of the complement, not the
    # predicate.
    if not stripped.isupper():
        return False
    if stripped in _PREDICATE_CONNECTORS:
        return True
    # All-uppercase content word — qualify if it has at least one
    # alpha char (so we don't classify ``"123"`` as a predicate word).
    return any(ch.isalpha() for ch in stripped)


# Punctuation stripped from around a caseless predicate token. CJK text uses
# full-width marks, which the ASCII set in ``_is_predicate_word`` does not cover.
_CASELESS_TOKEN_PUNCTUATION = ",.;:()[]{}\"'、。，．；：（）［］｛｝「」『』【】〈〉《》"


def _is_caseless_predicate_word(token: str) -> bool:
    """Return True iff ``token`` can be a predicate in a script without case.

    The extraction prompt asks for predicates in uppercase, and for a
    namespace in another language it tells the model that uppercase applies
    only to letters that have case and that an underscore stands where the
    name would contain a space. A Japanese, Chinese or Korean predicate such
    as ``点検周期`` therefore arrives as one token with no cased letter, and
    ``str.isupper()`` is False for it, so ``_is_predicate_word`` cannot
    accept it.

    A token qualifies when it starts with a letter and contains no cased
    letter at all. Starting with a letter keeps quantities like ``30日``
    out. A token with any cased letter (``KX-7``, ``Company``) is left to
    ``_is_predicate_word``.
    """
    stripped = token.strip(_CASELESS_TOKEN_PUNCTUATION)
    if not stripped or not stripped[0].isalpha():
        return False
    return not any(ch.isupper() or ch.islower() for ch in stripped)


def _extract_spo_predicate(fact_value: str, subject_value: str, object_value: str) -> str:
    """Recover the predicate phrase from an SPO fact's ``value``.

    Strips both the subject prefix and the object suffix
    (case-insensitive) and returns the trimmed remainder. Falls
    back to ``fact_value`` (or the post-subject remainder) when
    the prefix/suffix doesn't match cleanly.

    Examples::

        >>> _extract_spo_predicate(
        ...     "Awardee EMPLOYED BY Company", "Awardee", "company"
        ... )
        'EMPLOYED BY'
        >>> _extract_spo_predicate(
        ...     "Internal Revenue Service AUDITS Company",
        ...     "Internal Revenue Service",
        ...     "company",
        ... )
        'AUDITS'
    """
    after_subj = _strip_subject_prefix(fact_value, subject_value)
    predicate = _strip_object_suffix(after_subj, object_value)
    return predicate.strip()


def _extract_spc_predicate_complement(fact_value: str, subject_value: str) -> tuple[str, str | None]:
    """Recover ``(predicate, complement)`` from an SPC fact's ``value``.

    Strategy:

    1. Strip the subject prefix.
    2. Walk the remaining tokens left-to-right. Tokens that pass
       :func:`_is_predicate_word` belong to the predicate; the first
       token that fails ends the predicate phrase. Everything from
       there to the end of the string is the complement.
    3. In a script without case, the first token is the whole predicate
       when it passes :func:`_is_caseless_predicate_word`, and the rest is
       the complement.

    Returns ``(predicate, None)`` when the heuristic finds zero
    predicate words (e.g. the LLM output didn't follow the
    expected format) — Rule 4 will skip such facts.

    Examples::

        >>> _extract_spc_predicate_complement(
        ...     "Short-term lease expenses TIME PERIOD first half of fiscal year 2024",
        ...     "Short-term lease expenses",
        ... )
        ('TIME PERIOD', 'first half of fiscal year 2024')
        >>> _extract_spc_predicate_complement(
        ...     "company INDICATOR OF IMPAIRMENT decline in stock price",
        ...     "company",
        ... )
        ('INDICATOR OF IMPAIRMENT', 'decline in stock price')
        >>> _extract_spc_predicate_complement(
        ...     "downstream users RESTRICTED ON resale",
        ...     "downstream users",
        ... )
        ('RESTRICTED ON', 'resale')
    """
    after_subj = _strip_subject_prefix(fact_value, subject_value)
    tokens = after_subj.split()
    if not tokens:
        return "", None

    predicate_tokens: list[str] = []
    for i, tok in enumerate(tokens):
        if not predicate_tokens and _is_caseless_predicate_word(tok):
            # A caseless script has no uppercase to mark where the predicate
            # ends, and its complement is often caseless too (``担当者 田中``).
            # The prompt joins a multi-word name with underscores, so the
            # predicate is this one token and the rest is the complement.
            complement = " ".join(tokens[i + 1 :]).strip()
            return tok.strip(_CASELESS_TOKEN_PUNCTUATION), complement or None
        if _is_predicate_word(tok):
            predicate_tokens.append(tok)
        else:
            # First non-predicate word marks the start of the
            # complement.
            complement = " ".join(tokens[i:]).strip()
            predicate = " ".join(predicate_tokens).strip()
            return predicate, complement or None

    # All tokens looked like predicate words — no complement.
    predicate = " ".join(predicate_tokens).strip()
    return predicate, None
