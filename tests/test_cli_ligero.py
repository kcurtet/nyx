"""Guarda de imports perezosos de los subcomandos ligeros del CLI (spec #31, M6; #34).

`nyx toggle|start|stop|cancel|hush|say|order|config|mode|record status|record stop` se lanzan desde
atajos del escritorio en cada pulsación: solo hablan con el servicio por el canal de control (o leen
la config) y tienen que arrancar en ~0,1 s, no en los 1-2 s que cuesta cargar ctranslate2,
faster_whisper, sounddevice, ptts, pystray, gi o PIL. El resto de la suite no lo ve: importa
nyx.app en un intérprete que ya cargó media suite, y un import de nivel superior nuevo pasa
desapercibido.

Cada caso arranca un intérprete limpio —un subproceso con HOME y XDG_* temporales puestos por este
test, no por conftest: la config y el estado del usuario real no se tocan—, importa `nyx.app`,
ejecuta el subcomando contra un canal de control inexistente y recoge del hijo qué módulos
prohibidos quedaron en `sys.modules`. La guarda mira lo CARGADO, no el texto: un import dentro de
una función que el subcomando no ejecuta no cuenta (verificado por mutación en la issue).

En Linux el socket de control se aísla con XDG_RUNTIME_DIR. En Windows el puerto TCP es una
constante sin variable de entorno: si algo escucha en él (el servicio en marcha) los casos con canal
se saltan; en el CI de Windows no hay servicio y corren los 11.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from nyx.config import IS_WINDOWS  # no sys.platform: conftest lo pone en «linux» durante toda la suite
from nyx.hotkey import CONTROL_PORT

PROHIBIDOS = ("ctranslate2", "faster_whisper", "sounddevice", "ptts", "pystray", "gi", "PIL")
MARCA = "#nyx-cargados#"  # precede a la línea JSON del hijo: log() también escribe en stdout
NO_EN_MARCHA = "nyx no está en marcha"  # lo que imprime el CLI cuando el canal no responde

# (argumentos tras `nyx`, ¿habla con el canal de control?): la lista de M6, ni uno más ni uno menos.
# Con canal → el socket/puerto no existe → rc 1 y «nyx no está en marcha». Sin canal → rc 0.
CASOS = [
    pytest.param(["toggle"], True, id="nyx toggle"),
    pytest.param(["start"], True, id="nyx start"),
    pytest.param(["stop"], True, id="nyx stop"),
    pytest.param(["cancel"], True, id="nyx cancel"),
    pytest.param(["hush"], True, id="nyx hush"),
    pytest.param(["say", "texto"], True, id='nyx say "texto"'),
    pytest.param(["order", "texto"], True, id='nyx order "texto"'),
    pytest.param(["config"], False, id="nyx config"),
    pytest.param(["mode"], False, id="nyx mode"),
    pytest.param(["record", "status"], True, id="nyx record status"),
    pytest.param(["record", "stop"], True, id="nyx record stop"),
]

# El hijo importa el punto de entrada, corre el subcomando y, pase lo que pase, informa al final.
# sys.exit("texto") lo emula él mismo (el intérprete, al no propagarse la excepción, no lo haría).
HIJO = f"""
import json, sys
import nyx.app as app
PROHIBIDOS = {PROHIBIDOS!r}
sys.argv = ["nyx", *sys.argv[1:]]
try:
    try:
        app.main()
        rc = 0
    except SystemExit as e:
        rc = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        if not isinstance(e.code, int) and e.code is not None:
            print(e.code, file=sys.stderr)
finally:
    sys.stdout.flush()
    cargados = sorted(m for m in sys.modules if any(m == p or m.startswith(p + ".") for p in PROHIBIDOS))
    print({MARCA!r} + json.dumps(dict(cargados=cargados, app=app.__file__)), flush=True)
sys.exit(rc)
"""


def _entorno(tmp_path: Path) -> dict[str, str]:
    """El del runner con un hogar temporal: config, estado, socket de control y, en Windows,
    APPDATA/LOCALAPPDATA y USERPROFILE propios (`Path.home()` mira HOME en Linux y USERPROFILE en
    Windows). Son variables que config.py lee AL IMPORTAR: van en el entorno del hijo, no en un
    monkeypatch de la suite. Sin PYTHONPATH: hereda el del runner (la instalación editable bajo
    `uv run`); una copia mutada bajo /tmp se impone con PYTHONPATH sin que este test lo pise."""
    hogar = tmp_path / "hogar"
    return {**os.environ, "HOME": str(hogar), "USERPROFILE": str(hogar),
            "XDG_CONFIG_HOME": str(tmp_path / "config"), "XDG_STATE_HOME": str(tmp_path / "estado"),
            "XDG_RUNTIME_DIR": str(tmp_path / "runtime"),
            "APPDATA": str(tmp_path / "appdata"), "LOCALAPPDATA": str(tmp_path / "localappdata")}


def _escucha_el_puerto_de_control() -> bool:
    """Windows: ¿hay algo en 127.0.0.1:CONTROL_PORT? (el servicio de nyx, si está en marcha)"""
    try:
        with socket.create_connection(("127.0.0.1", CONTROL_PORT), timeout=1):
            return True
    except OSError:
        return False


@pytest.mark.parametrize("args, canal", CASOS)
def test_el_subcomando_ligero_no_carga_modulos_pesados(args, canal, tmp_path):
    """Un intérprete limpio por subcomando: corre `nyx <args>` y ninguno de PROHIBIDOS queda cargado."""
    comando = f"nyx {' '.join(args)}"
    if canal and IS_WINDOWS and _escucha_el_puerto_de_control():
        pytest.skip(f"servicio nyx en marcha en 127.0.0.1:{CONTROL_PORT}: la guarda no puede aislarse "
                    "en Windows sin un puerto configurable")
    # cwd=tmp_path: con -c el primer entry de sys.path es el directorio actual; desde la raíz del
    # repo `import nyx` resolvería al árbol real y una copia mutada (PYTHONPATH) nunca ganaría.
    # utf-8: _utf8_console() reconfigura la salida del hijo a utf-8 (la consola de Windows es cp1252).
    res = subprocess.run([sys.executable, "-c", HIJO, *args], env=_entorno(tmp_path), cwd=tmp_path,
                         capture_output=True, encoding="utf-8", errors="replace", timeout=60)
    linea = next((linea for linea in res.stdout.splitlines() if linea.startswith(MARCA)), None)
    assert linea is not None, f"`{comando}`: el intérprete limpio no llegó a informar (rc {res.returncode})\n" \
                              f"--- stdout ---\n{res.stdout}\n--- stderr ---\n{res.stderr}"
    informe = json.loads(linea[len(MARCA):])
    salida = f"`{comando}` (rc {res.returncode})\n--- stdout ---\n{res.stdout}\n--- stderr ---\n{res.stderr}"
    if canal:  # el subcomando llegó hasta el canal: falló por eso y no antes (si no, cargaría menos)
        assert res.returncode == 1 and NO_EN_MARCHA in res.stderr, salida
    else:  # config crea la config bajo el XDG_CONFIG_HOME temporal; mode sin argumentos la lee
        assert res.returncode == 0, salida
    assert informe["cargados"] == [], (f"`{comando}` cargó {', '.join(informe['cargados'])}: los subcomandos ligeros "
                                        f"arrancan en cada pulsación y no pueden importar módulos pesados (spec #31, "
                                        f"M6); nyx.app venía de {informe['app']}")
