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


# --- el tray y el CLI dicen lo mismo ante una respuesta fuera del contrato -----------------
class _Icono:
    def update_menu(self):
        pass

    def stop(self):
        pass


def _hecho(cruda: str) -> str:
    return f"nyx no confirma el cambio (respuesta: «{cruda}»)"


def _tray(monkeypatch, cruda):
    """Un Tray arriba en dictar cuyo canal de control contesta `cruda` a «mode»."""
    avisos = []
    monkeypatch.setattr(tray, "notify", lambda title, body="": avisos.append((title, body)))
    monkeypatch.setattr(tray, "fetch_status", lambda: {"mode": config.DICTAR, "stt_ready": True})
    monkeypatch.setattr(tray, "send_command", lambda cmd, payload="", timeout=5: cruda)
    t = tray.Tray()
    t.step(_Icono())
    return t, avisos


def _cli(monkeypatch, tmp_path, cruda):
    """`nyx mode ordenes` con el canal fingido: como tests/test_modo._cli, sin migración ni
    prepare() reales (podrían tocar la config del runner o re-ejecutar pytest)."""
    p = tmp_path / "nyx" / "config.toml"
    p.parent.mkdir(parents=True)
    p.write_text("[orders]\nenabled = false\n", encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", p)
    monkeypatch.setattr(config, "CONFIG_DIR", p.parent)
    monkeypatch.setattr(nyx.migrate, "run", lambda home=None: [])
    monkeypatch.setattr(nyx.platform_env, "prepare", lambda: None)
    monkeypatch.setattr(nyx.hotkey, "send_command", lambda cmd, payload="", timeout=5: cruda)
    monkeypatch.setattr(sys, "argv", ["nyx", "mode", "ordenes"])
    nyx.app.main()
    return p


@pytest.mark.parametrize("cruda", ["unknown", "error: boom"], ids=["servicio-viejo", "error-servidor"])
def test_tray_y_cli_dicen_lo_mismo_ante_una_respuesta_fuera_del_contrato(monkeypatch, tmp_path, capsys, cruda):
    # el tray no persiste por su cuenta: dice el hecho y el menú sigue diciendo lo que el status dice
    t, avisos = _tray(monkeypatch, cruda)
    t.toggle_mode(_Icono())
    [(titulo, cuerpo)] = avisos
    assert _hecho(cruda) in cuerpo and "sin confirmar" in titulo
    assert "no se ha cambiado nada" not in titulo + cuerpo  # sin saberlo, no lo afirma
    assert not t.en_ordenes()
    # el CLI (#16 F1): persiste y avisa de que aplica al reiniciar — con el mismo hecho
    p = _cli(monkeypatch, tmp_path, cruda)
    out = capsys.readouterr().out
    assert _hecho(cruda) in out and "reiniciar el servicio" in out and "en caliente" not in out
    assert "enabled = true" in p.read_text(encoding="utf-8")  # no se pierde el cambio
