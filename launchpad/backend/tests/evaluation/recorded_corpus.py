"""Recorded material is not in the repository: where a test finds it, or why it is skipped.

Session records taken from a running environment, the corpora built from them and the judge
calibration pair sets are kept outside the repository. Whoever re-runs the judge calibration
(or the checks of the pair sets below) puts them in a directory of their own — for example
``~/.launchpad/eval-corpus/`` — and names it in ``LAUNCHPAD_EVAL_CORPUS_DIR``::

    $LAUNCHPAD_EVAL_CORPUS_DIR/judge_calibration/pairs.json        the calibration set
    $LAUNCHPAD_EVAL_CORPUS_DIR/judge_calibration/hard_pairs.json   its hard tier

Without the variable, or where a file is missing, the tests that read it are skipped and say
so. Everything else in ``tests/evaluation`` runs on hand-written sessions and pairs
(``handmade.py``, ``handmade_pairs.py``): made-up ids, names, questions and answers.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

ENV = "LAUNCHPAD_EVAL_CORPUS_DIR"


def root() -> Path | None:
    """The directory outside the repository, or None when none is named."""
    named = os.environ.get(ENV, "").strip()
    return Path(named).expanduser() if named else None


def file(*parts: str) -> Path:
    """A file of the recorded material; the calling test (or module) is skipped without it."""
    base = root()
    if base is None:
        pytest.skip(f"recorded material is not in the repository: set {ENV} to the directory "
                    f"that holds {'/'.join(parts)}", allow_module_level=True)
    path = base.joinpath(*parts)
    if not path.is_file():
        pytest.skip(f"{path} is missing ({ENV} names {base})", allow_module_level=True)
    return path


class Lazy(Sequence[Any]):
    """A pair set read on first use, so that the tests which never touch it still run where
    it is absent and the ones which do are skipped one by one."""

    def __init__(self, load: Callable[[], list[Any]]) -> None:
        self._load, self._items = load, None

    def _get(self) -> list[Any]:
        if self._items is None:
            self._items = self._load()
        return self._items

    def __getitem__(self, index: Any) -> Any:
        return self._get()[index]

    def __len__(self) -> int:
        return len(self._get())

    def __eq__(self, other: object) -> bool:
        return self._get() == other

    __hash__ = None  # type: ignore[assignment]
