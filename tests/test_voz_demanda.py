"""Voz bajo demanda en el servicio (spec 010, #18): no se carga al arrancar; la primera petición
espera con «cargando voz…»; el status distingue no pedida / cargando / lista / fallida.

El servicio arranca con el arnés de test_modo (todo falso: stt, grabación, salida, ui, tecla,
canal de control, orquestadora) salvo la voz: el Speaker REAL sobre el módulo ptts y la salida
de audio falsos de test_gpu_libre, para observar de verdad sus estados y sus esperas. Nunca
hardware, red, procesos ni la config del runner."""
import json
import threading
import time
from pathlib import Path

import test_modo as arnes
from test_gpu_libre import _esperar, _sin_salida_de_audio, _tts_falso

from nyx import tts

RAIZ = Path(__file__).resolve().parents[1]


def _en_hilo(fn):
    """Lanza `fn` en un hilo y devuelve (hilo, lista_resultado): para probar que una llamada espera."""
    res = []
    t = threading.Thread(target=lambda: res.append(fn()))
    t.start()
    return t, res


def _status(h) -> dict:
    return json.loads(h["status"]())


def _servicio(monkeypatch, tmp_path, toml=None, lenta=False, **kw) -> tuple[dict, arnes._Caja, dict]:
    """El servicio con el Speaker real sobre ptts falso (la caja del fake: `inits`, `hablado`,…)
    en la config de prueba; `lenta`: cada construcción de la voz queda aparcada hasta `out`."""
    voz = _tts_falso(monkeypatch)
    _sin_salida_de_audio(monkeypatch)
    voz["lenta"] = lenta
    h, caja = arnes._servicio(monkeypatch, tmp_path, toml if toml is not None else arnes._con_voz(), voz_real=True, **kw)
    return h, caja, voz


def _leido(h, voz, *frases):
    """Espera a que la voz haya leído `frases` y a que deje de hablar (el gate de «Liberar GPU»)."""
    _esperar(lambda: voz["hablado"] == list(frases), f"la lectura de {frases}")
    _esperar(lambda: not _status(h)["speaking"], "el fin de la lectura")


# ------------------------------------------------- criterio 1: al arrancar no se carga
def test_al_arrancar_no_se_carga_la_voz_ni_el_log_dice_phonon_listo(monkeypatch, tmp_path):
    h, _caja, voz = _servicio(monkeypatch, tmp_path)
    time.sleep(0.1)  # margen para un hipotético hilo de carga del arranque
    st = _status(h)
    assert st["tts_state"] == tts.NO_PEDIDA and st["tts_ready"] is False  # «no pedida»: sin cargar
    assert voz["inits"] == 0 and "phonon listo" not in arnes._log()


# ------------------------------------------------- criterio 2: la primera petición espera
def test_nyx_say_con_la_voz_sin_cargar_muestra_cargando_espera_la_carga_y_habla(monkeypatch, tmp_path):
    h, caja, voz = _servicio(monkeypatch, tmp_path, lenta=True)
    t, res = _en_hilo(lambda: h["say"]("hola."))
    assert voz["in"].wait(5)
    assert res == [] and voz["hablado"] == []  # la petición espera…
    assert ("ui", "busy", "cargando voz…") in caja.eventos  # …mostrando «cargando voz…»
    assert _status(h)["tts_state"] == tts.CARGANDO
    voz["out"].set()
    t.join(5)
    _leido(h, voz, "hola.")
    assert "[tts] phonon listo" in arnes._log() and _status(h)["tts_state"] == tts.LISTA
    assert res == [None]  # say() del servicio no devuelve nada: el canal ya había respondido «ok»


def test_con_la_voz_ya_cargada_otra_peticion_no_muestra_cargando_ni_construye_otro_motor(monkeypatch, tmp_path):
    h, caja, voz = _servicio(monkeypatch, tmp_path)
    h["say"]("uno.")
    _leido(h, voz, "uno.")
    caja.eventos.clear()
    h["say"]("dos.")
    _leido(h, voz, "uno.", "dos.")
    assert not [e for e in caja.eventos if e[:2] == ("ui", "busy")]  # sin «cargando voz…»
    assert voz["inits"] == 1  # ni un segundo motor


# ------------------------------------------------- criterio 4: leer la selección y «léeme esto»
def test_leer_la_seleccion_con_la_voz_sin_cargar_espera_la_carga_y_lee(monkeypatch, tmp_path):
    monkeypatch.setattr(arnes._Output, "selection", lambda self, mode="copy": "texto seleccionado.")
    h, caja, voz = _servicio(monkeypatch, tmp_path, lenta=True)
    t, _res = _en_hilo(lambda: h["read"]())
    assert voz["in"].wait(5) and voz["hablado"] == []  # espera la carga…
    assert ("ui", "busy", "cargando voz…") in caja.eventos  # …mostrándolo
    voz["out"].set()
    t.join(5)
    _leido(h, voz, "texto seleccionado.")


def test_leeme_esto_con_la_voz_sin_cargar_espera_la_carga_y_lee(monkeypatch, tmp_path):
    monkeypatch.setattr(arnes._Output, "selection", lambda self, mode="copy": "texto seleccionado.")
    h, caja, voz = _servicio(monkeypatch, tmp_path, dictado="léeme esto", lenta=True)
    h["start"]()
    h["stop"]()
    assert voz["in"].wait(5) and voz["hablado"] == []
    _esperar(lambda: ("ui", "busy", "cargando voz…") in caja.eventos, "«cargando voz…»")
    voz["out"].set()
    _leido(h, voz, "texto seleccionado.")
    assert not [e for e in caja.eventos if e[0] == "emit"]  # no se pega nada: es una orden local de voz


# ------------------------------------------------- criterio 7: [tts] enabled = false
def test_con_la_voz_desactivada_en_la_config_el_status_lo_dice_y_no_se_carga_nunca(monkeypatch, tmp_path):
    h, _caja, voz = _servicio(monkeypatch, tmp_path, arnes.CFG_SIN_CLAVE)  # [tts] enabled = false
    assert _status(h)["tts_state"] == tts.DESACTIVADA
    h["say"]("hola.")
    h["read"]()
    assert voz["inits"] == 0 and _status(h)["tts_state"] == tts.DESACTIVADA
    assert "desactivado en la config" in arnes._log()


# ------------------------------------------------- criterio 6: los campos viejos, coherentes con el estado
def test_el_status_mantiene_tts_ready_y_tts_loading_coherentes_con_el_estado(monkeypatch, tmp_path):
    """Contrato para el tray de main y el doctor (#20): `tts_ready` = lista; `tts_loading` =
    veredicto pendiente (cargando o aún no pedida: nunca «fallida» antes de intentarlo)."""
    h, _caja, voz = _servicio(monkeypatch, tmp_path, lenta=True)
    assert (_status(h)["tts_ready"], _status(h)["tts_loading"]) == (False, True)  # no pedida
    t, _res = _en_hilo(lambda: h["say"]("uno."))
    assert voz["in"].wait(5)
    assert (_status(h)["tts_ready"], _status(h)["tts_loading"]) == (False, True)  # cargando
    voz["out"].set()
    t.join(5)
    _leido(h, voz, "uno.")
    assert (_status(h)["tts_ready"], _status(h)["tts_loading"]) == (True, False)  # lista
