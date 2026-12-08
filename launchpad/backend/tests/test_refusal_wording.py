"""A refusal about environment names reads the same to everyone who installs the product.

Every environment is named and every resource name ends in `-<env>`, so an empty name,
an unsuffixed stack name and the shared `base` image prefix are refused. A refusal says
that rule. It does not point at an environment that exists only in one account: there is
no "default environment" in an installation of this product.

Scanned: the strings of every `raise` and every argparse `help=` in the back end, the
scripts and the CDK app, and the message lines of the shell scripts (`die`, `refuse_boot`,
`echo`). Comments and docstrings are not refusals and are not scanned.
"""

import ast
import re
from pathlib import Path

LAUNCHPAD = Path(__file__).resolve().parents[2]
PYTHON = [
    *sorted((LAUNCHPAD / "backend" / "app").rglob("*.py")),
    *sorted((LAUNCHPAD / "scripts").glob("*.py")),
    *sorted((LAUNCHPAD / "infra" / "stacks").glob("*.py")),
    LAUNCHPAD / "infra" / "app.py",
]
SHELL = [
    *sorted((LAUNCHPAD / "scripts").glob("*.sh")),
    *sorted((LAUNCHPAD / "infra" / "ec2").glob("*.sh")),
]
WORDS = re.compile(r"frozen default environment|default environment's", re.IGNORECASE)
MESSAGE_LINE = re.compile(r"^\s*(?:die|refuse_boot|echo)\b|\|\|\s*(?:die|refuse_boot)\b")


def _strings(node: ast.AST) -> list[str]:
    return [
        n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]


def _python_messages(path: Path) -> list[tuple[int, str]]:
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Raise) and node.exc is not None:
            found += [(node.lineno, text) for text in _strings(node.exc)]
        elif isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg == "help":
                    found += [(node.lineno, text) for text in _strings(keyword.value)]
    return found


def test_the_scan_reads_the_files_that_hold_the_refusals():
    names = {path.name for path in PYTHON + SHELL}
    held = {"naming.py", "env_guard.py", "teardown.py", "host-update.sh", "bootstrap-host.sh"}
    assert held <= names
    assert any(_python_messages(path) for path in PYTHON)


def test_no_refusal_names_an_environment_only_one_account_has():
    offending = []
    for path in PYTHON:
        offending += [
            f"{path.relative_to(LAUNCHPAD)}:{line}: {text}"
            for line, text in _python_messages(path)
            if WORDS.search(text)
        ]
    for path in SHELL:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if MESSAGE_LINE.search(line) and WORDS.search(line):
                offending.append(f"{path.relative_to(LAUNCHPAD)}:{number}: {line.strip()}")
    assert offending == []
