"""No tool is built in: the product creates no demo tool and does not name one.

The bootstrap creates the environment's gateway and no target, and the base stack ships no
sample function.
"""

from tests import bootstrap_world as world


def test_nothing_in_the_product_creates_a_demo_tool():
    """There is no demo tool — no function, no target, no sample directory — rather than
    one that is switched off."""
    root = world.REPO_ROOT
    assert not (root / "samples" / "hr_database_lambda").exists()
    assert not (root / "samples" / "hr_approvals_lambda").exists()
    base_stack = (root / "infra" / "stacks" / "base_stack.py").read_text(encoding="utf-8")
    assert "aws_lambda" not in base_stack and "HrLambdaArn" not in base_stack
    # and nothing in what ships names it
    named = sorted(
        str(path.relative_to(root)) for directory in ("backend/app", "scripts", "infra/stacks",
                                                      "infra/ec2", "samples", "config")
        for path in (root / directory).rglob("*")
        if path.is_file() and path.suffix in {".py", ".sh", ".yaml", ".yml", ".json", ".cedar",
                                              ".md", ".j2", ".txt"}
        and "itsm-cn" not in path.parts and "__pycache__" not in path.parts
        and any(mark in path.read_text(encoding="utf-8", errors="ignore")
                for mark in ("hr-database", "hr_database", "HrDatabase", "hr_lambda")))
    assert named == []
