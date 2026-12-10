"""One core, three byte-identical copies."""

import re
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
# Whole-line markers: the hub module's docstring also *mentions* the marker text.
START = re.compile(r"^# <launchpad-opensearch-core>$", re.M)
END = re.compile(r"^# </launchpad-opensearch-core>$", re.M)


def _block(text: str) -> str:
    start, end = START.search(text), END.search(text)
    assert start and end, "fence markers missing"
    return text[start.start(): end.end()]


def test_runtime_template_embeds_the_core_verbatim():
    core = _block((BACKEND / "app/services/opensearch_http.py").read_text(encoding="utf-8"))
    tmpl = _block((BACKEND / "app/templates/memory_runtime.py.tmpl").read_text(encoding="utf-8"))
    assert tmpl == core, "re-sync: see docs/cn/interfaces/memory-runtime.md §Mirror"


def test_lambda_bundle_carries_the_core_verbatim():
    core = (BACKEND / "app/services/opensearch_http.py").read_text(encoding="utf-8")
    copy = (BACKEND / "lambdas/memory_extractor/opensearch_http.py").read_text(encoding="utf-8")
    assert copy == core, (
        "re-sync: cp backend/app/services/opensearch_http.py backend/lambdas/memory_extractor/"
    )


def test_the_extractor_bundle_is_the_handler_and_the_core():
    """The Lambda ships what it imports and nothing else: the handler and the core."""
    bundle = sorted(p.name for p in (BACKEND / "lambdas/memory_extractor").iterdir()
                    if p.suffix == ".py")
    assert bundle == ["handler.py", "opensearch_http.py"], bundle


def test_the_shared_transient_predicate_imports_no_app_module():
    """`runtime_invoke.py` travels into the evaluation worker's zip, which has no `app`
    package: stdlib + botocore only."""
    src = (BACKEND / "app/services/strands_eval/runtime_invoke.py").read_text(encoding="utf-8")
    forbidden = [line for line in src.splitlines()
                 if line.startswith(("from app", "import app"))]
    assert not forbidden, forbidden  # the Lambda packaging rule: no app.* imports
