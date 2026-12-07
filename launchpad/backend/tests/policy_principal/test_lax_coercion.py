"""``policy-engine/crates/lp-dogwood/tests/lax_coercion.json`` against the installed pydantic.

The engine reads a tool argument written under another JSON type than the declared one
the way pydantic's lax mode reads it for the tool (contract amendment 15) — the Rust unit
test ``values::tests::a_value_is_read_as_pydantic_reads_it_or_not_at_all`` holds the engine
to the file's ``engine`` column. This test holds the file's ``lax`` column to pydantic
itself, so the table cannot drift from the library the tools are built on, and checks the
one rule between the two columns: the engine reads a value as pydantic does, or not at all.
"""

from __future__ import annotations

import json
import math
from datetime import datetime
from typing import Annotated, Any, Literal, Union
from uuid import UUID

import pytest
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)

from tests.policy_principal.conftest import ENGINE_ASSETS

ROWS = json.loads((ENGINE_ASSETS.parent / "tests" / "lax_coercion.json").read_text("utf-8"))
ADAPTERS = {"int": TypeAdapter(int), "float": TypeAdapter(float), "bool": TypeAdapter(bool),
            "str": TypeAdapter(str), "list[int]": TypeAdapter(list[int]),
            "literal": TypeAdapter(Literal["wire", "cash", "has space", ""])}
DECIMAL_MAX = 922337203685477


def _lax(row: dict[str, Any]) -> tuple[bool, Any]:
    """What pydantic makes of the row's input, as a tool that parsed the arguments would
    ask it (lax mode over the parsed JSON)."""
    try:
        return True, ADAPTERS[row["type"]].validate_python(json.loads(row["input"]))
    except ValidationError:
        return False, None


def test_the_table_covers_every_declared_type_and_json_kind():
    assert len(ROWS) > 350
    kinds = {(row["type"], type(json.loads(row["input"])).__name__) for row in ROWS}
    for declared in ADAPTERS:
        for kind in ("str", "int", "float", "bool", "list", "dict"):
            assert (declared, kind) in kinds, f"no {kind} where a {declared} is declared"
    # a null among the elements of a list: pydantic refuses it, and so does the engine
    with_null = [r for r in ROWS if isinstance(json.loads(r["input"]), list)
                 and None in json.loads(r["input"])]
    assert {(r["input"], r["lax"], r["engine"]) for r in with_null} == {
        ("[7, null]", None, None), ("[null]", None, None)}


@pytest.mark.parametrize("row", ROWS, ids=[f"{r['type']}<-{r['input'][:40]}" for r in ROWS])
def test_the_lax_column_is_what_pydantic_does(row):
    accepted, value = _lax(row)
    assert row["lax"] == (repr(value) if accepted else None)


@pytest.mark.parametrize("row", ROWS, ids=[f"{r['type']}<-{r['input'][:40]}" for r in ROWS])
def test_the_engine_reads_a_value_as_pydantic_does_or_not_at_all(row):
    accepted, value = _lax(row)
    engine = row["engine"]
    if engine is None:
        return  # no Cedar form: the call is refused, whatever the tool would have made of it
    assert accepted, "the engine reads a value pydantic refuses"
    if row["type"] == "float":
        # a decimal: the same number, in Cedar's range and digits
        assert isinstance(engine, str) and float(engine) == value and math.isfinite(value)
        whole, _, fraction = engine.partition(".")
        assert 1 <= len(fraction) <= 4 and abs(int(whole)) <= DECIMAL_MAX
    else:
        assert type(engine) is type(value) and engine == value
        if row["type"] == "int":
            assert -2 ** 63 <= engine < 2 ** 63


def test_where_the_engine_is_stricter_it_is_for_a_reason_cedar_gives():
    """Every row pydantic reads and the engine does not: a number Cedar cannot hold, or a
    writing the engine does not risk reading differently."""
    reasons = {"beyond i64": 0, "float too large to name an integer": 0, "beyond the decimal": 0,
               "not finite": 0, "more than four fraction digits": 0, "a word for a flag": 0,
               "other writing": 0}
    for row in ROWS:
        accepted, value = _lax(row)
        if not accepted or row["engine"] is not None:
            continue
        raw = json.loads(row["input"])
        if row["type"] == "int" and not -2 ** 63 <= value < 2 ** 63:
            reasons["beyond i64"] += 1
        elif row["type"] == "int" and isinstance(raw, float):
            assert abs(raw) >= 2 ** 53
            reasons["float too large to name an integer"] += 1
        elif row["type"] == "float" and not math.isfinite(value):
            reasons["not finite"] += 1
        elif row["type"] == "float" and abs(value) > DECIMAL_MAX:
            reasons["beyond the decimal"] += 1
        elif row["type"] == "float" and round(value, 4) != value:
            reasons["more than four fraction digits"] += 1
        elif row["type"] == "list[int]" and not all(-2 ** 63 <= n < 2 ** 63 for n in value):
            reasons["beyond i64"] += 1
        elif row["type"] == "bool":
            # pydantic's words and casings: a tool that looks at the string itself reads
            # "no" (a non-empty string) or "True" its own way, so the engine reads the
            # texts of the four JSON forms only — true, false, 1, 0
            assert isinstance(raw, str) and raw not in ("true", "false", "1", "0"), row
            words = ("true", "false", "on", "off", "yes", "no", "y", "n", "t", "f")
            assert raw.lower() in words, row
            reasons["a word for a flag"] += 1
        else:
            # whitespace that is not ASCII; an underscore among the digits, which pydantic
            # reads and a tool built on something else reads as 1 — or not at all
            text = raw[0] if isinstance(raw, list) else raw
            assert isinstance(text, str) and ("_" in text or text == "13\xa0"), row
            reasons["other writing"] += 1
    assert all(reasons.values()), reasons


# ── a field declared with several types (anyOf, a nullable) ─────────────────────────────
#
# ``tests/union_choice.json``: the generator declares such a field as a record of
# ``typeChoice<n>`` and the engine puts a value under a member only when no other member
# could take it (``values.rs`` ``choice``). The Rust unit test
# ``a_value_goes_under_the_member_pydantic_gives_it_to_or_has_no_cedar_form`` checks, row by
# row, that the engine never puts a value under another member than the ``lax`` column
# names, nor as another value. This file holds that column to pydantic's union itself —
# members with a demand the Cedar schema does not carry (a pattern, a minimum, an integer
# enum, a uuid) and members the engine cannot type (a date-time, a free-form object)
# included: those are where a tool hands a value to the NEXT member.

UNION_ROWS = json.loads((ENGINE_ASSETS.parent / "tests" / "union_choice.json").read_text("utf-8"))


class _Obj(BaseModel):
    model_config = ConfigDict(extra="allow")
    secret: bool | None = None


_MEMBERS: dict[str, Any] = {
    "int": int, "float": float, "bool": bool, "str": str, "null": None, "list[int]": list[int],
    "enum": Literal["a", "b"], "obj": _Obj,
    "word": Annotated[str, StringConstraints(pattern=r"^[a-z]+$")],
    "int>=100": Annotated[int, Field(ge=100)], "int-enum": Literal[1, 2],
    "uuid": UUID, "datetime": datetime, "dict": dict}
# the Python type of a member's result: no shape holds two members of one type, so the
# result says which member pydantic gave the value to
_RESULT = {"int": int, "int>=100": int, "int-enum": int, "float": float, "bool": bool,
           "str": str, "enum": str, "word": str, "list[int]": list, "obj": _Obj, "dict": dict,
           "uuid": UUID, "datetime": datetime}


def _union(row: dict[str, Any]) -> tuple[bool, Any]:
    adapter = TypeAdapter(Union[tuple(_MEMBERS[m] for m in row["members"])])  # noqa: UP007
    try:
        return True, adapter.validate_python(json.loads(row["input"]))
    except ValidationError:
        return False, None


def _member(members: list[str], value: Any) -> int:
    """The member of the union pydantic's result belongs to."""
    for index, member in enumerate(members):
        if member != "null" and type(value) is _RESULT[member]:
            return index
    raise AssertionError((members, value))


def _plain(value: Any) -> Any:
    if isinstance(value, _Obj):
        return value.model_dump()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return "nan" if value != value else ("inf" if value > 0 else "-inf")
    return value


_UNION_IDS = [f"{'|'.join(r['members'])}<-{r['input'][:30]}" for r in UNION_ROWS]


def test_the_union_table_covers_the_shapes_tools_declare():
    assert len(UNION_ROWS) > 1500
    shapes = {tuple(row["members"]) for row in UNION_ROWS}
    for member in ("int", "float", "bool", "str", "enum", "list[int]", "obj", "word",
                   "int>=100", "datetime", "dict"):
        assert (member, "null") in shapes, f"no Optional[{member}]"
    assert {("int", "str"), ("str", "int"), ("int", "float"), ("float", "int"), ("bool", "int"),
            # a member with a demand the engine cannot see, before and after a plain one
            ("word", "int"), ("int", "word"), ("uuid", "int"), ("int>=100", "float"),
            ("int-enum", "float"), ("datetime", "int"), ("dict", "obj")} <= shapes
    for shape in shapes:
        results = [_RESULT[m] for m in shape if m != "null"]
        assert len(set(results)) == len(results), f"{shape}: two members of one result type"
    # the cases the table is for: the tool gives the value to the SECOND member because
    # the first refuses it for a demand that is not in the Cedar schema
    handed_on = {(tuple(r["members"]), r["input"]) for r in UNION_ROWS
                 if r["lax"] and r["lax"]["choice"] == 1 and r["members"][0] in (
                     "word", "uuid", "int>=100", "int-enum", "datetime")}
    assert {(("word", "int"), '"13"'), (("uuid", "int"), '"13"'), (("int>=100", "float"), "5"),
            (("int-enum", "float"), "5"), (("datetime", "int"), "13")} <= handed_on


@pytest.mark.parametrize("row", UNION_ROWS, ids=_UNION_IDS)
def test_the_lax_column_of_the_union_table_is_what_pydantic_does(row):
    accepted, value = _union(row)
    if not accepted:
        assert row["lax"] is None
        return
    assert row["lax"] == {"choice": _member(row["members"], value), "value": _plain(value)}
