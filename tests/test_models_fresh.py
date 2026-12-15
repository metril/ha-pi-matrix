import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv missing")
def test_models_match_openapi(tmp_path):
    out = tmp_path / "api_models.py"
    subprocess.run(
        [str(ROOT / "scripts/gen-py-models.sh"), str(out)],
        check=True,
        capture_output=True,
    )
    committed = ROOT / "custom_components/pi_matrix/api_models.py"
    assert out.read_text() == committed.read_text()
