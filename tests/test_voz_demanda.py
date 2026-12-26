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


def _servicio(monkeypatch, tmp_path, toml=None, lenta=False, fallos=0, **kw) -> tuple[dict, arnes._Caja, dict]:
    """El servicio con el Speaker real sobre ptts falso (la caja del fake: `inits`, `hablado`,…)
    en la config de prueba (con la voz activada); `lenta`: cada construcción de la voz queda
    aparcada hasta `out`; `fallos`: las primeras construcciones que revientan."""
    voz = _tts_falso(monkeypatch, fallos=fallos)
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


def test_tts_loading_nunca_es_true_en_fallida_ni_en_desactivada(monkeypatch, tmp_path):
    """Contrato de compatibilidad (ronda #18 F1): `tts_ready` solo en «lista»; `tts_loading`
    (veredicto pendiente) JAMÁS en «fallida» ni en «desactivada» — un doctor que solo conozca los
    campos viejos no debe leer «cargando» donde hay un fallo o una voz apagada."""
    h, _caja, _voz = _servicio(monkeypatch, tmp_path, fallos=1)
    h["say"]("hola.")
    assert _status(h)["tts_state"] == tts.FALLIDA
    assert (_status(h)["tts_ready"], _status(h)["tts_loading"]) == (False, False)
    h, _caja, _voz = _servicio(monkeypatch, tmp_path, arnes.CFG_SIN_CLAVE)  # [tts] enabled = false
    assert _status(h)["tts_state"] == tts.DESACTIVADA
    assert (_status(h)["tts_ready"], _status(h)["tts_loading"]) == (False, False)


# ------------------------------------------------- criterio 5: una orden lanza la carga en segundo plano
def test_una_orden_no_espera_la_voz_la_carga_arranca_en_segundo_plano_y_la_respuesta_suena(monkeypatch, tmp_path):
    monkeypatch.setattr(arnes.o.shutil, "which", lambda c: "/usr/bin/pi" if c == "pi" else None)
    monkeypatch.setattr(arnes.o, "STATE_DIR", tmp_path / "state")
    spawns, responde = [], threading.Event()

    class _PiQueTarda(arnes._PiOneShot):  # responde «Son las cinco»… cuando el test lo suelta
        def communicate(self):
            responde.wait(5)
            return super().communicate()

    monkeypatch.setattr(arnes.o.subprocess, "Popen",
                        lambda cmd, **kw: spawns.append(_PiQueTarda(cmd, "Son las cinco", kw)) or spawns[-1])
    h, _caja, voz = _servicio(monkeypatch, tmp_path, arnes._con_voz(arnes._ordenes()), lenta=True, real=True)
    t0 = time.monotonic()
    h["order"]("¿qué hora es?")
    assert time.monotonic() - t0 < 1.0  # el envío devuelve en cuanto sale: no espera la carga de la voz
    _esperar(lambda: len(spawns) == 1, "el pi lanzado con la orden")
    assert voz["in"].wait(5) and _status(h)["tts_state"] == tts.CARGANDO  # la carga arrancó sola, en segundo plano…
    time.sleep(0.1)
    assert voz["hablado"] == [] and not responde.is_set()  # …sin esperar a la respuesta del agente
    responde.set()
    time.sleep(0.1)
    assert voz["hablado"] == []  # la respuesta por voz espera la carga…
    voz["out"].set()
    _leido(h, voz, "Son las cinco")  # …y suena


# ------------------------------------------------- criterio 8: la carga falla; reintento
def test_si_la_carga_falla_la_peticion_no_se_cuelga_lo_dice_el_log_y_un_reintento_vuelve_a_cargar(monkeypatch, tmp_path):
    h, caja, voz = _servicio(monkeypatch, tmp_path, fallos=1)
    h["say"]("primera.")  # no se cuelga
    assert ("ui", "error", "no se pudo leer (mira el log)") in caja.eventos
    assert _status(h)["tts_state"] == tts.FALLIDA and "[tts] no disponible: sin red" in arnes._log()
    assert "ERROR [tts] no disponible: sin red" in arnes._log()  # #32: la voz no carga y no se recupera sola: error
    voz["lenta"] = True
    t, _res = _en_hilo(lambda: h["say"]("segunda."))
    assert voz["in"].wait(5)
    assert ("ui", "busy", "cargando voz…") in caja.eventos  # vuelve a mostrarse «cargando voz…»…
    assert _status(h)["tts_state"] == tts.CARGANDO  # …y espera a la carga nueva
    voz["out"].set()
    t.join(5)
    _leido(h, voz, "segunda.")
    assert _status(h)["tts_state"] == tts.LISTA


# ------------------------------------------------- criterio 9: «Liberar GPU» → «Usar GPU»
def test_liberar_y_usar_gpu_recargan_whisper_y_la_voz_queda_sin_cargar_hasta_que_se_pide(monkeypatch, tmp_path):
    recargas = []
    monkeypatch.setattr(arnes._Stt, "load_async", lambda self: recargas.append(1))
    h, _caja, voz = _servicio(monkeypatch, tmp_path)
    h["say"]("uno.")
    _leido(h, voz, "uno.")
    assert h["gpu"]("") == "" and _status(h)["gpu_free"] is True  # Liberar GPU
    assert _status(h)["tts_state"] == tts.NO_PEDIDA
    assert h["gpu"]("") == "" and _status(h)["gpu_free"] is False  # Usar GPU
    assert recargas == [1]  # Whisper se recarga…
    time.sleep(0.1)
    assert voz["inits"] == 1 and _status(h)["tts_state"] == tts.NO_PEDIDA  # …y la voz NO: vuelve bajo demanda
    h["say"]("dos.")
    _leido(h, voz, "uno.", "dos.")
    assert voz["inits"] == 2


# ------------------------------------------------- criterio 10: en GPU libre, la voz no toca el modo
def test_en_gpu_libre_la_voz_vuelve_al_pedirse_y_el_modo_sigue_activo(monkeypatch, tmp_path):
    from nyx import tray

    h, _caja, voz = _servicio(monkeypatch, tmp_path)
    assert h["gpu"]("") == ""  # Liberar GPU, con la voz sin cargar
    h["order"]("¿qué hora es?")  # una orden: la voz se carga en segundo plano
    _esperar(lambda: _status(h)["tts_state"] == tts.LISTA, "la voz lista")
    st = _status(h)
    assert st["gpu_free"] is True  # el modo GPU libre sigue activo (D8)…
    icono = tray.Tray()
    icono.status = st
    assert icono.gpu_label() == "Usar GPU (carga modelo)"  # …y el tray sigue ofreciendo «Usar GPU»
    h["say"]("hola.")
    _leido(h, voz, "hola.")
    assert _status(h)["gpu_free"] is True and voz["inits"] == 1  # con nyx say, igual


# ------------------------------------------------- builder-check: «Liberar GPU» con la voz cargándose
def test_liberar_gpu_mientras_la_voz_carga_en_segundo_plano_responde_y_la_carga_se_descarta(monkeypatch, tmp_path):
    h, _caja, voz = _servicio(monkeypatch, tmp_path, lenta=True)
    h["order"]("¿qué hora es?")  # lanza la carga en segundo plano, con la voz sin cargar
    assert voz["in"].wait(5) and _status(h)["tts_state"] == tts.CARGANDO
    t0 = time.monotonic()
    assert h["gpu"]("") == ""  # Liberar GPU
    assert time.monotonic() - t0 < 1.0  # responde ya: no espera los 4-9 s de la carga (el tray del main diría «ocupado»)
    st = _status(h)
    assert st["gpu_free"] is True and st["tts_state"] == tts.NO_PEDIDA
    voz["out"].set()
    _esperar(lambda: "descartado" in arnes._log(), "el descarte de la carga")
    assert _status(h)["tts_state"] == tts.NO_PEDIDA and _status(h)["tts_ready"] is False
    assert "phonon listo" not in arnes._log()  # ESA carga no deja la voz dentro (si luego se pide, se carga: D8)


# ------------------------------------------------- criterio 12: documentación (R9)
def test_el_readme_dice_que_la_voz_se_carga_bajo_demanda():
    readme = (RAIZ / "README.md").read_text(encoding="utf-8")
    leer = readme[readme.index("## Leer en voz alta"):readme.index("## Transcribir audio y vídeo")]
    assert "bajo demanda" in leer and "cargando voz…" in leer  # la primera vez que hace falta, con «cargando voz…»
    bandeja = readme[readme.index("## Icono en la bandeja"):readme.index("## Nyx: órdenes por voz")]
    assert "Usar GPU" in bandeja and "solo Whisper" in bandeja and "bajo demanda" in bandeja
