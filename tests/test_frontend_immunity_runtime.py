import shutil
import subprocess
from pathlib import Path

import pytest

MATRIX = Path(__file__).parent / "edge_matrix.mjs"

@pytest.mark.skipif(shutil.which("node") is None, reason="Node no está instalado")
def test_matriz_de_bordes_del_contador():
    proc = subprocess.run(
        ["node", str(MATRIX)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, (
        "La matriz de bordes del contador de inmunidad falló:\n"
        f"{proc.stdout}\n{proc.stderr}"
    )
    assert "FAIL" not in proc.stdout, proc.stdout
