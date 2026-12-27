"""La suite no toca la config real del runner (incidente de #35).

`nyx tray`, lanzado DE VERDAD por el servicio de un test, corrió migrate.run() sobre el HOME de
quien corría la suite y le escribió `[log] transcripts = true` (antes era un no-op por el marcador
de orders). conftest aísla por defecto lo que config.py calcula al importar y el entorno que
heredan los hijos. Este test fija el mecanismo: un hijo que hereda el entorno del test resuelve
hogar, config y estado bajo tmp_path.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from nyx.platform_env import clean_child_env


def test_un_hijo_de_nyx_que_hereda_el_entorno_del_test_resuelve_todo_bajo_tmp_path(tmp_path):
    """El mecanismo del incidente: start_tray() lanza `python -m nyx tray` con clean_child_env() —
    una copia de os.environ— y su main() corre migrate.run() sobre el hogar que hereda."""
    codigo = ("from pathlib import Path; from nyx import config, migrate; "
              "rutas = [config.CONFIG_DIR, config.STATE_DIR, config.LEGACY_CONFIG, Path.home(), "
              "next(new for label, _old, new in migrate._pairs(None) if label == 'config')]; "
              "print('\\n'.join(str(p) for p in rutas))")
    res = subprocess.run([sys.executable, "-c", codigo], env=clean_child_env(), capture_output=True,
                         text=True, timeout=60, cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    rutas = [Path(linea) for linea in res.stdout.splitlines()]
    assert len(rutas) == 5 and all(p.is_relative_to(tmp_path) for p in rutas), rutas
