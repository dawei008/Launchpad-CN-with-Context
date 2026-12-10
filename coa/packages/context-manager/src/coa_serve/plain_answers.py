# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The sentences serve itself gives an asker, where a marker between layers would otherwise be the answer.

A writer and the layer that reads it agree on markers (``NOT_ANSWERABLE_FIELD:``),
and a marker is for that layer. When what it marks is the final answer, the asker
is given a sentence instead; the marker stays in the statement the trace record
keeps, where a manager reads how the answer came about.

The sentence is written in the question's language as far as serve can tell it
without asking a model: Chinese for a question written in Chinese, English for
every other one. Nothing here names a table or a column; the reason a writer gave
is quoted as the writer wrote it, and is redacted with the rest of the answer for
an asker who may not see the schema (``schema_visibility``).
"""

from __future__ import annotations

import re

from .tier2.strategy import (
    NOT_ANSWERABLE_FIELD,
    NOT_ANSWERABLE_MARKER_RE,
    NOT_ANSWERABLE_RANGE,
    NOT_ANSWERABLE_TABLE,
    NOT_ANSWERABLE_UNKNOWN,
)

_HAN_RE = re.compile(r"[一-鿿]")
# Kana and Hangul: a question that holds them is Japanese or Korean, whatever Han it also holds.
_KANA_OR_HANGUL_RE = re.compile(r"[぀-ヿ가-힯ᄀ-ᇿ]")

# ``result.metadata`` key: the kind of a writer's refusal that was given as a sentence.
NOT_ANSWERABLE_KEY = "notAnswerable"


def answers_in_chinese(question: str) -> bool:
    """Whether a sentence serve writes for this question is written in Chinese."""
    return bool(_HAN_RE.search(question)) and not _KANA_OR_HANGUL_RE.search(question)


# kind -> (English, Chinese). ``{reason}`` is what the writer said is missing, already in brackets or empty.
_NOT_ANSWERABLE = {
    NOT_ANSWERABLE_FIELD: (
        "The data here cannot answer this question: it has no field for what the question asks about{reason}. "
        "Questions about the fields the data does have can be answered.",
        "现有的数据答不了这个问题：数据里没有问题要的字段{reason}。数据里有的字段可以照常提问。",
    ),
    NOT_ANSWERABLE_RANGE: (
        "The data here cannot answer this question: what the question asks about lies outside what the data "
        "covers{reason}. Questions inside that range can be answered.",
        "现有的数据答不了这个问题：问到的范围在数据覆盖的范围之外{reason}。数据覆盖范围之内的可以照常提问。",
    ),
    NOT_ANSWERABLE_TABLE: (
        "The data here cannot answer this question: the table or view it asks about is not one this data domain "
        "can be asked about{reason}. Tables and views that are registered and approved here can be asked about.",
        "现有的数据答不了这个问题：问到的表或视图不在这个数据域可以提问的范围里{reason}。"
        "在这里登记并批准过的表和视图可以照常提问。",
    ),
    # A suffix serve does not know, or none: what the writer said, and nothing claimed about why.
    NOT_ANSWERABLE_UNKNOWN: (
        "The data here cannot answer this question{reason}. "
        "Questions about what this data domain holds can be answered.",
        "现有的数据答不了这个问题{reason}。这个数据域里有的内容可以照常提问。",
    ),
}

# The table sentence for an asker who is not shown the writer's reason (a grant that restricts
# tables or columns). It speaks of what that asker can ask about, so it is as true of a table that
# does not exist as of one the grant leaves out: which of the two it is, is not said.
_NOT_ANSWERABLE_TABLE_UNNAMED = (
    "The data here cannot answer this question: the table or view it asks about is not among those you can ask "
    "about. The tables and views you can ask about can be asked about as usual.",
    "现有的数据答不了这个问题：问到的表或视图不在你可以提问的范围里。你可以提问的表和视图可以照常提问。",
)


def not_answerable(kind: str, reason: str, question: str, *, reason_shown: bool = True) -> str:
    """The sentence for a writer's final refusal of ``kind``.

    With ``reason_shown`` the writer's ``reason`` is quoted in it. Without (an
    asker whose grant restricts tables or columns) nothing the writer wrote is: a
    reason names tables and columns, and saying of one that it is not there
    confirms whether it exists. A kind that is not one of ours gets the general
    sentence.
    """
    chinese = answers_in_chinese(question)
    if not reason_shown and kind == NOT_ANSWERABLE_TABLE:
        return _NOT_ANSWERABLE_TABLE_UNNAMED[1 if chinese else 0]
    # The writer often ends its sentence itself; inside the brackets that reads as a doubled stop.
    reason = " ".join(reason.split()).rstrip("。.") if reason_shown else ""
    if chinese and reason:
        reason = _in_chinese(reason)
    bracketed = (f"（{reason}）" if chinese else f" ({reason})") if reason else ""
    sentences = _NOT_ANSWERABLE.get(kind, _NOT_ANSWERABLE[NOT_ANSWERABLE_UNKNOWN])
    return sentences[1 if chinese else 0].format(reason=bracketed)


# The two refusals the prompts spell out, in English, around the words the writer is told to
# take from the question (``no <measure> field for <entity>``, ``<what was asked> is outside the
# data; <table> covers <range>``).
_FIELD_FRAME = re.compile(r"no\s+(?P<measure>.+?)\s+field\s+for\s+(?P<entity>.+)", re.IGNORECASE)
_RANGE_FRAME = re.compile(
    r"(?P<asked>.+?)\s+is\s+outside\s+the\s+data(?:\s*[;；,，]\s*(?P<table>\S+)\s+covers\s+(?P<span>.+))?",
    re.IGNORECASE,
)
_LATIN_WORD = re.compile(r"[A-Za-z]{2,}")


def _reads_as_chinese(words: str) -> bool:
    """Chinese, or no word in Latin letters at all (``2031``, ``2025-06``)."""
    return bool(_HAN_RE.search(words)) or not _LATIN_WORD.search(words)


def _in_chinese(reason: str) -> str:
    """A writer's reason as a Chinese sentence quotes it: the prompts' frames in Chinese, or nothing.

    The words inside a frame are the writer's (told to take them from the question); when they
    are English the reason is left out, and the sentence still says what kind of thing is
    missing. A reason in no frame is quoted when it holds Chinese, as the writer wrote it.
    """
    field = _FIELD_FRAME.fullmatch(reason)
    if field:
        measure, entity = field["measure"], field["entity"]
        return f"没有{entity}的{measure}" if _reads_as_chinese(measure) and _reads_as_chinese(entity) else ""
    out_of_range = _RANGE_FRAME.fullmatch(reason)
    if out_of_range:
        asked = out_of_range["asked"]
        if not _reads_as_chinese(asked):
            return ""
        text = f"{asked}{' ' if asked[-1].isascii() else ''}不在数据里"
        span = re.sub(r"\s+to\s+", " 至 ", out_of_range["span"] or "", flags=re.IGNORECASE)
        if span and not _LATIN_WORD.search(span):
            text += f"，{out_of_range['table']} 覆盖 {span}"
        return text
    return reason if _HAN_RE.search(reason) else ""


def without_writer_markers(text: str) -> str:
    """``text`` without a writer's marker in it, whatever its suffix; what followed a marker stays."""
    return NOT_ANSWERABLE_MARKER_RE.sub("", text) if text else text


# ``result.metadata`` key of an answer given because the data domain has nothing to answer from yet.
NOT_READY_KEY = "notReady"
# Its value for an asker who does not manage the data domain: no step is named.
NOT_READY = "not_ready"

# What a manager of the data domain is told, per missing step (``namespace_readiness.MissingStep``
# values): where the data domain stands and what to do next. (English, Chinese).
_NOT_READY_STEPS = {
    "no_source": (
        "This data domain cannot answer questions yet: no data source is connected to it. "
        "Next: connect a data source on the Data sources page, approve its tables, "
        "then induce the ontology and accept it.",
        "这个数据域还答不了问题：它还没有接入数据源。下一步：在“数据源”页接入数据源，批准它的表，再归纳本体并接受。",
    ),
    "not_scanned": (
        "This data domain cannot answer questions yet: its data source has not been scanned to the end. "
        "Next: wait for the scan to finish (start it again on the Data sources page if it failed), "
        "approve the tables it finds, then induce the ontology and accept it.",
        "这个数据域还答不了问题：它的数据源还没有扫描完。"
        "下一步：等扫描完成（扫描失败的话在“数据源”页重新扫描），批准扫描出来的表，再归纳本体并接受。",
    ),
    "not_approved": (
        "This data domain cannot answer questions yet: its data source has been scanned, "
        "and its tables are not approved. "
        "Next: review and approve the tables on the Data sources page, then induce the ontology and accept it.",
        "这个数据域还答不了问题：它的数据源已经扫描，表还没有批准。"
        "下一步：在“数据源”页审核并批准表，再归纳本体并接受。",
    ),
    "no_ontology": (
        "This data domain cannot answer questions yet: it has no ontology. Its data source is approved, "
        "and an ontology has not been induced from it, or the induced one has not been accepted. "
        "Next: induce the ontology on the Ontology page and accept it.",
        "这个数据域还答不了问题：它还没有本体。数据源已经批准，本体还没有归纳，或者归纳出来的还没有接受。"
        "下一步：在“本体”页归纳本体并接受。",
    ),
}
_NOT_READY_ASK_A_MANAGER = (
    "This data domain is not ready for questions yet. Please contact the people who manage it.",
    "这个数据域还没有准备好，请联系数据域的管理者。",
)


def not_ready(step: str, question: str, *, manager: bool) -> str:
    """The answer to a question asked of a data domain that has nothing published yet.

    A manager of the data domain reads which step is missing and what to do next.
    Anybody else reads that it is not ready and whom to ask: nothing about its
    sources, which that asker may not be able to see.
    """
    sentences = _NOT_READY_STEPS[step] if manager else _NOT_READY_ASK_A_MANAGER
    return sentences[1 if answers_in_chinese(question) else 0]
