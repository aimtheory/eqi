from __future__ import annotations

import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path


def test_built_wheel_includes_scoring_shadow() -> None:
    repo_root = Path(__file__).resolve().parents[1]

    with tempfile.TemporaryDirectory() as tmpdir:
        dist_dir = Path(tmpdir) / "dist"
        dist_dir.mkdir()

        subprocess.run(
            [sys.executable, "-m", "build", "--wheel", "--outdir", str(dist_dir)],
            cwd=repo_root,
            check=True,
        )

        wheels = sorted(dist_dir.glob("eqi-*.whl"))
        assert wheels, "expected a built wheel artifact"

        with zipfile.ZipFile(wheels[0]) as wheel:
            names = set(wheel.namelist())

        assert "eqi/scoring_shadow.py" in names, "wheel is missing eqi.scoring_shadow"
