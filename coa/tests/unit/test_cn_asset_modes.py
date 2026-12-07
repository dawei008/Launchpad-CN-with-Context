# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""File modes of what a deployment publishes.

Host commands run under umask 077 leave a checkout of 0600 files. The entry image
(whose user is not root) cannot read its sources, and the Lambda packages of that
tree would be published with unreadable files under the names of the good ones: the asset hash is made of names and
content, not of modes. `scripts/cn_image_context_check.py --modes` reads the staged assets
of a synth and the deploy scripts refuse before anything is built or published.

Fixtures are hand-made synth outputs. Nothing reaches AWS.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import zipfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "scripts"
_spec = importlib.util.spec_from_file_location("cn_image_context_check", _SCRIPTS / "cn_image_context_check.py")
assert _spec is not None and _spec.loader is not None
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

_KEY = "0123abcd.zip"


def _tree(directory: Path) -> None:
    """A code directory as a checkout under umask 022 has it, whatever umask the tests run under."""
    (directory / "pkg").mkdir(parents=True)
    for name in ("index.py", "pkg/__init__.py", "pkg/tool.sh"):
        (directory / name).write_text("x\n")
        (directory / name).chmod(0o755 if name.endswith(".sh") else 0o644)
    for folder in (directory, directory / "pkg"):
        folder.chmod(0o755)


def _zip(path: Path, entries: dict[str, int | None]) -> Path:
    """A zip whose entries record the given modes; None: an entry that records no Unix mode."""
    with zipfile.ZipFile(path, "w") as archive:
        for name, mode in entries.items():
            info = zipfile.ZipInfo(name)
            if mode is None:
                info.create_system, info.external_attr = 0, 0
            else:
                info.create_system, info.external_attr = 3, mode << 16
            archive.writestr(info, "" if name.endswith("/") else "x\n")
    return path


@pytest.fixture
def cdk_out(tmp_path: Path) -> Path:
    """An image build context, a Lambda code directory, a bundled package and a template."""
    out = tmp_path / "cdk.out"
    _tree(out / "asset.image")
    _tree(out / "asset.code")
    _zip(out / "asset.layer.zip", {"python/": 0o40755, "python/mod.py": 0o100644, "bin/run": 0o100755})
    (out / "coa-dev-svc.template.json").write_text("{}")
    (out / "coa-dev-svc.template.json").chmod(0o600)  # not code: a template's mode goes nowhere
    files = {
        "h1": {"source": {"path": "asset.code", "packaging": "zip"}, "destinations": {"d": {"objectKey": _KEY}}},
        "h2": {
            "source": {"path": "asset.layer.zip", "packaging": "file"},
            "destinations": {"d": {"objectKey": "layer.zip"}},
        },
        "h3": {
            "source": {"path": "coa-dev-svc.template.json", "packaging": "file"},
            "destinations": {"d": {"objectKey": "t.json"}},
        },
    }
    images = {"i1": {"source": {"directory": "asset.image"}}}
    (out / "coa-dev-svc.assets.json").write_text(json.dumps({"files": files, "dockerImages": images}))
    return out


def test_assets_other_users_can_read_pass(cdk_out: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert check.main([str(cdk_out), "--modes"]) == 0
    assert "every file of the 3 image context(s) and package(s) checked" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("path", "mode", "shown"),
    [
        ("asset.code/index.py", 0o600, "-rw------- index.py"),
        ("asset.code/index.py", 0o640, "-rw-r----- index.py"),
        ("asset.code/index.py", 0o604, "-rw----r-- index.py"),
        ("asset.code/pkg", 0o700, "drwx------ pkg"),
        ("asset.code/pkg", 0o744, "drwxr--r-- pkg"),
        ("asset.code", 0o700, "drwx------ ."),
        ("asset.image/pkg/tool.sh", 0o700, "-rwx------ pkg/tool.sh"),
    ],
)
def test_a_file_or_directory_other_users_cannot_read_is_named_and_refused(
    cdk_out: Path, capsys: pytest.CaptureFixture[str], path: str, mode: int, shown: str
) -> None:
    (cdk_out / path).chmod(mode)
    assert check.main([str(cdk_out), "--modes"]) == 1
    err = capsys.readouterr().err
    assert shown in err and "1 of 3 would be published with files other users cannot read" in err
    assert ("the image build context asset.image" if "image" in path else "becomes the package asset.code") in err
    assert "umask such as 077" in err


def test_what_a_umask_of_077_really_produces_is_refused_and_022_is_not(cdk_out: Path, tmp_path: Path) -> None:
    """The same copy made by a shell under 077 and under 022."""
    for umask, expected in (("077", 1), ("022", 0)):
        staged = tmp_path / f"cdk.out.{umask}"
        made = subprocess.run(
            ["bash", "-c", f'umask {umask}; mkdir "$2"; cp -r "$1"/. "$2"/', "copy", str(cdk_out), str(staged)],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        assert made.returncode == 0, made.stderr
        assert check.main([str(staged), "--modes"]) == expected, umask


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        ({"python/mod.py": 0o100600}, 1),
        ({"python/mod.py": 0o100640}, 1),
        ({"python/": 0o40700, "python/mod.py": 0o100644}, 1),
        ({"python/mod.py": 0o100444, "python/": 0o40555}, 0),
        ({"python/mod.py": None}, 0),
        ({"link": 0o120777}, 0),
    ],
)
def test_a_package_that_is_already_a_zip_is_read_entry_by_entry(
    cdk_out: Path, entries: dict[str, int | None], expected: int
) -> None:
    _zip(cdk_out / "asset.layer.zip", entries)
    assert check.main([str(cdk_out), "--modes"]) == expected


def test_a_zip_written_without_saying_a_mode_is_caught(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """`ZipFile.writestr(name, data)` records 0600: the usual way a hand-made Lambda package goes wrong."""
    archive = tmp_path / "package.zip"
    with zipfile.ZipFile(archive, "w") as opened:
        opened.writestr("main.py", "x\n")
    assert check.main(["--zip", str(archive)]) == 1
    assert "rw------- main.py" in capsys.readouterr().err


def test_downloaded_packages_can_be_checked_one_by_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    good = _zip(tmp_path / "good.zip", {"main.py": 0o100644})
    bad = _zip(tmp_path / "bad.zip", {"main.py": 0o100600, "lib/x.py": 0o100600})
    assert check.main(["--zip", str(good)]) == 0
    assert check.main(["--zip", str(good), str(bad)]) == 1
    err = capsys.readouterr().err
    assert f"in the package {bad}, 2 path(s)" in err and "1 of 2 package(s) hold files other users cannot read" in err
    assert check.main(["--zip", str(tmp_path / "missing.zip")]) == 2
    (tmp_path / "not.zip").write_text("not a zip\n")
    assert check.main(["--zip", str(tmp_path / "not.zip")]) == 2


def test_the_object_key_of_each_package_can_be_listed(cdk_out: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert check.main([str(cdk_out), "--modes", "--keys"]) == 0
    out = capsys.readouterr().out
    assert f"asset.code\t{_KEY}\n" in out and "asset.layer.zip\tlayer.zip\n" in out
    assert "asset.image\t" not in out and "template" not in out


def test_many_unreadable_files_are_counted_and_only_the_first_are_listed(
    cdk_out: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for number in range(25):
        (cdk_out / "asset.code" / f"m{number:02}.py").write_text("x\n")
        (cdk_out / "asset.code" / f"m{number:02}.py").chmod(0o600)
    assert check.main([str(cdk_out), "--modes"]) == 1
    err = capsys.readouterr().err
    assert (
        "25 path(s) other users cannot read" in err
        and "... and 15 more" in err
        and "m09.py" in err
        and "m10.py" not in err
    )


@pytest.mark.parametrize("damage", ["manifest", "staged", "empty"])
def test_a_synth_output_that_cannot_be_read_is_an_error_not_a_pass(
    cdk_out: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], damage: str
) -> None:
    if damage == "manifest":
        (cdk_out / "coa-dev-svc.assets.json").write_text("{not json")
    elif damage == "staged":
        (cdk_out / "asset.layer.zip").unlink()
    else:
        cdk_out = tmp_path / "nothing"
        cdk_out.mkdir()
    assert check.main([str(cdk_out), "--modes"]) == 2
    assert "cn-image-context-check: file modes:" in capsys.readouterr().err


def _shell(cdk_out: Path, scripts: Path = _SCRIPTS) -> subprocess.CompletedProcess[str]:
    """`coa_check_asset_modes` as the deploy scripts call it."""
    script = f'set -euo pipefail\nsource "{_SCRIPTS / "lib" / "image-inputs.sh"}"\ncoa_check_asset_modes "$1" "$2"\n'
    base = {k: v for k, v in os.environ.items() if not k.startswith("SCL_")}
    return subprocess.run(
        ["bash", "-c", script, "check", str(scripts.parent), str(cdk_out)],
        env=base,
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_deploy_scripts_refuse_and_say_what_to_do(cdk_out: Path) -> None:
    assert _shell(cdk_out).returncode == 0
    (cdk_out / "asset.code" / "index.py").chmod(0o600)
    refused = _shell(cdk_out)
    assert refused.returncode == 1
    assert "ERROR: Refusing to deploy: nothing was built or published." in refused.stderr
    for advice in ("scripts/cn-inregion-setup.sh", "package cache", "--keys", "--zip"):
        assert advice in refused.stderr, advice


def test_there_is_no_switch_to_deploy_anyway_and_a_check_that_cannot_run_is_refused(
    cdk_out: Path, tmp_path: Path
) -> None:
    (cdk_out / "asset.code" / "index.py").chmod(0o600)
    script = f'source "{_SCRIPTS / "lib" / "image-inputs.sh"}"\ncoa_check_asset_modes "$1" "$2"\n'
    lenient = subprocess.run(
        ["bash", "-c", script, "check", str(_ROOT), str(cdk_out)],
        env={**os.environ, "SCL_IMAGE_CONTEXT_LEFTOVERS": "warn"}, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert lenient.returncode == 1
    # no check script where the repository root should be: refused, not passed over
    missing = _shell(cdk_out, scripts=tmp_path / "elsewhere" / "scripts")
    assert (
        missing.returncode == 1 and "could not be checked" in missing.stderr and "Refusing to deploy" in missing.stderr
    )


@pytest.mark.parametrize(
    ("script", "after", "before"),
    [
        ("deploy.sh", "cdk synth", "cdk publish-assets"),
        ("deploy.sh", "cdk synth", "cdk deploy"),
        ("deploy-serve.sh", "cdk synth", "cdk deploy"),
    ],
)
def test_the_check_runs_after_the_synth_and_before_anything_is_published(script: str, after: str, before: str) -> None:
    lines = [line for line in (_SCRIPTS / script).read_text().splitlines() if not line.lstrip().startswith("#")]
    text = "\n".join(lines)
    at = text.index('coa_check_asset_modes "$REPO_ROOT"')
    assert text.index(f"exec {after}") < at < text.index(f"exec {before}", at), script
    assert text[at:].splitlines()[0].rstrip().endswith("|| exit 1")
