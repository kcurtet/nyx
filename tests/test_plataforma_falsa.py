"""La suite corre con sys.platform = "linux" aunque el runner sea Windows (conftest, autouse).

numpy mira sys.platform al importarse y bajo «linux» llama a os.uname(), que no existe en
Windows. Mientras numpy se importara en la colección nadie lo notaba; #35 añadió una guarda que
corre tests/test_log.py solo en otro proceso y allí numpy se importaba por primera vez ya bajo la
plataforma falsa: CI de Windows en rojo."""

import subprocess
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent


def test_la_plataforma_falsa_no_pilla_a_numpy_sin_importar():
    codigo = """
import importlib.util, os, sys
import pytest
spec = importlib.util.spec_from_file_location("conftest", sys.argv[1])
conftest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(conftest)
with pytest.MonkeyPatch.context() as mp:
    conftest._plataforma_linux.__wrapped__(mp)
    assert sys.platform == "linux"
    if hasattr(os, "uname"):  # el runner Linux simula Windows; en Windows ya no existe
        del os.uname
    import numpy
"""
    res = subprocess.run([sys.executable, "-c", codigo, str(RAIZ / "tests" / "conftest.py")],
                         capture_output=True, text=True, timeout=120, cwd=RAIZ)

    assert res.returncode == 0, res.stdout + res.stderr
