import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv missing")
@pytest.mark.skipif(
    importlib.util.find_spec("datamodel_code_generator") is None,
    reason="generator not installed in this environment (ha-lint checks freshness)",
)
def test_models_match_openapi(tmp_path):
    out = tmp_path / "api_models.py"
    subprocess.run(
        [str(ROOT / "scripts/gen-py-models.sh"), str(out)],
        check=True,
        capture_output=True,
        # Never let `uv run` sync the environment under the running tests (it swaps the
        # installed Home Assistant while other xdist workers import from it).
        env={
            **os.environ,
            "GEN_UV_RUN": "uv run --no-sync",
            "UV_PROJECT_ENVIRONMENT": sys.prefix,
        },
    )
    committed = ROOT / "custom_components/pi_matrix/api_models.py"
    assert out.read_text() == committed.read_text()
