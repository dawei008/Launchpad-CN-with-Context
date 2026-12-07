"""Failure text kept for people never carries a secret this process knows — whichever row
it is written to, and however it is written.

The text of `Job.log` / `Job.error` / `Agent.error` — an exception's words, a worker's
`tool_error`, a resolver's output from a canary's package build — also lands in the
evaluation, optimization, policy, registry and knowledge-base rows, some of it through bulk
`update()` statements that no attribute hook sees. So the mask is a property of the COLUMN
(`core/masked_columns.py`): it applies when
the attribute is set (so a row answered in the same request is clean) and when the value is
bound to a statement (so a bulk update is clean).
"""

import re
import warnings

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import SAWarning

import app.evaluation.models as eval_models
import app.evaluation.plan.models as plan_models
import app.models.announcement  # noqa: F401 - every model module, so the scan sees every table
import app.models.ledger as ledger
import app.models.model_registry  # noqa: F401
import app.models.policy as policy_models
import app.models.video  # noqa: F401
import app.optimization.models as opt_models
from app.core.config import get_settings
from app.core.db import Base, SessionLocal
from app.core.masked_columns import MaskedJSON, MaskedString, MaskedText

SECRET = "aws-secret-access-key-0123456789"
SAID = f"AccessDenied: the request signed with {SECRET} was refused"
MASKED = "AccessDenied: the request signed with [redacted] was refused"

TEXT = [
    (ledger.Job, "log"), (ledger.Job, "error"), (ledger.Agent, "error"),
    (ledger.RegistryRecord, "status_reason"),
    (eval_models.EvalRun, "error"), (eval_models.EvalRecommendation, "error"),
    (eval_models.OnlineEvalConfig, "failure_reason"), (eval_models.EvalResult, "error_message"),
    (eval_models.OnlineSample, "error"),
    (plan_models.EvalPlanSource, "error"), (plan_models.EvalPlanSource, "log"),
    (plan_models.EvalAssetOperation, "error"), (plan_models.EvalAssetOperation, "log"),
    (policy_models.PolicyChange, "error"), (policy_models.PolicyChange, "override_reason"),
    (policy_models.PolicyDecision, "reason"),
    (opt_models.Experiment, "error"), (opt_models.RuntimeCanary, "error"),
    # not failure text by name: the canary's counterpart of `Job.log` (the deployer helpers'
    # log lines land here while an action runs)
    (opt_models.RuntimeCanary, "progress"),
]
JSON = [
    (ledger.KnowledgeBase, "failure_reasons"),
    (eval_models.EvalRun, "scenario_failures"), (eval_models.EvalRun, "record_errors"),
    (eval_models.EvalRun, "session_failures"),
    (plan_models.EvalPlanSource, "error_detail"),
    (plan_models.EvalAssetPlan, "validation_errors"),
]

# Columns whose NAME looks like failure text and that are deliberately not masked.
NOT_FAILURE_TEXT = {
    ("eval_runs", "log_source"): "which log groups a run reads — a selector, not a log",
    ("online_eval_configs", "log_group"): "a CloudWatch log group name",
    ("online_eval_configs", "log_groups"): "CloudWatch log group names",
    ("eval_results", "error_type"): "a short class name the code branches on",
}
_LOOKS_LIKE = re.compile(r"(^|_)(error|log|failure|reason)(s|_|$)")


@pytest.fixture(autouse=True)
def a_secret_of_the_process(monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", SECRET)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize(("model", "column"), TEXT, ids=lambda v: getattr(v, "__name__", v))
def test_a_text_column_masks_when_it_is_set(model, column):
    row = model(**{column: SAID})  # at construction
    assert getattr(row, column) == MASKED
    setattr(row, column, f"later: {SAID}")  # and on every later assignment
    assert getattr(row, column) == f"later: {MASKED}"
    setattr(row, column, None)
    assert getattr(row, column) is None
    assert isinstance(model.__table__.c[column].type, MaskedText | MaskedString)


@pytest.mark.parametrize(("model", "column"), JSON, ids=lambda v: getattr(v, "__name__", v))
def test_a_json_column_masks_every_string_in_it(model, column):
    value = {"code": "x", "errors": [SAID, {"where": "step 2", "said": SAID}], "n": 3}
    row = model(**{column: value})
    stored = getattr(row, column)
    assert stored == {"code": "x", "errors": [MASKED, {"where": "step 2", "said": MASKED}],
                      "n": 3}
    assert value["errors"][0] == SAID  # the caller's object is not rewritten under it
    setattr(row, column, [SAID])
    assert getattr(row, column) == [MASKED]
    assert isinstance(model.__table__.c[column].type, MaskedJSON)


def test_a_bulk_update_is_masked_too():
    """`update(...).values(...)` never touches the attribute — the plan operations and the
    canary sweep write this way. The value is masked when it is bound to the statement."""
    db = SessionLocal()
    try:
        job = ledger.Job(type="probe", status="running")
        db.add(job)
        db.commit()
        with warnings.catch_warnings():
            # a column type without its own `cache_ok` makes every such statement warn
            # and compile again
            warnings.simplefilter("error", SAWarning)
            db.execute(update(ledger.Job).where(ledger.Job.id == job.id)
                       .values(error=SAID, log=f'{{"msg": "{SAID}"}}'))
        db.commit()
        error, log = db.execute(
            select(ledger.Job.error, ledger.Job.log).where(ledger.Job.id == job.id)).one()
    finally:
        db.close()
    assert error == MASKED
    assert SECRET not in log and "[redacted]" in log


@pytest.mark.parametrize(("model", "column", "value"), [
    (ledger.Job, "error", SAID),                              # MaskedText
    (ledger.RegistryRecord, "status_reason", SAID),           # MaskedString
    (ledger.KnowledgeBase, "failure_reasons", [SAID]),        # MaskedJSON
], ids=["text", "string", "json"])
def test_each_column_type_can_be_cached(model, column, value):
    """`cache_ok` is read from each type's own namespace: a type without it makes every
    statement that binds the column warn and compile again."""
    db = SessionLocal()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", SAWarning)
            key = next(iter(model.__table__.primary_key))
            db.execute(update(model).where(key == "no-such-row").values({column: value}))
        db.rollback()
    finally:
        db.close()


def test_text_without_a_secret_is_stored_as_written():
    row = ledger.Job(type="probe", error="RuntimeError: no wheel for aarch64", log="")
    assert row.error == "RuntimeError: no wheel for aarch64" and row.log == ""
    kb = ledger.KnowledgeBase(failure_reasons=["index missing"])
    assert kb.failure_reasons == ["index missing"]


def test_every_column_that_looks_like_failure_text_is_masked_or_explained():
    """A new `error` / `log` / `…_reason` column is a masked column unless it is listed
    above with the reason it is not."""
    masked: set[tuple[str, str]] = set()
    plain: set[tuple[str, str]] = set()
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if isinstance(column.type, MaskedText | MaskedString | MaskedJSON):
                masked.add((table.name, column.name))
            elif _LOOKS_LIKE.search(column.name):
                plain.add((table.name, column.name))
    expected = {(model.__tablename__, column) for model, column in TEXT + JSON}
    assert masked == expected, sorted(masked ^ expected)
    assert plain == set(NOT_FAILURE_TEXT), sorted(plain ^ set(NOT_FAILURE_TEXT))


def _scratch_models():
    """Two models of their own (not the application's tables): `Kept.note` is a masked
    column whose attribute is not named like its column, `Quoted.note` is plain text."""
    from sqlalchemy import Text, create_engine
    from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

    class Scratch(DeclarativeBase):
        pass

    class Kept(Scratch):
        __tablename__ = "kept"
        id: Mapped[int] = mapped_column(primary_key=True)
        note: Mapped[str] = mapped_column("note_text", MaskedText)

    class Quoted(Scratch):  # a member's own words: not failure text, not masked
        __tablename__ = "quoted"
        id: Mapped[int] = mapped_column(primary_key=True)
        note: Mapped[str] = mapped_column(Text)

    scratch = create_engine("sqlite://")
    Scratch.metadata.create_all(scratch)
    return scratch, Kept, Quoted


def test_a_bulk_update_touches_only_loaded_objects_of_the_model_it_updates():
    """After a bulk update the session's loaded copies of the raw value are masked — on
    the model the statement names, never on another model's attribute that happens to have
    the same name and the same words."""
    from sqlalchemy.orm import Session

    scratch, Kept, Quoted = _scratch_models()
    with Session(scratch, expire_on_commit=False) as db:
        kept, quoted = Kept(id=1, note="earlier"), Quoted(id=1, note=SAID)
        db.add_all([kept, quoted])
        db.commit()
        db.execute(update(Kept).where(Kept.id == 1).values(note=SAID))
        assert kept.note == MASKED
        assert quoted.note == SAID and quoted not in db.dirty
        db.commit()
        assert db.scalar(select(Quoted.note)) == SAID


@pytest.mark.parametrize("form", ["an expression", "by primary key"])
def test_a_bulk_update_that_is_not_a_plain_value_leaves_the_loaded_object_masked(form):
    """`values(note=Model.note + text)` and `execute(update(Model), [{...}])` put the raw
    text on the loaded object too, without a plain value in the statement to compare
    with: whatever the object then holds in that attribute is masked. A write to another
    object that was not flushed yet stays pending."""
    from sqlalchemy.orm import Session

    scratch, Kept, _Quoted = _scratch_models()
    with Session(scratch, expire_on_commit=False, autoflush=False) as db:
        kept, other = Kept(id=1, note="earlier. "), Kept(id=2, note="second")
        db.add_all([kept, other])
        db.commit()
        other.note = "not flushed yet"
        if form == "an expression":
            db.execute(update(Kept).where(Kept.id == 1).values(note=Kept.note + SAID))
            expected = "earlier. " + MASKED
        else:
            db.execute(update(Kept), [{"id": 1, "note": SAID}])
            expected = MASKED
        assert kept.note == expected and kept not in db.dirty
        db.commit()
        db.expire_all()
        assert (kept.note, other.note) == (expected, "not flushed yet")
