"""La suite no toca la config real del runner (incidente de #35).

`nyx tray`, lanzado DE VERDAD por el servicio de un test, corrió migrate.run() sobre el HOME de
quien corría la suite y le escribió `[log] transcripts = true` (antes era un no-op por el marcador
de orders). conftest aísla por defecto lo que config.py calcula al importar y el entorno que
heredan los hijos; dos tests lo fijan: el mecanismo (un hijo que hereda el entorno del test
resuelve hogar, config y estado bajo tmp_path) y el comportamiento (tests/test_log.py entero, en un
subproceso con HOME falso y una config plantada como la del runner: no cambia).
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

from nyx import config
from nyx.platform_env import clean_child_env

RAIZ = Path(__file__).resolve().parents[1]

# La config de quien ya usaba nyx antes de #35: orders evaluado (con marcador), sin la clave transcripts
CONFIG_PLANTADA = '# mi nyx\n[stt]\nmodel = "small"\n\n[orders]\nenabled = true\nwake_words = ["nyx"]\n'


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


def test_orders_resuelve_su_estado_bajo_tmp_path(tmp_path):
    """orders.py importa STATE_DIR por valor (`from .config import STATE_DIR`): si conftest no lo
    parchea además del de config, _ensure_herdr_server() escribe herdr-server.log en el estado real."""
    from nyx import orders

    assert orders.STATE_DIR == config.STATE_DIR and orders.STATE_DIR.is_relative_to(tmp_path)


def _foto(raiz: Path, sin: Path) -> list:
    """Qué hay bajo `raiz` (menos `sin`): cada ruta relativa con el sha de su fichero."""
    return sorted((str(p.relative_to(raiz)), hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None)
                  for p in raiz.rglob("*") if sin not in p.parents and p != sin)


def test_tests_log_en_un_subproceso_con_home_falso_no_toca_la_config_plantada(tmp_path):
    """Guarda del incidente: la config del HOME falso —preexistente, sin la clave y sin el marcador
    de transcripts, que es justo la que la migración reescribe— y sus marcadores quedan igual
    (sha y listado antes/después) tras correr tests/test_log.py entero en un proceso aparte que
    solo hereda el entorno del runner sin XDG_CONFIG_HOME (la config vive en $HOME/.config, o en
    %APPDATA% en Windows, como en el runner) y con el PATH mínimo. Son dos cinturones — este fixture
    y arrancar el test sobre una config sin tray, que fija el propio test_log con un Popen que
    revienta —: la guarda solo enrojece si fallan los dos a la vez."""
    hogar = tmp_path / "hogar"
    cfg_dir = hogar / ("AppData/Roaming/nyx" if sys.platform == "win32" else ".config/nyx")
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.toml").write_text(CONFIG_PLANTADA, encoding="utf-8")
    (cfg_dir / ".orders-enabled-migrated").touch()
    (hogar / "cwd").mkdir()  # el cwd bajo el HOME falso: nada se resuelve desde el árbol del repo
    antes = _foto(hogar, hogar / "cwd")

    entorno = {k: v for k, v in os.environ.items() if k != "XDG_CONFIG_HOME"}
    entorno.update(HOME=str(hogar), USERPROFILE=str(hogar),  # Path.home() en Linux y en Windows
                   XDG_STATE_HOME=str(hogar / ".local" / "state"), APPDATA=str(hogar / "AppData" / "Roaming"),
                   LOCALAPPDATA=str(hogar / "AppData" / "Local"), PATH="/usr/bin:/bin")
    res = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                          str(RAIZ / "tests" / "test_log.py")],
                         env=entorno, cwd=hogar / "cwd", capture_output=True, text=True, timeout=300)
    assert res.returncode == 0, res.stdout + res.stderr
    assert _foto(hogar, hogar / "cwd") == antes
