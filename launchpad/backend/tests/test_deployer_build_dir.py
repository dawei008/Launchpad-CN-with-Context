"""agent packages are assembled under the checkout's ``data/builds/<agent>``.

A build dir under ``/tmp`` made by a bootstrap run as root (host-update.sh step 10
installing a preset) is root-owned, and the backend service (``User=ubuntu``) then fails
its next repair with ``PermissionError: … deployment_package.zip``. A checkout-local,
git-ignored build dir is owned by whoever runs the backend and survives /tmp cleaning.
The root and the per-agent path live in ``deployer/build_dirs.py`` (with their
retention); the methods assemble in one place.
"""

from pathlib import Path

from app.core.config import DATA_DIR
from app.deployer import build_dirs, harness_local, zip_runtime


def test_build_dir_is_inside_the_checkouts_data_dir():
    assert build_dirs.DEFAULT_BUILD_ROOT == DATA_DIR / "builds"
    # tests redirect the live root (conftest `hermetic_build_root`); the per-agent path follows it
    assert build_dirs.BUILD_ROOT != build_dirs.DEFAULT_BUILD_ROOT
    assert zip_runtime.build_dir_for("my-agent") == build_dirs.BUILD_ROOT / "my-agent"
    # both methods assemble their package in the very same place: one package stage
    assert zip_runtime.build_dir_for is build_dirs.build_dir_for
    assert harness_local.STAGES["package"] is zip_runtime.STAGES["package"]


def test_no_shared_tmp_build_dir_literal_remains():
    for mod in (zip_runtime, harness_local, build_dirs):
        source = Path(mod.__file__).read_text(encoding="utf-8")
        code = "\n".join(
            line for line in source.splitlines() if not line.lstrip().startswith("#")
        )
        assert "/tmp/launchpad_build" not in code, mod.__name__
