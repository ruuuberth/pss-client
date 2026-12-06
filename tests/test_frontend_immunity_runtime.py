"""Tests de runtime del contador de inmunidad (issue #4, review PR #14).

tests/test_frontend_html.py comprueba el source de frontend/index.html de forma
estática; este módulo ejecuta las funciones reales del script inline en Node
con el reloj congelado y verifica el HTML que se pinta (bordes de <1h, estado
vencido, fechas imposibles, tick vs. render).

Se salta si Node no está disponible: la suite offline de pytest no debe
depender de Node para ser verde.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

MATRIX = Path(__file__).parent / "edge_matrix.mjs"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node no está instalado")
def test_matriz_de_bordes_del_contador():
    """La matriz de bordes ejecuta el JS real del frontend: todo en PASS."""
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
