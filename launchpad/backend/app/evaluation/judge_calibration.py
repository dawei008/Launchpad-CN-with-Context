"""Which judge models the builtin judge prompts of this build were calibrated with.

A calibration (``make judge-calibration JUDGES=<model id>``, ``scripts/evalwb/calibration``)
measures the builtin judges against labels known by construction: an easy and a hard tier,
the full pair set, at least ``judge_fingerprint.MIN_REPORT_REPS`` repetitions. What it
vouches for is a PAIR — the judge prompts (``judge_fingerprint.fingerprint()``, decided by
the code) and the model that read them (data: whatever an administrator registered and
named in the `judge` model role). No model id is written in the code; the recorded pairs
are the index next to this module, ``judge_calibrations.json``, which the workbench writes
when it records a run and ``tests/evaluation/test_judge_calibration_gate.py``
checks against the record files under ``backend/tests/fixtures/judge_calibration/records/``.

``status(model_id)`` is the one question the product asks: were today's prompts calibrated
with this model? The `judge` role answers it on every read and asks for an explicit
acceptance before it takes a model that was not (``services/model_roles``).

An index entry::

    {"fingerprint": "<16 hex>", "model": "<catalog model id>",
     "recorded_fingerprint": "<16 hex>",        # only for a record made under digest scheme 1
     "tiers": {"easy": {"record": "<file stem>", "generated_at": "…", "pairs": n, "reps": n,
                        "kappa": {"Builtin.X": 0.0…}},
               "hard": {…}},
     "below_bar": [{"tier": "hard", "evaluator": "Builtin.X", "kappa": …,
                    "false_pass_rate": …, "false_fail_rate": …,
                    "decision": "accepted", "note": "what it means for a user, and why"}]}

``below_bar`` lists every evaluator whose agreement with the labels (Cohen's κ) is under the
calibration's bar in that record. The bar is never lowered to make a record pass: a row
under it is either fixed (another prompt, another model) or accepted here in words, and the
gate fails on one that is neither.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

INDEX_PATH = Path(__file__).with_name("judge_calibrations.json")
INDEX_VERSION = 1
TIERS: tuple[str, ...] = ("easy", "hard")
STATE_UNSET = "unset"
STATE_CALIBRATED = "calibrated"
STATE_UNCALIBRATED = "uncalibrated"
DECISION_ACCEPTED = "accepted"


def read_index(path: Path | None = None) -> list[dict[str, Any]]:
    """The index file's entries (``[]`` when the file does not exist yet)."""
    path = path or INDEX_PATH
    if not path.is_file():
        return []
    return list(json.loads(path.read_text(encoding="utf-8")).get("calibrations") or [])


@lru_cache(maxsize=1)
def _committed() -> tuple[dict[str, Any], ...]:
    return tuple(read_index())


def entries() -> list[dict[str, Any]]:
    """The recorded calibrations shipped with this build."""
    return list(_committed())


@lru_cache(maxsize=1)
def current_fingerprint() -> str:
    """``judge_fingerprint.fingerprint()``, computed once per process (it builds every
    builtin judge to read its prompts)."""
    from app.evaluation import judge_fingerprint

    return judge_fingerprint.fingerprint()


def reset() -> None:
    """Forget the cached index and fingerprint (a test that changes either)."""
    _committed.cache_clear()
    current_fingerprint.cache_clear()


def complete(entry: dict[str, Any]) -> bool:
    """Both tiers are recorded."""
    tiers = entry.get("tiers") or {}
    return all((tiers.get(tier) or {}).get("record") for tier in TIERS)


def entry_for(model_id: str, fingerprint: str | None = None) -> dict[str, Any] | None:
    """The complete calibration of ``model_id`` at ``fingerprint`` (default: this build's)."""
    fingerprint = fingerprint or current_fingerprint()
    for entry in entries():
        if (entry.get("model") == model_id and entry.get("fingerprint") == fingerprint
                and complete(entry)):
            return entry
    return None


def calibrated_models(fingerprint: str | None = None) -> list[str]:
    """Model ids with a complete calibration at ``fingerprint`` (default: this build's)."""
    fingerprint = fingerprint or current_fingerprint()
    return sorted({str(e.get("model")) for e in entries()
                   if e.get("fingerprint") == fingerprint and complete(e)})


def status(model_id: str) -> dict[str, Any]:
    """Whether this build's judge prompts were calibrated with ``model_id``.

    ``state``: ``unset`` (no model), ``calibrated`` (both tiers recorded at the current
    fingerprint) or ``uncalibrated``. A calibrated answer carries when it was recorded and
    the evaluators that stayed under the bar with the accepted note — a calibrated judge is
    a MEASURED one, not a perfect one.
    """
    model_id = (model_id or "").strip()
    fingerprint = current_fingerprint()
    out: dict[str, Any] = {"state": STATE_UNSET, "fingerprint": fingerprint,
                           "model_id": model_id, "recorded_at": None, "below_bar": []}
    if not model_id:
        return out
    entry = entry_for(model_id, fingerprint)
    if entry is None:
        return {**out, "state": STATE_UNCALIBRATED}
    stamps = [str((entry["tiers"][tier] or {}).get("generated_at") or "") for tier in TIERS]
    return {**out, "state": STATE_CALIBRATED, "recorded_at": max(stamps) or None,
            "below_bar": [{k: row.get(k) for k in ("tier", "evaluator", "kappa",
                                                   "false_pass_rate", "false_fail_rate",
                                                   "note")}
                          for row in entry.get("below_bar") or []]}


# ── what a record says, in the index's shape (the workbench and the gate share it) ──────
def record_name(fingerprint: str, models: list[str], tier: str) -> str:
    """File stem of a record: the fingerprint, the judged model ids, the tier."""
    slug = "-".join(re.sub(r"[^a-z0-9.]+", "-", m.lower()).strip("-") for m in models)
    return f"{fingerprint}--{slug}" + ("-hard" if tier == "hard" else "")


def tier_summary(record: dict[str, Any], model_id: str, name: str) -> dict[str, Any]:
    """One tier of an index entry, read from the record's meta and summary."""
    meta = record["meta"]
    return {"record": name, "generated_at": meta.get("generated_at"),
            "pairs": meta.get("pairs"), "reps": meta.get("reps"),
            "kappa": {row["evaluator"]: row.get("kappa")
                      for row in record["summary"]["per_evaluator"]
                      if row.get("model") == model_id}}


def below_bar(record: dict[str, Any], model_id: str) -> list[dict[str, Any]]:
    """The evaluators of ``model_id`` the record marks under the κ bar (``meets_bar``)."""
    tier = (record.get("meta") or {}).get("tier") or "easy"
    return [{"tier": tier, "evaluator": row["evaluator"], "kappa": row.get("kappa"),
             "false_pass_rate": row.get("false_pass_rate"),
             "false_fail_rate": row.get("false_fail_rate")}
            for row in record["summary"]["per_evaluator"]
            if row.get("model") == model_id and not row.get("meets_bar")]


def record_calibration(record: dict[str, Any], name: str, *, fingerprint: str,
                       path: Path | None = None) -> list[dict[str, Any]]:
    """Write one recorded tier into the index, for every model the run judged with.

    A row under the bar enters ``below_bar`` WITHOUT a decision — the gate then fails until
    somebody either fixes the judge or writes the acceptance (a note kept from an earlier
    recording survives only while the numbers are the same).
    """
    path = path or INDEX_PATH
    meta = record["meta"]
    tier = meta.get("tier") or "easy"
    index = read_index(path)
    touched = []
    for model_id in meta.get("models") or []:
        entry = next((e for e in index if e.get("model") == model_id
                      and e.get("fingerprint") == fingerprint), None)
        if entry is None:
            entry = {"fingerprint": fingerprint, "model": model_id, "tiers": {},
                     "below_bar": []}
            index.append(entry)
        entry["tiers"][tier] = tier_summary(record, model_id, name)
        earlier = {(row.get("tier"), row.get("evaluator")): row
                   for row in entry.get("below_bar") or []}
        rows = [row for row in entry.get("below_bar") or [] if row.get("tier") != tier]
        for row in below_bar(record, model_id):
            kept = earlier.get((tier, row["evaluator"])) or {}
            same = all(kept.get(k) == row[k]
                       for k in ("kappa", "false_pass_rate", "false_fail_rate"))
            rows.append({**row, "decision": kept.get("decision", "") if same else "",
                         "note": kept.get("note", "") if same else ""})
        entry["below_bar"] = sorted(rows, key=lambda r: (TIERS.index(r["tier"]),
                                                          r["evaluator"]))
        touched.append(entry)
    index.sort(key=lambda e: (str(e.get("fingerprint")), str(e.get("model"))))
    path.write_text(json.dumps({"version": INDEX_VERSION, "calibrations": index},
                               ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    reset()
    return touched
