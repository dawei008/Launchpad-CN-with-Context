"""Rows of the ``experiments`` table (configuration-bundle experiments).

No route reads or writes them and ``routing`` ignores them. The table stays so a
ledger that has it keeps loading — this
module only counts its rows so the startup log names them.
"""

from app.core.db import SessionLocal
from app.optimization.models import Experiment


def count_legacy_experiment_rows() -> int:
    db = SessionLocal()
    try:
        return int(db.query(Experiment).count())
    finally:
        db.close()
