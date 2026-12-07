"""One version for both products: the console reports the repository's ``VERSION`` file.

``<checkout>/VERSION`` is the only source (``tools/release/version.py`` keeps the manifests
equal to it, and its own tests guard that). These tests cover what that tool cannot see from
outside: that the running backend reads that file, and that nothing in its configuration can
make it report another number.
"""

from pathlib import Path

import pytest

from app.core import version as product_version
from app.core.config import REPO_ROOT, Settings

VERSION_FILE = REPO_ROOT.parent / "VERSION"


def test_the_version_is_read_from_the_file_at_the_top_of_the_repository():
    assert product_version.VERSION_FILE == VERSION_FILE
    assert product_version.PRODUCT_VERSION == VERSION_FILE.read_text(encoding="utf-8").strip()


def test_health_and_the_api_document_report_that_version(client):
    expected = VERSION_FILE.read_text(encoding="utf-8").strip()
    assert client.get("/api/health").json()["version"] == expected
    assert client.get("/api/openapi.json").json()["info"]["version"] == expected


def test_the_version_is_not_a_setting(monkeypatch):
    """No ``LAUNCHPAD_VERSION`` variable, no config key: a host cannot be told to report another."""
    assert "version" not in Settings.model_fields
    monkeypatch.setenv("LAUNCHPAD_VERSION", "9.9.9")
    assert not hasattr(Settings(), "version")


def test_the_manifests_hold_copies_of_it():
    import tomllib

    expected = VERSION_FILE.read_text(encoding="utf-8").strip()
    for part in ("backend", "infra"):
        manifest = tomllib.loads((REPO_ROOT / part / "pyproject.toml").read_text(encoding="utf-8"))
        assert manifest["project"]["version"] == expected, part


@pytest.mark.parametrize("content", ["", "v1.0.8", "1.0", "1.0.8-rc1", "0.1.0", "1.0.8\n2.0.0"])
def test_anything_but_a_bare_version_is_refused(tmp_path: Path, content: str):
    path = tmp_path / "VERSION"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(RuntimeError, match="X.Y.Z"):
        product_version.read_version(path)


def test_a_missing_file_is_an_error_not_a_default(tmp_path: Path):
    with pytest.raises(RuntimeError, match="cannot read the product version"):
        product_version.read_version(tmp_path / "VERSION")


def test_a_trailing_newline_is_fine(tmp_path: Path):
    path = tmp_path / "VERSION"
    path.write_text("1.2.3\n", encoding="utf-8")
    assert product_version.read_version(path) == "1.2.3"
