"""La respuesta del comando de control «mode» (contrato de #16) se interpreta UNA vez, junto al
vocabulario del modo (config.interpretar_respuesta_mode): el tray y el CLI componen cada uno su
mensaje con los mismos hechos (review de #19, I2). Canal, notificador e icono fingidos; nada real."""
import sys

import pytest

import nyx.app
import nyx.hotkey
import nyx.migrate
import nyx.platform_env
import nyx.tray as tray
from nyx import config


# --- la interpretación, en un solo sitio -----------------------------------------------
@pytest.mark.parametrize("cruda, esperado", [
    ('{"ok": true, "mode": "ordenes", "changed": true}', (True, "ordenes", True, True, "", False)),
    ('{"ok": true, "mode": "dictar", "changed": false}', (True, "dictar", False, True, "", False)),
    ('{"ok": false, "persisted": false, "error": "TOML roto"}', (False, None, None, False, "TOML roto", False)),
    ('{"ok": false, "persisted": true, "error": "herdr no arranca"}', (False, None, None, True, "herdr no arranca", False)),
    # fuera del contrato: no se sabe qué pasó (ni si la config cambió)
    ("unknown", (False, None, None, None, "unknown", True)),  # servicio de la versión anterior
    ("error: boom", (False, None, None, None, "error: boom", True)),  # el servidor: excepción del handler
    ("", (False, None, None, None, "sin respuesta", True)),
    ('["no", "dict"]', (False, None, None, None, '["no", "dict"]', True)),  # JSON que no es un objeto
    ('{"mode": "ordenes"}', (False, None, None, None, '{"mode": "ordenes"}', True)),  # sin «ok»
], ids=["aplicado", "ya-estaba", "no-persistido", "persistido-no-aplicado", "servicio-viejo", "error-servidor",
        "vacía", "json-no-dict", "sin-ok"])
def test_interpretar_respuesta_mode(cruda, esperado):
    res = config.interpretar_respuesta_mode(cruda)
    assert (res.ok, res.modo, res.cambio, res.persistido, res.error, res.desconocido) == esperado
