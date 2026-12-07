# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""How a name written in a statement is compared with a name in a grant.

The firewall decides from the text of a statement; the engine decides which
column the text names. The two must not disagree in the direction "the firewall
reads another column, the engine reads the denied one". Engines differ:

* Trino / Athena resolve a column with Java's ``equalsIgnoreCase``: the long s
  (``ſsn``) and the dotless i (``ıd``) name ``ssn`` and ``id``;
* PostgreSQL compares bytes after lower-casing ASCII, and cuts a name at 63 bytes;
* MySQL and SQL Server compare by a collation, which can ignore case, accents,
  width (``ｓｓｎ``), kana type, trailing blanks, and characters it has no weight
  for.

So a grant's ``columnDenylist`` is matched in three readings:

1. the lower-cased name;
2. the folded name (:func:`fold_identifier`): compatibility forms, case, accents,
   blanks at either end and invisible characters removed. Wider than what any one
   engine does, on every engine;
3. where the engine compares by collation (:class:`IdentifierComparison`), a name
   that is not plain as written (:func:`is_plain`) cannot be told apart from a
   denied one at all, and the statement is refused.

Every executor and direct-engine adapter declares which comparison its engine
makes. The firewall takes the strictest of the engines a statement of the
namespace can reach, and the strict rule when nobody told it.
"""

from __future__ import annotations

import inspect
import re
import unicodedata
from enum import StrEnum
from typing import Any

# PostgreSQL keeps the first 63 bytes of a longer name: a name of 64 bytes can be a
# denied column of 63. No engine served here takes less, so a longer name is not
# compared at all.
MAX_COMPARABLE_BYTES = 63

# Marks, format characters, controls, surrogates, private use, unassigned: what a
# collation gives no weight, and what a reader does not see.
_DROPPED_CATEGORIES = frozenset({"Mn", "Mc", "Me", "Cf", "Cc", "Cs", "Co", "Cn"})

# Letters, digits and the underscore of ASCII, and the ideographs every collation
# version has known since Unicode 1.1. Anything else (a blank inside the name,
# punctuation, ``$``, a letter with a stroke such as ``ø`` that an accent-insensitive
# collation reads as its base letter, a script whose collation rules were not looked
# at, a character a collation version has no weight for) is not plain.
_PLAIN_RE = re.compile(r"[a-z0-9_一-龥]+")


class IdentifierComparison(StrEnum):
    """How an engine decides whether two names are the same column or table."""

    # Equal after case mapping at most: Trino / Athena (Java ``equalsIgnoreCase``),
    # PostgreSQL (bytes). Two names whose folds differ are two names.
    BY_CASE = "by_case"
    # The database's collation decides. Two names whose folds differ may still be one.
    BY_COLLATION = "by_collation"


def fold_identifier(name: Any) -> str:
    """``name`` as it is compared with a denied name: the widest reading any engine here makes of it.

    Compatibility forms (full-width, ligatures, the long s) become their plain
    characters, case is folded (``ß`` is ``ss``), accents and other marks are dropped
    (``İ`` is ``i``), the dotless ``ı`` is ``i``, invisible characters are removed,
    blanks at either end are cut. Repeated until nothing changes, so the result does
    not depend on the order of those steps.
    """
    text = str(name)
    for _ in range(8):
        folded = unicodedata.normalize("NFKC", text).casefold()
        folded = unicodedata.normalize("NFKD", folded)
        folded = "".join(ch for ch in folded if unicodedata.category(ch) not in _DROPPED_CATEGORIES)
        folded = unicodedata.normalize("NFKC", folded.casefold().replace("ı", "i")).strip()
        if folded == text:
            break
        text = folded
    return text


def is_plain(name: Any) -> bool:
    """Whether ``name``, as written, holds only characters no collation reads as anything else.

    Judged on the written name, lower-cased, not on its fold: a character that folds
    to a plain one (a mathematical ``𝓐``, an accented ``é``) may have no weight in a
    collation version and be skipped there, so ``ssn𝓐`` could be ``ssn``.
    """
    return bool(_PLAIN_RE.fullmatch(str(name).lower())) and not too_long_to_compare(name)


def too_long_to_compare(name: Any) -> bool:
    """Whether an engine may cut ``name`` before it compares it (see :data:`MAX_COMPARABLE_BYTES`)."""
    return len(str(name).encode("utf-8", "surrogatepass")) > MAX_COMPARABLE_BYTES


def strictest(rules: Any) -> IdentifierComparison:
    """The rule to judge by when a statement may reach any of ``rules``; the strict one for anything unknown."""
    seen = list(rules)
    if seen and all(rule is IdentifierComparison.BY_CASE for rule in seen):
        return IdentifierComparison.BY_CASE
    return IdentifierComparison.BY_COLLATION


def restricts_data(profile: dict[str, Any] | None) -> bool:
    """Whether the grant ``profile`` carries a table or column restriction, as the firewall reads it.

    A ``tableAllowlist`` that is set (an empty one lists no table) or a
    ``columnDenylist`` that holds anything. A malformed one counts: the firewall
    denies every statement of such a grant.
    """
    grant = profile or {}
    return grant.get("tableAllowlist") is not None or bool(grant.get("columnDenylist"))


async def identifier_comparison_for(
    executor: Any, namespace: str, profile: dict[str, Any] | None
) -> IdentifierComparison | None:
    """The comparison rule of the engines ``executor`` can hand a statement of ``namespace`` to.

    What a caller passes to ``SQLFirewall.evaluate``. Asked only for a grant that
    carries a ``columnDenylist`` or a ``tableAllowlist`` (the names of a statement
    are compared with the denied columns and with the registered relations only
    for such a grant): ``None`` otherwise. An executor that does not say, says
    something else, or fails to answer gets the strict rule.
    """
    if not restricts_data(profile):
        return None
    declare = getattr(executor, "identifier_comparison", None)
    try:
        # A router answers per namespace; an executor of one engine states its rule.
        rule = declare(namespace) if callable(declare) else declare
        if inspect.isawaitable(rule):
            rule = await rule
    except Exception:
        return IdentifierComparison.BY_COLLATION
    return rule if isinstance(rule, IdentifierComparison) else IdentifierComparison.BY_COLLATION
