"""El log de nyx (spec 031, M3/M4 — #32): línea con fecha y nivel, filtro por `[log] level` y
rotación a 1 MiB. Todo bajo el LOG_PATH temporal de conftest y con LOG_MAX_BYTES pequeño: nunca
el log real del runner."""
from __future__ import annotations

import inspect
import re
import time

import pytest

from nyx import config

FORMATO = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (DEBUG|INFO|WARN|ERROR) (.*)$")
NIVELES = ("debug", "info", "warn", "error")


def _al_fichero(monkeypatch) -> None:
    """log() abre el LOG_PATH temporal del test en lugar del sumidero de conftest."""
    monkeypatch.setattr(config, "_log_file", None)


def _salida(capsys) -> list[str]:
    return capsys.readouterr().out.splitlines()


def _fichero() -> list[str]:
    return config.LOG_PATH.read_text(encoding="utf-8").splitlines() if config.LOG_PATH.exists() else []


def _nivel_y_mensaje(lineas: list[str]) -> list[str]:
    """`NIVEL mensaje` de cada línea, exigiendo el formato completo y la fecha de hoy."""
    out = []
    for linea in lineas:
        m = FORMATO.match(linea)
        assert m, f"formato de línea: {linea!r}"
        assert m[1][:10] == time.strftime("%Y-%m-%d")
        out.append(f"{m[2]} {m[3]}")
    return out


# --- criterios 1 y 3: `AAAA-MM-DD HH:MM:SS NIVEL mensaje`, con el nivel filtrando -----------------
def test_una_linea_lleva_fecha_nivel_y_mensaje_en_la_salida_y_en_el_fichero(capsys, monkeypatch):
    """Escrita antes de load() (las migraciones del arranque): sin config cargada rige info y el
    formato nuevo, sin error."""
    _al_fichero(monkeypatch)
    config.log("hola", 42, "[stt 0.42s]")
    [salida] = _salida(capsys)
    assert _nivel_y_mensaje([salida]) == ["INFO hola 42 [stt 0.42s]"]
    assert _fichero() == [salida]  # el fichero recibe la misma línea que la salida


@pytest.mark.parametrize("configurado, visibles", [
    ("info", ["INFO línea info", "WARN línea warn", "ERROR línea error"]),  # criterio 1 (defecto): debug no aparece
    ("debug", ["DEBUG línea debug", "INFO línea info", "WARN línea warn", "ERROR línea error"]),
    ("warn", ["WARN línea warn", "ERROR línea error"]),
    ("error", ["ERROR línea error"]),
], ids=["info", "debug", "warn", "error"])
def test_el_nivel_configurado_filtra_lo_mismo_la_salida_y_el_fichero(capsys, monkeypatch, configurado, visibles):
    _al_fichero(monkeypatch)
    monkeypatch.setattr(config, "LOG_LEVEL", configurado)
    for nivel in NIVELES:
        config.log(f"línea {nivel}", level=nivel)
    assert _nivel_y_mensaje(_salida(capsys)) == visibles
    assert _nivel_y_mensaje(_fichero()) == visibles


def test_sin_nivel_la_llamada_es_info_las_llamadas_existentes_siguen_validas(capsys, monkeypatch):
    _al_fichero(monkeypatch)
    config.log("[modo] dictar → ordenes (origen: CLI)")  # las 69 llamadas existentes no pasan level
    assert _nivel_y_mensaje(_salida(capsys)) == ["INFO [modo] dictar → ordenes (origen: CLI)"]


def test_level_es_solo_por_clave():
    """API fijada: `log(*parts, level="info")`; nada posicional después de las partes del mensaje."""
    parametros = inspect.signature(config.log).parameters
    assert list(parametros) == ["parts", "level"]
    assert parametros["level"].kind is inspect.Parameter.KEYWORD_ONLY and parametros["level"].default == "info"
