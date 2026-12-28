"""El servicio con dictado en vivo (spec #41, #48): criterios 1-6, 12 y 13 del ticket y el fallback del
orquestador, por el camino completo de app.run() con el arnés de test_modo —todo falso: recorder que
entrega bloques, VAD por ventana, stt por audio con puerta (el modelo lento lo decide el test), ui con el
PillModel de verdad—. El audio avanza empujando bloques; las esperas son a eventos, nunca al reloj.
Nunca el micro, ni el modelo real, ni el servicio real."""
from __future__ import annotations

import json
import re
import threading
import time
import types

import numpy as np
import pytest
import test_modo as arnes
from test_dictado import _Reloj  # el reloj del hilo en vivo (los tests del hilo lo comparten)
from test_doctor_test import _celda, _durante_la_siesta
from test_log_transcripts import (  # los helpers del log sin texto (#35)
    _con_transcripts,
    _lineas_con_nivel,
    _sin_ninguno,
)
from test_modo import _VAD, BLOQUE, CFG_SIN_CLAVE, SR, _silencio, _VADQueMuere, _voz

import nyx.dictado

TEXTOS = {0.5: "uno", 0.6: "dos", 0.7: "tres"}


class _SttPorAudio:
    """stt falso del servicio: una frase → su texto por amplitud (`textos`), el audio entero (bytes) →
    `entero`. Con `puerta`, cada transcripción espera a que el test la abra (solo las primeras `atascadas`
    llamadas, si se dice); con `falla` (un texto o varios), esa frase lanza `error` o `fallo en <texto>`;
    con `reloj`, cada llamada avanza 2 s su reloj (el del hilo: así se sabe cuánto «trabajó»)."""

    def __init__(self, caja, entero: str, textos=TEXTOS, puerta=None, falla=None, atascadas=None, error=None, reloj=None):
        self.caja, self.entero, self.textos, self.puerta = caja, entero, dict(textos), puerta
        self.falla = (falla,) if isinstance(falla, str) else tuple(falla or ())
        self.error, self.atascadas, self.reloj = error, atascadas, reloj
        self.llamadas, self.en_stt = 0, threading.Event()

    def transcribe(self, audio):
        texto = self.entero if isinstance(audio, bytes) else self.textos.get(round(float(np.abs(audio).max()), 2), "?")
        self.caja.eventos.append(("stt", texto, len(audio)))
        self.llamadas += 1
        if self.reloj is not None:
            self.reloj.t += 2.0  # 2 s en el modelo, diga lo que diga
        if self.puerta is not None and (self.atascadas is None or self.llamadas <= self.atascadas):
            self.en_stt.set()
            self.puerta.wait(5)
        if texto in self.falla:
            raise self.error or RuntimeError(f"fallo en {texto}")
        return texto


def _servicio(monkeypatch, tmp_path, toml=CFG_SIN_CLAVE, dictado="", textos=TEXTOS, puerta=None, falla=None, atascadas=None,
              error=None, reloj=None):
    """El servicio arrancado con el stt por audio instalado. Devuelve (handlers, caja, recorder, ui, stt)."""
    h, caja = arnes._servicio(monkeypatch, tmp_path, toml, dictado=dictado)
    rec, stt, ui = _celda(h["start"], "rec"), _celda(h["stop"], "stt"), _celda(h["stop"], "ui")
    por_audio = _SttPorAudio(caja, dictado, textos, puerta, falla, atascadas, error, reloj)
    monkeypatch.setattr(stt, "transcribe", por_audio.transcribe)
    return h, caja, rec, ui, por_audio


def _stts(caja) -> list[str]:
    return [e[1] for e in caja.eventos if e[0] == "stt"]


def _vivos() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "nyx-dictado"]


def _sin_hilos(caja) -> None:
    arnes._esperar(lambda: not _vivos(), caja.eventos, "la parada del hilo de dictado")


def _live(caja, texto: str) -> None:
    arnes._esperar(lambda: ("ui", "live", texto) in caja.eventos, caja.eventos, f"«{texto}» en la píldora")


def _pegado(caja, texto: str) -> None:
    arnes._esperar(lambda: ("emit", texto) in caja.eventos, caja.eventos, f"pegar «{texto}»")


def _sin_pegar(caja) -> None:
    assert not [e for e in caja.eventos if e[0] in ("emit", "enter")], caja.eventos


# ---------------------------------------------------------------- criterio 1: dos frases con pausa
def test_dos_frases_la_primera_en_la_pildora_antes_de_la_segunda_y_al_terminar_se_pega_todo(monkeypatch, tmp_path):
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path)
    h["start"]()
    assert ui.m.timer is True and ui.m.text == "0:00"  # hasta la primera frase, el cronómetro de siempre
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4))
    _live(caja, "uno")  # la pausa cerró la primera: en la píldora antes de que la segunda exista
    assert ui.m.timer is False and ui.m.text == "uno" and ui.m.dot == "rec" and ui.m.show_meter  # sin cronómetro, punto rojo y vúmetro
    rec.empujar(_voz(1.0, 0.6), _silencio(0.4))
    _live(caja, "uno dos")  # la segunda, antes de terminar
    h["stop"]()
    _pegado(caja, "uno dos")
    assert _stts(caja) == ["uno", "dos"]  # una pasada por frase en el hilo…
    assert not [e for e in caja.eventos if e[0] == "stt" and e[2] == 5]  # …y ninguna con el audio entero (b"audio")
    assert [e for e in caja.eventos if e[0] == "ui"][-2:] == [("ui", "busy", "transcribiendo"), ("ui", "done", "uno dos")]


# ---------------------------------------------------------------- criterio 2: terminar a mitad de frase
def test_terminar_a_mitad_de_frase_la_cola_se_transcribe_se_pega_y_la_pildora_dijo_transcribiendo(monkeypatch, tmp_path):
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path)
    h["start"]()
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4))
    _live(caja, "uno")
    rec.empujar(_voz(1.0, 0.6))  # la segunda, sin pausa final
    h["stop"]()
    _pegado(caja, "uno dos")
    assert _stts(caja) == ["uno", "dos"]  # la última frase se transcribe igualmente
    assert caja.eventos.index(("ui", "busy", "transcribiendo")) < next(i for i, e in enumerate(caja.eventos) if e[:2] == ("stt", "dos"))
    assert ("ui", "live", "uno dos") not in caja.eventos  # tras soltar, «transcribiendo» manda en la píldora (M4)
    assert ui.m.cola is False and ui.m.text == "uno dos" and ui.m.dot == "ok"


# ---------------------------------------------------------------- criterio 3: cancelar
def test_cancelar_nada_en_el_portapapeles_pildora_oculta_y_hilo_parado(monkeypatch, tmp_path):
    puerta = threading.Event()
    h, caja, rec, ui, stt = _servicio(monkeypatch, tmp_path, puerta=puerta)
    h["start"]()
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4))
    assert stt.en_stt.wait(5)  # la frase está en el modelo…
    h["cancel"]()  # …otra tecla mientras mantengo
    puerta.set()  # …la transcripción en curso acaba
    _sin_hilos(caja)  # …y el hilo para en limpio: sin hilos vivos tras la prueba
    assert json.loads(h["status"]())["recording"] is False
    _sin_pegar(caja)  # nada en el portapapeles
    assert caja.eventos[-1] == ("ui", "hide") and ui.m.visible is False  # píldora oculta, y nada la resucita
    assert not [e for e in caja.eventos if e[:2] == ("ui", "live")]  # lo que estaba en vuelo no se publicó


def test_por_debajo_de_min_seconds_nada_y_el_hilo_para(monkeypatch, tmp_path):
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path)
    h["start"]()
    rec.started_at = time.monotonic()  # una pulsación corta
    h["stop"]()
    assert ("ui", "hide") in caja.eventos and _stts(caja) == []
    _sin_pegar(caja)
    _sin_hilos(caja)


# ---------------------------------------------------------------- criterio 4: transcripción lenta
def test_con_stt_lento_tres_frases_se_pegan_en_orden_y_el_vumetro_siguio_vivo(monkeypatch, tmp_path):
    """El stt falso «tarda 2 s por frase»: aquí la puerta cerrada mientras el test empuja las otras dos
    frases —la lentitud la decide el test, no el reloj—."""
    puerta = threading.Event()
    h, caja, rec, ui, stt = _servicio(monkeypatch, tmp_path, puerta=puerta)
    h["start"]()
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4))
    assert stt.en_stt.wait(5)  # la primera está en el modelo…
    nivel = ui.m.level_source  # …y la píldora sigue grabando: su vúmetro lee el Recorder en vivo
    desde = caja.eventos.index(("ui", "recording"))  # solo la píldora de ESTE dictado (el arranque ya hizo su «cargando»)
    assert ui.m.visible and ui.m.animating and ui.m.dot == "rec" and callable(nivel)
    rec.empujar(_voz(1.0, 0.6))  # llega voz durante la espera…
    ui.m.tick()
    assert nivel() > 0 and ui.m.levels[-1] == pytest.approx(nivel() ** 0.6)  # …el vúmetro la ve: siguió vivo
    assert ui.m.timer is True and ui.m.text == "0:00"  # y la píldora sigue en «grabando»: la primera frase aún está en el modelo
    rec.empujar(_silencio(0.4), _voz(1.0, 0.7), _silencio(0.4))  # …y la tercera
    assert _stts(caja) == ["uno"]  # en orden: nada se le cuela a la primera
    assert not [e for e in caja.eventos[desde:] if e[:2] == ("ui", "busy") or e == ("ui", "hide")]  # sigue «grabando», pase lo que pase
    puerta.set()  # el modelo acaba
    h["stop"]()
    _pegado(caja, "uno dos tres")
    assert _stts(caja) == ["uno", "dos", "tres"]  # las tres, en orden: el audio de la espera no se perdió


# ---------------------------------------------------------------- criterio 5: interruptor off
def test_en_vivo_false_cronometro_una_sola_transcripcion_al_terminar_y_ninguna_linea_dictado(monkeypatch, tmp_path):
    monkeypatch.setattr(nyx.dictado, "DictadoEnVivo", lambda *a, **k: pytest.fail("con en_vivo = false no se construye el hilo"))
    toml = CFG_SIN_CLAVE + "\n[dictado]\nen_vivo = false\n"
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, toml, dictado="hola que tal")
    assert not _vivos()  # (el patch de arriba ya lo prueba: aquí no se construye ningún hilo)
    h["start"]()
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4))  # el Recorder entrega bloques, pero nadie los escucha
    assert ui.m.timer is True and ui.m.text == "0:00"  # el cronómetro
    h["stop"]()
    _pegado(caja, "hola que tal")
    assert [e for e in caja.eventos if e[0] == "stt"] == [("stt", "hola que tal", 5)]  # una sola, al terminar, con el audio entero
    assert not [e for e in caja.eventos if e[:2] == ("ui", "live")] and "[dictado]" not in arnes._log()


# ---------------------------------------------------------------- criterio 6: solo ruido
def test_solo_ruido_no_se_ha_oido_nada_sin_llamar_al_modelo(monkeypatch, tmp_path):
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path)
    h["start"]()
    rec.empujar(np.full(3 * SR, 0.01, dtype=np.float32))
    h["stop"]()
    arnes._esperar(lambda: ("ui", "error", "no se ha oído nada") in caja.eventos, caja.eventos, "«no se ha oído nada»")
    assert _stts(caja) == [] and ui.m.dot == "err"
    _sin_pegar(caja)


# ---------------------------------------------------------------- criterio 12: tope por tiempo
def test_treinta_segundos_sin_pausa_dos_frases_de_25_y_5_y_se_pega_todo(monkeypatch, tmp_path):
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path)
    h["start"]()
    rec.empujar(_voz(30.0))  # 1000 bloques de una vez, como los entregaría el callback
    h["stop"]()
    _pegado(caja, "uno uno")
    tamaños = [e[2] for e in caja.eventos if e[0] == "stt"]
    assert [round(s / SR, 1) for s in tamaños] == [25.0, 5.0]


# ---------------------------------------------------------------- criterio 13: toggle
def test_en_toggle_el_texto_crece_igual_y_no_hay_cronometro(monkeypatch, tmp_path):
    from nyx.hotkey import PushToTalk

    toml = CFG_SIN_CLAVE + '\n[hotkey]\nmode = "toggle"\n'
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, toml)
    ptt = PushToTalk("toggle", h["start"], h["stop"], h["cancel"])  # la tecla, como la maneja el listener
    ptt.target(True)  # primera pulsación: empieza
    assert ui.m.timer is True
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4))
    _live(caja, "uno")
    rec.empujar(_voz(1.0, 0.6), _silencio(0.4))
    _live(caja, "uno dos")
    assert ui.m.timer is False and ui.m.text == "uno dos" and ui.m.dot == "rec"  # el texto crece, sin cronómetro
    ptt.target(True)  # segunda pulsación: termina
    _pegado(caja, "uno dos")
    assert _stts(caja) == ["uno", "dos"]
    # Lo mismo por el canal de control (`nyx toggle`): misma entrada, mismo camino
    caja.eventos.clear()
    h["toggle"]()
    assert ui.m.timer is True
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4))
    _live(caja, "uno")
    assert ui.m.timer is False and ui.m.text == "uno"
    h["toggle"]()
    _pegado(caja, "uno")
    assert _stts(caja) == ["uno"]


# ---------------------------------------------------------------- el fallback del orquestador
def test_sin_bloques_en_el_sumidero_el_camino_de_hoy_con_el_audio_entero(monkeypatch, tmp_path):
    """El Recorder no entrega bloques (el de la prueba de dictado, uno viejo, o nadie habla todavía):
    exactamente el camino de hoy, una sola transcripción con el audio de stop()."""
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, dictado="hola que tal")
    h["start"]()
    h["stop"]()
    _pegado(caja, "hola que tal")
    assert [e for e in caja.eventos if e[0] == "stt"] == [("stt", "hola que tal", 5)]
    assert not [e for e in caja.eventos if e[:2] == ("ui", "live")]
    assert any(re.fullmatch(r"INFO \[stt \d+\.\d\ds\]", li) for li in _lineas_con_nivel())  # el camino de hoy deja su [stt]: ahí sí es la transcripción
    _sin_hilos(caja)


def test_si_el_hilo_en_vivo_muere_el_dictado_sigue_como_hoy(monkeypatch, tmp_path):  # M10 (d)
    def roto():
        raise OSError("onnxruntime roto")

    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, dictado="hola que tal")
    monkeypatch.setattr(nyx.dictado, "_vad_real", roto)  # después del arnés (que pone el doble): el VAD real no carga
    h["start"]()
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4))
    h["stop"]()
    _pegado(caja, "hola que tal")
    assert _stts(caja) == ["hola que tal"]  # una sola, con el audio entero: el hilo no llegó a procesar nada
    assert not [e for e in caja.eventos if e[:2] == ("ui", "live")]
    lineas = _lineas_con_nivel()
    assert "ERROR [dictado] el hilo de dictado en vivo murió (OSError: onnxruntime roto); transcribo al terminar como siempre" in lineas, lineas
    assert any(re.fullmatch(r"INFO \[stt \d+\.\d\ds\]", li) for li in lineas), lineas  # y el [stt] de la transcripción entera, como hoy


def test_si_el_hilo_no_termina_en_el_plazo_se_cancela_y_rige_el_camino_de_hoy(monkeypatch, tmp_path):
    monkeypatch.setattr(nyx.dictado, "ESPERA_S", 0.2)
    puerta = threading.Event()
    h, caja, rec, ui, stt = _servicio(monkeypatch, tmp_path, dictado="hola que tal", puerta=puerta, atascadas=1)
    try:
        h["start"]()
        rec.empujar(_voz(1.0, 0.5), _silencio(0.4))
        assert stt.en_stt.wait(5)  # el hilo en vivo se queda en el modelo…
        h["stop"]()
        _pegado(caja, "hola que tal")  # …vencido el plazo: el audio entero, como hoy
        assert _stts(caja) == ["uno", "hola que tal"]
    finally:
        puerta.set()  # el hilo colgado acaba y descarta (ya está cancelado)
    _sin_hilos(caja)
    assert not [e for e in caja.eventos if e[:2] == ("ui", "live")]
    assert "WARN [dictado] el hilo de dictado en vivo no terminó en 0.2 s; transcribo al terminar como siempre" in _lineas_con_nivel()  # el plazo, dicho


def _dictado_atascado_en_el_modelo(monkeypatch, tmp_path, espera: float | None):
    """El servicio con el hilo en vivo metido en el modelo (la primera frase espera una puerta) y `ESPERA_S`
    = `espera` (None: el de verdad, sin parchear): al soltar, el plazo vence y rige el camino de hoy. Devuelve
    (handlers, caja, stt, puerta)."""
    if espera is not None:
        monkeypatch.setattr(nyx.dictado, "ESPERA_S", espera)
    puerta = threading.Event()
    h, caja, rec, ui, stt = _servicio(monkeypatch, tmp_path, dictado="hola que tal", puerta=puerta, atascadas=1)
    h["start"]()
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4))
    assert stt.en_stt.wait(5)  # el hilo en vivo se queda en el modelo…
    return h, caja, stt, puerta


def test_en_el_camino_de_plazo_vencido_el_stt_mide_la_transcripcion_y_no_la_espera(monkeypatch, tmp_path):  # #52 A1
    """Ruling del orquestador (#49): en el camino de plazo vencido el `[stt]` es el del camino de hoy —mide
    `stt.transcribe(audio)`, instantáneo aquí— y no la espera al hilo (1 s: margen de 10× frente a una pausa
    del planificador). Antes medía las dos: con el plazo real, la línea decía ~300 s."""
    espera = 1.0
    h, caja, stt, puerta = _dictado_atascado_en_el_modelo(monkeypatch, tmp_path, espera=espera)
    try:
        h["stop"]()
        _pegado(caja, "hola que tal")  # vencido el plazo: el audio entero, como hoy
        [linea] = [li for li in _lineas_con_nivel() if "[stt" in li]  # la del camino de hoy: la del hilo atascado aún no existe
    finally:
        puerta.set()
    _sin_hilos(caja)
    assert float(re.fullmatch(r"INFO \[stt (\d+\.\d\d)s\]", linea)[1]) < espera / 2, linea  # solo la transcripción, no la espera


def test_el_aviso_de_plazo_vencido_dice_el_plazo_que_rigio_la_espera(monkeypatch, tmp_path):  # #52 A4
    """La espera lee `ESPERA_S` al esperar; el aviso dice lo mismo (la constante, no una copia del arranque)."""
    h, caja, stt, puerta = _dictado_atascado_en_el_modelo(monkeypatch, tmp_path, espera=0.2)
    try:
        monkeypatch.setattr(nyx.dictado, "ESPERA_S", 0.3)  # cambia antes de soltar: es el plazo que vale al esperar
        h["stop"]()
        _pegado(caja, "hola que tal")
    finally:
        puerta.set()
    _sin_hilos(caja)
    assert "WARN [dictado] el hilo de dictado en vivo no terminó en 0.3 s; transcribo al terminar como siempre" in _lineas_con_nivel()


def test_el_plazo_de_verdad_es_60_s_y_el_aviso_del_plazo_vencido_lo_dice(monkeypatch, tmp_path):  # #53
    """El plazo sin parchear la constante: 60 s (hasta #53 eran 300: cinco minutos con `busy` puesto sin poder
    dictar si el hilo se atasca en el modelo). Para no esperarlos, `join` recibe el plazo real —se comprueba— y
    espera solo un instante: el hilo sigue en el modelo y el aviso dice los 60 s."""
    assert nyx.dictado.ESPERA_S == 60
    join_real = nyx.dictado.DictadoEnVivo.join
    pedidos: list[float | None] = []

    def join_corto(self, timeout=None):
        pedidos.append(timeout)
        join_real(self, 0.2)  # no se esperan los 60 s del plazo

    monkeypatch.setattr(nyx.dictado.DictadoEnVivo, "join", join_corto)
    h, caja, stt, puerta = _dictado_atascado_en_el_modelo(monkeypatch, tmp_path, espera=None)
    try:
        h["stop"]()
        _pegado(caja, "hola que tal")  # vencido el plazo: el audio entero, como hoy
    finally:
        puerta.set()
    _sin_hilos(caja)
    assert pedidos == [60.0]  # la espera pidió el plazo de verdad
    assert "WARN [dictado] el hilo de dictado en vivo no terminó en 60 s; transcribo al terminar como siempre" in _lineas_con_nivel()


def test_si_ninguna_frase_se_transcribe_la_pildora_muestra_el_error_como_hoy_sin_pegar(monkeypatch, tmp_path):  # D3 (b), M10 (b)
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, falla="uno")
    h["start"]()
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4))
    h["stop"]()
    arnes._esperar(lambda: ("ui", "error", "fallo en uno") in caja.eventos, caja.eventos, "el error en la píldora")
    assert "[error] RuntimeError: fallo en uno" in arnes._log()
    _sin_pegar(caja)


def test_si_el_microfono_falla_al_arrancar_no_hay_hilo_en_vivo(monkeypatch, tmp_path):
    monkeypatch.setattr(arnes._Recorder, "start", lambda self: (_ for _ in ()).throw(OSError("Error querying device -1")))
    monkeypatch.setattr(nyx.dictado.DictadoEnVivo, "start", lambda self: pytest.fail("arrancó el hilo sin micrófono"))
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path)
    assert rec.on_block is None
    h["start"]()
    assert ("ui", "error", "micrófono: Error querying device -1") in caja.eventos
    assert json.loads(h["status"]())["recording"] is False and not _vivos()
    assert rec.on_block is None  # el sumidero no queda apuntando a un hilo que no existe


def test_si_el_hilo_no_arranca_se_cierra_el_micro_y_la_pildora_avisa_como_el_fallo_del_micro(monkeypatch, tmp_path):  # E2
    def roto(self):
        raise RuntimeError("no se puede arrancar un hilo")

    monkeypatch.setattr(nyx.dictado.DictadoEnVivo, "start", roto)
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path)
    paradas = []
    monkeypatch.setattr(rec, "stop", lambda: paradas.append(1) or b"audio")
    h["start"]()
    assert paradas == [1] and rec.on_block is None  # el micro, cerrado; el sumidero, retirado
    assert json.loads(h["status"]())["recording"] is False and not _vivos()
    assert caja.eventos[-1] == ("ui", "error", "dictado en vivo: no se puede arrancar un hilo")


def test_si_parar_el_micro_falla_al_soltar_el_hilo_no_queda_colgado_y_la_pildora_se_oculta(monkeypatch, tmp_path):  # E2, #52 B1
    """Lo mismo que al cancelar (E2b): aunque el stream no pare, la celda se vacía, el hilo se cancela y la
    píldora se oculta; el error sube como hoy. Antes la píldola se quedaba colgada (asimetría con cancel())."""
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path)
    h["start"]()
    vivo = _celda(h["stop"], "dictado_vivo")["hilo"]
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4))
    _live(caja, "uno")

    def roto():
        raise RuntimeError("stream cerrado")

    monkeypatch.setattr(rec, "stop", roto)
    with pytest.raises(RuntimeError, match="stream cerrado"):  # como hoy: el error sube
        h["stop"]()
    assert _celda(h["start"], "dictado_vivo")["hilo"] is None  # la celda, vacía…
    _sin_hilos(caja)  # …y el hilo cancelado: nada esperando para siempre en su cola
    assert json.loads(h["status"]())["recording"] is False and vivo.texto == "uno"
    assert caja.eventos[-1] == ("ui", "hide") and ui.m.visible is False  # …y la píldora, oculta: nunca colgada


def test_si_parar_el_micro_falla_al_cancelar_se_descarta_todo_y_la_pildora_se_oculta(monkeypatch, tmp_path):
    """Ronda 2: el mismo patrón que al soltar (E2b). Aunque el stream no pare, la celda se vacía, el hilo se
    cancela y la píldora se oculta; el error sube como hoy."""
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path)
    h["start"]()
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4))
    _live(caja, "uno")

    def roto():
        raise RuntimeError("stream cerrado")

    monkeypatch.setattr(rec, "stop", roto)
    with pytest.raises(RuntimeError, match="stream cerrado"):
        h["cancel"]()
    assert _celda(h["start"], "dictado_vivo")["hilo"] is None  # la celda, vacía…
    _sin_hilos(caja)  # …y el hilo cancelado: nada esperando para siempre en su cola
    assert caja.eventos[-1] == ("ui", "hide") and ui.m.visible is False  # …y la píldora, oculta
    assert json.loads(h["status"]())["recording"] is False


def test_con_la_pausa_por_defecto_nueve_ventanas_de_silencio_no_cortan_y_diez_si(monkeypatch, tmp_path):  # I1
    """300 ms → 10 ventanas de 32 ms (320 ms): 9 ventanas (288 ms) no bastan. El dictado en vivo del servicio,
    con su pausa_ms por defecto."""
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path)
    h["start"]()
    vivo = _celda(h["stop"], "dictado_vivo")["hilo"]
    rec.empujar(np.concatenate([_voz(0.256), np.zeros(19 * BLOQUE - int(0.256 * SR))]))  # 8 de voz + 9 de silencio, en 19 bloques
    arnes._esperar(lambda: vivo.bloques == 19, caja.eventos, "los 19 bloques consumidos")
    assert not [e for e in caja.eventos if e[:2] == ("ui", "live")] and _stts(caja) == []  # 9 ventanas: no hay corte
    rec.empujar(np.zeros(BLOQUE))  # la décima ventana de silencio, completa
    _live(caja, "uno")
    h["stop"]()
    _pegado(caja, "uno")


class _VADQueMuereConElTexto(_VADQueMuere):
    """El del arnés, pero lanzando con el texto ya publicado dentro del mensaje: así el aviso de app tiene
    algo que ocultar (#52 C1)."""

    def __call__(self, audio, num_samples=arnes.VENTANA):
        try:
            return super().__call__(audio, num_samples)
        except OSError as e:
            publicado = next((ev[2] for ev in reversed(self.caja.eventos) if ev[:2] == ("ui", "live")), "")
            raise OSError(f"{e}; había publicado {publicado}") from None  # el texto desnudo: app lo deja en «…»


def test_si_el_hilo_muere_a_mitad_se_pega_el_audio_entero_por_el_camino_de_hoy(monkeypatch, tmp_path):  # M3, M10 (d)
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, dictado="hola que tal")
    monkeypatch.setattr(nyx.dictado, "_vad_real", lambda: _VADQueMuereConElTexto(caja))  # después del arnés: se cae al volver la voz
    h["start"]()
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4))
    _live(caja, "uno")
    vivo = _celda(h["stop"], "dictado_vivo")["hilo"]
    rec.empujar(_voz(1.0, 0.6))
    arnes._esperar(lambda: not vivo.is_alive(), caja.eventos, "la muerte del hilo")
    assert vivo.muerto and vivo.bloques > 0 and vivo.texto == "uno"  # murió con bloques procesados y una frase ya publicada
    h["stop"]()
    _pegado(caja, "hola que tal")  # el audio entero por el camino de hoy, no solo lo anterior a la muerte
    assert _stts(caja) == ["uno", "hola que tal"] and ("emit", "uno") not in caja.eventos
    lineas = _lineas_con_nivel()
    assert "ERROR [dictado] el hilo de dictado en vivo murió (OSError: onnxruntime se cayó a mitad; había publicado «…»); transcribo al terminar como siempre" in lineas, lineas  # el texto del mensaje, oculto (#52 C1)
    assert any(re.fullmatch(r"INFO \[stt \d+\.\d\ds\]", li) for li in lineas), lineas  # el camino de hoy: su [stt], como siempre
    _sin_ninguno(lineas, "uno", "hola que tal")


def test_el_umbral_vad_de_la_config_llega_al_dictado_en_vivo(monkeypatch, tmp_path):  # M15
    toml = CFG_SIN_CLAVE + "\n[dictado]\numbral_vad = 0.3\n"
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, toml)
    monkeypatch.setattr(nyx.dictado, "_vad_real", lambda: _VAD(prob_voz=0.4))  # un VAD tibio: 0.4 de probabilidad a la voz
    h["start"]()
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4))
    _live(caja, "uno")  # con el umbral 0.5 no habría frase
    h["stop"]()
    _pegado(caja, "uno")


def test_la_prueba_de_dictado_no_usa_el_sumidero_ni_arranca_el_hilo(monkeypatch, tmp_path):  # R1, M12
    monkeypatch.setattr(nyx.dictado.DictadoEnVivo, "start", lambda self: pytest.fail("la prueba de dictado no dicta en vivo"))
    h, caja = arnes._servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE, dictado="hola que tal")
    _durante_la_siesta(monkeypatch, lambda segundos: None)
    assert json.loads(h["dictation-test"]())["ok"] is True
    assert not _vivos() and not [e for e in caja.eventos if e[:2] == ("ui", "live")]


# ---------------------------------------------------------------- criterio 11: las órdenes, una vez al final, como hoy
def test_en_ordenes_nyx_al_principio_va_a_la_orquestadora_por_el_camino_de_hoy(monkeypatch, tmp_path):
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, arnes._ordenes(), dictado="Nyx, abre el repo", textos={0.5: "Nyx, abre el repo"})
    h["start"]()
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4))
    h["stop"]()
    arnes._esperar(lambda: ("orden", "Abre el repo") in caja.eventos, caja.eventos, "la orden a la orquestadora")
    _sin_pegar(caja)
    assert _stts(caja) == ["Nyx, abre el repo"]  # una pasada por el hilo en vivo; nada con el audio entero


def test_un_envia_al_final_pega_y_pulsa_enter_como_hoy(monkeypatch, tmp_path):
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, dictado="hola", textos={0.5: "hola envía"})
    h["start"]()
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4))
    _live(caja, "hola envía")  # en la píldora, la frase con sus reemplazos (aún sin pelar «envía»: eso es al final, M3)
    h["stop"]()
    _pegado(caja, "hola")
    assert ("enter",) in caja.eventos and ("ui", "done", "hola  ⏎") in caja.eventos
    assert _stts(caja) == ["hola envía"]


# ---------------------------------------------------------------- #49: errores y log del dictado en vivo (M9, M10, M11)
def _resumen(n: int) -> str:
    return rf"INFO \[dictado\] {n} frase{'s' if n != 1 else ''} · [1-9]\d*\.\d s · \d+\.\d\d s transcribiendo"  # M9: nivel info; X ≠ 0 (el arnés arranca 1 s antes)


def test_la_segunda_de_tres_frases_falla_deja_un_aviso_sin_texto_y_se_pegan_la_primera_y_la_tercera(monkeypatch, tmp_path):  # criterio 1
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, falla="dos", error=RuntimeError("CUDA out of memory"))
    h["start"]()
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4), _voz(1.0, 0.6), _silencio(0.4), _voz(1.0, 0.7), _silencio(0.4))
    h["stop"]()
    _pegado(caja, "uno tres")  # lo que hubo: la primera y la tercera
    lineas = _lineas_con_nivel()
    assert "WARN [dictado] frase no transcrita: RuntimeError: CUDA out of memory" in lineas, lineas
    assert any(re.fullmatch(_resumen(2), li) for li in lineas), lineas  # y el resumen cuenta las que sí
    _sin_ninguno(lineas, "uno", "dos", "tres")  # el aviso no lleva texto: ni el acumulado ni el de la frase fallida


def test_si_todas_las_frases_fallan_el_ultimo_error_en_la_pildora_sin_pegar_y_dos_lineas_de_error(monkeypatch, tmp_path):  # criterio 2
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, falla=("uno", "dos", "tres"))
    h["start"]()
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4), _voz(1.0, 0.6), _silencio(0.4), _voz(1.0, 0.7))  # la última, sin pausa: se cierra al soltar
    h["stop"]()
    arnes._esperar(lambda: ("ui", "error", "fallo en tres") in caja.eventos, caja.eventos, "el último error en la píldora")
    _sin_pegar(caja)
    lineas = _lineas_con_nivel()
    assert "ERROR [dictado] ninguna frase transcrita (3 intentos)" in lineas, lineas
    assert "ERROR [error] RuntimeError: fallo en tres" in lineas, lineas
    assert [li for li in lineas if "frase no transcrita" in li] == [f"WARN [dictado] frase no transcrita: RuntimeError: fallo en {t}" for t in "uno dos tres".split()], lineas
    assert not any("transcribiendo" in li for li in lineas), lineas  # no hubo nada que resumir


def test_si_solo_falla_la_ultima_con_texto_previo_se_pega_ese_texto_con_su_aviso(monkeypatch, tmp_path):  # criterio 3
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, falla="dos", error=RuntimeError("CUDA out of memory"))
    h["start"]()
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4), _voz(1.0, 0.6))  # la segunda falla al soltar (sin pausa final)
    h["stop"]()
    _pegado(caja, "uno")
    lineas = _lineas_con_nivel()
    assert "WARN [dictado] frase no transcrita: RuntimeError: CUDA out of memory" in lineas, lineas
    assert not [li for li in lineas if li.startswith("ERROR") or "ninguna frase" in li], lineas  # hubo texto: no es el caso (b)
    assert any(re.fullmatch(_resumen(1), li) for li in lineas), lineas


def test_si_solo_falla_la_ultima_sin_texto_previo_el_error_en_la_pildora_sin_pegar(monkeypatch, tmp_path):  # criterio 3 → (b)
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, falla="uno")
    h["start"]()
    rec.empujar(_voz(1.0, 0.5))  # una sola frase, sin pausa final
    h["stop"]()
    arnes._esperar(lambda: ("ui", "error", "fallo en uno") in caja.eventos, caja.eventos, "el error en la píldora")
    _sin_pegar(caja)
    lineas = _lineas_con_nivel()
    assert "ERROR [dictado] ninguna frase transcrita (1 intento)" in lineas and "ERROR [error] RuntimeError: fallo en uno" in lineas, lineas


@pytest.mark.parametrize("transcripts", [False, True], ids=["sin-transcripts", "con-transcripts"])
def test_el_log_del_dictado_en_vivo_lleva_texto_solo_con_transcripts(monkeypatch, tmp_path, transcripts):  # criterio 5
    textos = {0.5: "uno", 0.6: "dos", 0.7: "hola envía"}
    toml = _con_transcripts(CFG_SIN_CLAVE) if transcripts else CFG_SIN_CLAVE
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, toml, textos=textos, falla="dos", error=RuntimeError("OOM al transcribir «uno»"))
    h["start"]()
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4), _voz(1.0, 0.6), _silencio(0.4), _voz(1.0, 0.7), _silencio(0.4))
    h["stop"]()
    _pegado(caja, "uno hola")  # «envía» se pela al final y pulsa enter, como hoy
    assert ("enter",) in caja.eventos
    lineas = _lineas_con_nivel()
    stts = [li for li in lineas if re.search(r"\[stt \d+\.\d\ds\]", li)]
    aviso = next(li for li in lineas if "frase no transcrita" in li)
    fix = [li for li in lineas if "[fix" in li]
    if transcripts:
        assert [re.sub(r"^INFO \[stt \d+\.\d\ds\] ", "", li) for li in stts] == ["'uno'", "'hola envía'"], lineas
        assert aviso == "WARN [dictado] frase no transcrita: RuntimeError: OOM al transcribir «uno»"
        assert len(fix) == 1 and re.search(r"\[fix \d+\.\d\ds\] 'uno hola' \[envía\]$", fix[0]), lineas
    else:
        assert len(stts) == 2 and all(re.fullmatch(r"INFO \[stt \d+\.\d\ds\]", li) for li in stts), lineas  # una por frase transcrita, sin el texto
        assert aviso == "WARN [dictado] frase no transcrita: RuntimeError: OOM al transcribir ««…»»", lineas  # el texto en alcance, oculto
        assert fix == []  # las líneas que solo existían para llevar texto, no se escriben
        _sin_ninguno(lineas, "uno", "dos", "hola", "envía")


def test_solo_ruido_no_se_ha_oido_nada_sin_ninguna_linea_de_error_ni_aviso(monkeypatch, tmp_path):  # criterio 6, M11
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path)
    h["start"]()
    rec.empujar(np.full(3 * SR, 0.01, dtype=np.float32))
    h["stop"]()
    arnes._esperar(lambda: ("ui", "error", "no se ha oído nada") in caja.eventos, caja.eventos, "«no se ha oído nada»")
    assert _stts(caja) == []
    lineas = _lineas_con_nivel()
    assert any(re.fullmatch(_resumen(0), li) for li in lineas), lineas  # el resumen, también a cero
    assert not [li for li in lineas if li.startswith(("WARN", "ERROR"))], lineas  # nada falló: ni error ni aviso


def test_en_el_camino_en_vivo_las_lineas_stt_son_las_de_las_frases_y_ninguna_de_la_espera(monkeypatch, tmp_path):
    """Ruling del orquestador (#49): en el camino en vivo `[stt]` es por frase, del hilo (con su tiempo: 2 s
    por llamada al modelo); `_process` no escribe el suyo (medía solo la espera) y el resumen lleva la suma
    del hilo. En el camino de hoy se queda como estaba (los otros tests de esta sección)."""
    reloj = _Reloj()
    monkeypatch.setattr(nyx.dictado, "time", types.SimpleNamespace(monotonic=reloj.monotonic))
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, reloj=reloj)
    h["start"]()
    rec.empujar(_voz(1.0, 0.5), _silencio(0.4), _voz(1.0, 0.6), _silencio(0.4))
    h["stop"]()
    _pegado(caja, "uno dos")
    lineas = _lineas_con_nivel()
    assert [li for li in lineas if "[stt" in li] == ["INFO [stt 2.00s]"] * 2  # una por frase; ninguna de `_process`
    assert any(re.fullmatch(r"INFO \[dictado\] 2 frases · [1-9]\d*\.\d s · 4\.00 s transcribiendo", li) for li in lineas), lineas


# ---------------------------------------------------------------- #50: criterio 11 de punta a punta — el texto crece
# frase a frase en la píldora y las órdenes se deciden UNA vez al terminar, sobre el total (M3)
def _dictar_frase_a_frase(rec, caja, frases):
    """Dicta `frases` [(amplitud, texto), …] una tras otra, esperando a que cada una llegue a la píldora antes
    de seguir. Al soltar la última nada se ha pegado: lo que se ve es un avance, no un pegado por frase."""
    for n, (amplitud, _) in enumerate(frases):
        rec.empujar(_voz(1.0, amplitud), _silencio(0.4))
        _live(caja, " ".join(texto for _, texto in frases[: n + 1]))
    _sin_pegar(caja)


def test_un_envia_al_final_de_dos_frases_pega_el_total_sin_el_comando_y_pulsa_enter_una_vez(monkeypatch, tmp_path):
    frases = [(0.5, "revisa los logs"), (0.6, "y pulsa enter envía")]
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, dictado="revisa los logs y pulsa enter envía", textos=dict(frases))
    h["start"]()
    _dictar_frase_a_frase(rec, caja, frases)
    h["stop"]()
    _pegado(caja, "revisa los logs y pulsa enter")
    assert [e for e in caja.eventos if e[0] in ("emit", "enter")] == [("emit", "revisa los logs y pulsa enter"), ("enter",)]  # una vez
    assert ("ui", "done", "revisa los logs y pulsa enter  ⏎") in caja.eventos
    assert _stts(caja) == ["revisa los logs", "y pulsa enter envía"]  # cada frase por el hilo; «envía» se pela al final


def test_en_ordenes_un_nyx_al_principio_de_dos_frases_manda_la_orden_entera_sin_pegar_nada(monkeypatch, tmp_path):
    frases = [(0.5, "Nyx, abre el repo"), (0.6, "y cambia el readme")]
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, arnes._ordenes(), dictado="Nyx, abre el repo y cambia el readme", textos=dict(frases))
    h["start"]()
    _dictar_frase_a_frase(rec, caja, frases)
    h["stop"]()
    arnes._esperar(lambda: ("orden", "Abre el repo y cambia el readme") in caja.eventos, caja.eventos, "la orden entera a la orquestadora")
    assert [e for e in caja.eventos if e[0] == "orden"] == [("orden", "Abre el repo y cambia el readme")]  # solo una, completa
    _sin_pegar(caja)


def test_en_dictar_un_nyx_al_principio_de_dos_frases_se_pega_como_texto(monkeypatch, tmp_path):
    frases = [(0.5, "Nyx, abre el repo"), (0.6, "y cambia el readme")]
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, dictado="Nyx, abre el repo y cambia el readme", textos=dict(frases))
    h["start"]()
    _dictar_frase_a_frase(rec, caja, frases)
    h["stop"]()
    _pegado(caja, "Nyx, abre el repo y cambia el readme")  # en dictar, «Nyx, …» es texto: como hoy
    assert not [e for e in caja.eventos if e[0] == "orden"] and ("enter",) not in caja.eventos


def test_un_borra_eso_al_final_de_dos_frases_descarta_todo_como_hoy(monkeypatch, tmp_path):
    """Ruling del orquestador (#50): «borra eso» al final descarta el dictado entero —nada pegado y
    «descartado» en la píldora—, exactamente como en el camino de hoy (`tests/test_postprocess.py`)."""
    frases = [(0.5, "esto no era"), (0.6, "lo que quería borra eso")]
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, dictado="esto no era lo que quería borra eso", textos=dict(frases))
    h["start"]()
    _dictar_frase_a_frase(rec, caja, frases)
    h["stop"]()
    arnes._esperar(lambda: ("ui", "done", "descartado") in caja.eventos, caja.eventos, "«descartado» en la píldora")
    _sin_pegar(caja)


def test_dos_frases_sin_ordenes_se_pegan_una_vez_al_terminar_sin_enter(monkeypatch, tmp_path):
    frases = [(0.5, "uno"), (0.6, "dos")]
    h, caja, rec, ui, _ = _servicio(monkeypatch, tmp_path, dictado="uno dos", textos=dict(frases))
    h["start"]()
    _dictar_frase_a_frase(rec, caja, frases)
    h["stop"]()
    _pegado(caja, "uno dos")
    assert [e for e in caja.eventos if e[0] in ("emit", "enter")] == [("emit", "uno dos")]  # una vez, sin Enter
    assert ("ui", "done", "uno dos") in caja.eventos



# ---------------------------------------------------------------- #50: criterio 14 (M12) — la prueba no muestra texto en vivo
@pytest.mark.parametrize("transcripts", [False, True], ids=["sin-transcripts", "con-transcripts"])
def test_la_prueba_de_dictado_no_muestra_texto_en_vivo_ni_con_transcripts(monkeypatch, tmp_path, transcripts):
    """`nyx doctor --test` no es un dictado en vivo: su Recorder no lleva el sumidero del hilo, la píldora no
    recibe texto en vivo y el log no tiene ninguna línea `[dictado]` — ni con `transcripts = true`, que solo
    hace que la línea de la prueba lleve su texto (como hoy)."""
    toml = _con_transcripts(CFG_SIN_CLAVE) if transcripts else CFG_SIN_CLAVE
    creados = []  # el doble del Recorder, con registro: el del servicio y el que crea la prueba

    class _RecorderEspía(arnes._Recorder):  # la base se resuelve al ejecutar el test (la clase se define aquí, dentro), no al importar el módulo: es el doble del arnés de verdad, anterior al parcheo de abajo
        def __init__(self, caja):
            super().__init__(caja)
            creados.append(self)

    monkeypatch.setattr(arnes, "_Recorder", _RecorderEspía)
    h, caja = arnes._servicio(monkeypatch, tmp_path, toml, dictado="hola que tal")
    _durante_la_siesta(monkeypatch, lambda segundos: None)
    assert json.loads(h["dictation-test"]())["ok"] is True
    assert len(creados) == 2 and creados[-1].on_block is None  # el Recorder de la prueba, sin el sumidero del hilo
    assert not [e for e in caja.eventos if e[:2] == ("ui", "live")]  # la píldora no muestra texto en vivo
    assert not _vivos()
    assert not [li for li in _lineas_con_nivel() if "[dictado]" in li]  # ni resumen ni avisos: no hubo hilo
