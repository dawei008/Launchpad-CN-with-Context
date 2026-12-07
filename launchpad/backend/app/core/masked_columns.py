"""Column types for failure text kept for people: stored and answered without the secret
values this process knows.

`Job.log`, an agent's or a run's `error`, a canary's failed action, a knowledge base's
`failure_reasons` — every member who can see the row reads them, and the text is often not
this backend's own: an exception's words, a build tool's output, a worker's `tool_error`.
Declaring the column `MaskedText` (`MaskedString(n)`; or `MaskedJSON`, for a JSON value that
holds such text and nothing code acts on) is the one thing a model does; the mask
(`core/secret_mask.py`) then applies in the three places a value can pass:

* **when the attribute is set** — construction and every assignment — so a row answered in
  the same request, before any reload (`expire_on_commit` is off), is already clean;
* **when the value is bound to a statement** — which is also how a bulk
  `update(...).values(...)` writes, and no attribute hook sees those. (A value handed
  over as plain data, that is: one wrapped in SQL by the caller — `bindparam("n", text)`,
  `func.coalesce(text, …)` — is that SQL's, not the column's, and is not masked);
* **after a bulk update, on the objects the session already holds** — the ORM copies the
  statement's raw values onto them, so they are masked again right after it ran
  (`_mask_after_bulk_update`).

It is not for JSON that code reads back to act on (`Job.payload`, a plan operation's
`resources`, a canary's `artifacts`, a model's `probe`, a spec): there the writer masks the
text it puts in, and has to remember to. `tests/test_masked_columns.py` fails on a COLUMN
named like failure text that is neither masked nor explained; it cannot see inside JSON.

A writer that shortens such text cuts AFTER masking — `secret_mask.clip(text, 500)`,
never `text[:500]`: a cut that falls inside a secret leaves its beginning, which the exact
match no longer sees, whether the column masks afterwards or not.
"""

from typing import Any

from sqlalchemy import JSON, String, Text, event
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.sql.elements import BindParameter, Null
from sqlalchemy.types import TypeDecorator

from app.core.db import Base
from app.core.secret_mask import masked


class _Masked(TypeDecorator):
    """A column type that masks known secret values on the way in."""

    def process_bind_param(self, value: Any, dialect: Any) -> Any:
        return masked(value)


# `cache_ok` is read from each class's own namespace, not inherited: without it every
# statement that binds such a column is compiled again and warns.
class MaskedText(_Masked):
    impl = Text
    cache_ok = True


class MaskedString(_Masked):
    """`String(n)` — for a column that was declared with a length."""

    impl = String
    cache_ok = True


class MaskedJSON(_Masked):
    """`JSON` whose strings are masked — for values people read and code does not act on."""

    impl = JSON
    cache_ok = True


def _masked_on_set(_target: Any, value: Any, _old: Any, _initiator: Any) -> Any:
    return masked(value)


@event.listens_for(Base, "attribute_instrument", propagate=True)
def _mask_in_memory(_cls: type, _key: str, attribute: Any) -> None:
    """Every attribute mapped to a masked column masks what is assigned to it."""
    columns = getattr(attribute.property, "columns", None)
    if columns and isinstance(columns[0].type, _Masked):
        event.listen(attribute, "set", _masked_on_set, retval=True)


@event.listens_for(Session, "do_orm_execute")
def _mask_after_bulk_update(state: Any) -> Any:
    """A bulk `update(Model)` binds the masked value, but then copies the RAW value onto
    the objects of that class the session has loaded — past the attribute hook above.
    Those copies are masked here, right after the statement ran, so an object read in the
    same session (and answered before any reload) is clean as well.

    Only what the statement did is touched. For a masked column set to a plain value that
    the mask would change: the objects that now hold exactly that raw value. For one set
    to an expression (`Model.log + line`), or written by the by-primary-key form
    (`execute(update(Model), [{...}])`) with a value the mask would change: whatever the
    loaded objects hold in that attribute. An attribute with a write of its own still
    pending is never touched (the session does not autoflush, and what was assigned went
    through the attribute hook already), and a statement that carries no secret in a
    plain value costs one `mask()` per such column and no walk of the session."""
    if not state.is_update or state.bind_mapper is None:
        return None
    mapper = state.bind_mapper
    statement = state.statement
    plain: dict[str, tuple[Any, Any]] = {}  # attribute -> (the raw value, masked)
    held: set[str] = set()                  # attributes to mask whatever they hold
    assigned = [*(getattr(statement, "_values", None) or {}).items(),
                *(getattr(statement, "_ordered_values", None) or ())]
    for column, value in assigned:
        if not isinstance(getattr(column, "type", None), _Masked) or isinstance(value, Null):
            continue
        key = mapper.get_property_by_column(column).key
        if not isinstance(value, BindParameter):
            held.add(key)
        elif value.value is not None and (cleaned := masked(value.value)) != value.value:
            plain[key] = (value.value, cleaned)
    if not assigned:  # by primary key: the values are the parameters
        rows = state.parameters if isinstance(state.parameters, list) else [state.parameters]
        keys = [prop.key for prop in mapper.column_attrs
                if isinstance(prop.columns[0].type, _Masked)]
        held.update(key for key in keys for row in rows
                    if isinstance(row, dict) and row.get(key) is not None
                    and masked(row[key]) != row[key])
    if not plain and not held:
        return None
    result = state.invoke_statement()
    for obj in list(state.session.identity_map.values()):
        if not isinstance(obj, mapper.class_):
            continue
        instance = sa_inspect(obj)
        for key in (*plain, *held):
            if key in instance.committed_state:
                continue
            value = instance.dict.get(key)
            if key in plain:
                if value == plain[key][0]:
                    set_committed_value(obj, key, plain[key][1])
            elif value is not None and (cleaned := masked(value)) != value:
                set_committed_value(obj, key, cleaned)
    return result
