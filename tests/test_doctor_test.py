"""`nyx doctor --test` (spec 031, M8, #37): una prueba de dictado de 5 s por el camino real — el
micrófono y el modelo residente DEL SERVICIO — que no pega nada. Todo fingido: Recorder, Transcriber,
canal de control y reloj (el arnés de test_modo arranca el servicio completo con fakes). Nunca se
habla con el servicio real ni con el micrófono."""
from __future__ import annotations

import json
import time
import types

import pytest
import test_gpu_libre as gl
import test_modo as arnes

import nyx.app
from nyx import config

BLOQUEO = "hay un dictado en marcha; espera a que acabe"


# ---------------------------------------------------------------- fakes de la prueba
class _Recorder:
    """Micrófono falso: registra el orden de lo que pasa y devuelve un array; con `falla`, start() lanza
    el error claro del Recorder (sin micrófono)."""

    def __init__(self, eventos: list, reloj, falla: bool = False):
        self.eventos, self.reloj, self.falla = eventos, reloj, falla
        self.started_at, self.level = 0.0, 0.0

    def start(self):
        if self.falla:
            raise OSError("Error querying device -1")
        self.eventos.append("start")
        self.started_at = self.reloj()

    def stop(self):
        self.eventos.append("stop")
        return "audio"


class _Stt:
    """Whisper falso: transcribe tarda `tarda` s (en el reloj falso) y devuelve `texto`."""

    def __init__(self, eventos: list, reloj, texto: str = "hola", tarda: float = 2.0, device: str = "cuda"):
        self.eventos, self.reloj, self.texto, self.tarda, self.device = eventos, reloj, texto, tarda, device

    def transcribe(self, audio):
        self.eventos.append(("transcribe", audio))
        self.reloj.avanzar(self.tarda)
        return self.texto


def _reloj_falso(monkeypatch, eventos: list) -> types.SimpleNamespace:
    """time de nyx.app: monotonic + sleep coordinados (sleep avanza el reloj y deja en `eventos` la siesta,
    en su sitio de la secuencia)."""
    ahora = [100.0]

    def dormir(s):
        eventos.append(("sleep", s))
        ahora[0] += s

    reloj = types.SimpleNamespace(monotonic=lambda: ahora[0], sleep=dormir, avanzar=lambda s: ahora.__setitem__(0, ahora[0] + s))
    monkeypatch.setattr(nyx.app, "time", reloj)
    return reloj


# --- la prueba graba, transcribe con el modelo residente y no pega nada --------------------
def test_la_prueba_graba_durante_lo_pedido_para_y_transcribe_con_el_modelo(monkeypatch):
    eventos: list = []
    reloj = _reloj_falso(monkeypatch, eventos)
    rec, stt = _Recorder(eventos, reloj.monotonic), _Stt(eventos, reloj)
    res = nyx.app.prueba_de_dictado(rec, stt, 5.0, grabando=lambda: eventos.append("grabando"), ocultar=lambda: eventos.append("ocultar"))
    assert eventos == ["grabando", "start", ("sleep", 5.0), "stop", "ocultar", ("transcribe", "audio")]
    assert res == {"record_s": 5.0, "transcribe_s": 2.0, "rtf": 0.4, "text": "hola", "device": "cuda"}


def test_la_duracion_de_la_prueba_de_doctor_es_cinco_segundos():
    assert nyx.app.DICTATION_TEST_S == 5.0


def test_la_pildora_muestra_grabando_antes_de_tocar_el_microfono(monkeypatch):
    orden: list = []
    reloj = _reloj_falso(monkeypatch, orden)
    rec = _Recorder(orden, reloj.monotonic)
    nyx.app.prueba_de_dictado(rec, _Stt(orden, reloj), 5.0, grabando=lambda: orden.append("grabando"), ocultar=lambda: None)
    assert orden.index("grabando") < orden.index("start")


def test_sin_microfono_el_error_sube_tal_cual_y_la_pildora_se_oculta(monkeypatch):
    eventos: list = []
    reloj = _reloj_falso(monkeypatch, eventos)
    rec = _Recorder(eventos, reloj.monotonic, falla=True)
    with pytest.raises(OSError, match="Error querying device -1"):
        nyx.app.prueba_de_dictado(rec, _Stt(eventos, reloj), 5.0, grabando=lambda: eventos.append("grabando"), ocultar=lambda: eventos.append("ocultar"))
    assert eventos == ["grabando", "ocultar"]  # ni siesta ni transcripción: nada más que probar


def test_la_pildora_se_oculta_tambien_si_para_el_microfono_falla(monkeypatch):
    eventos: list = []
    reloj = _reloj_falso(monkeypatch, eventos)

    class _RecorderRoto(_Recorder):
        def stop(self):
            raise RuntimeError("stream cerrado")

    with pytest.raises(RuntimeError, match="stream cerrado"):
        nyx.app.prueba_de_dictado(_RecorderRoto(eventos, reloj.monotonic), _Stt(eventos, reloj), 5.0,
                                  grabando=lambda: None, ocultar=lambda: eventos.append("ocultar"))
    assert eventos == ["start", ("sleep", 5.0), "ocultar"]  # ocultada, y no se transcribe


# --- la guarda: con un dictado en marcha no entra; la voz hablando se calla, no bloquea ------------
@pytest.mark.parametrize("estado", [{"recording": True, "busy": False}, {"recording": False, "busy": True}],
                         ids=["grabando", "transcribiendo"])
def test_con_un_dictado_en_marcha_la_prueba_no_entra(estado):
    assert nyx.app.bloqueo_de_prueba(estado, None) == BLOQUEO


def test_con_la_voz_hablando_la_prueba_la_calla_como_al_empezar_a_dictar():
    llamadas = []
    speaker = types.SimpleNamespace(speaking=True, stop=lambda: llamadas.append("stop"))
    assert nyx.app.bloqueo_de_prueba({"recording": False, "busy": False}, speaker) is None
    assert llamadas == ["stop"]


def test_sin_nada_en_marcha_la_prueba_entra_y_la_voz_que_no_habla_no_se_toca():
    speaker = types.SimpleNamespace(speaking=False, stop=lambda: pytest.fail("no debe callar a una voz que no habla"))
    assert nyx.app.bloqueo_de_prueba({"recording": False, "busy": False}, speaker) is None
    assert nyx.app.bloqueo_de_prueba({"recording": False, "busy": False}, None) is None  # [tts] enabled = false


# ---------------------------------------------------------------- el comando de control «dictation-test» (el servicio, con fakes)
def _celda(fn, nombre: str):
    """El valor de una variable libre del closure de `fn` (el `speaker` del servicio, p. ej.)."""
    return next(c.cell_contents for n, c in zip(fn.__code__.co_freevars, fn.__closure__, strict=True) if n == nombre)


def _durante_la_siesta(monkeypatch, durante) -> None:
    """El sleep de la prueba no espera: llama a `durante(segundos)` con el servicio a mitad de la prueba."""
    monkeypatch.setattr(nyx.app, "time", types.SimpleNamespace(monotonic=time.monotonic, sleep=durante))


def _sin_pegar(caja: arnes._Caja) -> None:
    """La prueba no pega: ni emit, ni teclas, ni Enter."""
    assert not [e for e in caja.eventos if e[0] in ("emit", "teclas", "enter")], caja.eventos


def test_el_comando_graba_por_el_microfono_y_el_modelo_del_servicio_sin_pegar(monkeypatch, tmp_path):
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes.CFG_SIN_CLAVE, dictado="hola que tal")
    monkeypatch.setattr(arnes._UI, "recording", lambda self, level: self.caja.eventos.append(("ui", "recording")))
    a_medias = []  # lo que ve el servicio mientras dura la prueba

    def durante(segundos):
        a_medias.append(("sleep", segundos))
        a_medias.append(("busy", json.loads(h["status"]())["busy"]))  # el status la ve ocupada (gpu_toggle no descarga el modelo)
        h["start"]()  # la tecla de dictar durante la prueba: no abre un segundo stream
        a_medias.append(("recording", json.loads(h["status"]())["recording"]))

    _durante_la_siesta(monkeypatch, durante)
    res = json.loads(h["dictation-test"]())

    assert res["ok"] is True and res["text"] == "hola que tal" and res["device"] == "cpu"
    assert set(res) == {"ok", "record_s", "transcribe_s", "rtf", "text", "device"} and res["rtf"] == res["transcribe_s"] / res["record_s"]
    assert a_medias == [("sleep", 5.0), ("busy", True), ("recording", False)]
    assert ("ui", "recording") in caja.eventos and ("ui", "hide") in caja.eventos  # la píldora: «grabando» y se oculta
    assert ("stt", "hola que tal") in caja.eventos  # transcribe el modelo del servicio
    _sin_pegar(caja)
    st = json.loads(h["status"]())  # y después, como estaba
    assert st["busy"] is False and st["recording"] is False
    h["start"]()  # la tecla vuelve a dictar
    assert json.loads(h["status"]())["recording"] is True
    h["cancel"]()


def test_con_un_dictado_grabando_el_comando_no_entra(monkeypatch, tmp_path):
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes.CFG_SIN_CLAVE, dictado="hola que tal")
    h["start"]()
    assert json.loads(h["dictation-test"]()) == {"ok": False, "error": BLOQUEO}
    assert json.loads(h["status"]())["recording"] is True  # el dictado sigue su curso
    assert ("stt", "hola que tal") not in caja.eventos
    h["cancel"]()


def test_sin_microfono_el_comando_responde_el_error_sin_traceback_y_deja_el_servicio_libre(monkeypatch, tmp_path):
    monkeypatch.setattr(arnes._Recorder, "start", lambda self: (_ for _ in ()).throw(OSError("Error querying device -1")))
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes.CFG_SIN_CLAVE)
    assert json.loads(h["dictation-test"]()) == {"ok": False, "error": "Error querying device -1"}
    assert json.loads(h["status"]())["busy"] is False
    assert ("ui", "hide") in caja.eventos  # la píldora no se queda en «grabando»
    _sin_pegar(caja)


def test_con_la_voz_hablando_la_prueba_la_calla(monkeypatch, tmp_path):
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes._con_voz(), dictado="hola que tal")
    speaker = _celda(h["dictation-test"], "speaker")
    speaker.speaking = True
    _durante_la_siesta(monkeypatch, lambda segundos: None)
    assert json.loads(h["dictation-test"]())["ok"] is True
    assert speaker.speaking is False


def test_dictation_test_es_un_comando_sincrono_sin_datos():
    """Contrato para el doctor: el canal espera la respuesta JSON de la prueba (aunque tarde: la carga
    del modelo puede ir dentro) y el comando no lleva datos."""
    from nyx.hotkey import SYNC_COMMANDS, WITH_PAYLOAD

    assert "dictation-test" in SYNC_COMMANDS and "dictation-test" not in WITH_PAYLOAD


# --- la línea de log lleva los tiempos y el texto solo con [log] transcripts = true (spec 031, M2) -----------
@pytest.mark.parametrize("transcripts, cola", [(False, ""), (True, " · 'hola'")], ids=["false", "true"])
def test_la_linea_del_log_lleva_los_tiempos_y_el_texto_solo_con_transcripts(monkeypatch, transcripts, cola):
    monkeypatch.setattr(config, "_log_file", None)  # log() escribe en el LOG_PATH temporal del test
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", transcripts)
    eventos: list = []
    reloj = _reloj_falso(monkeypatch, eventos)
    nyx.app.prueba_de_dictado(_Recorder(eventos, reloj.monotonic), _Stt(eventos, reloj), 5.0, grabando=lambda: None, ocultar=lambda: None)
    [linea] = [fisica.split(" ", 3)[3] for fisica in arnes._log().splitlines() if "[test]" in fisica]
    assert linea == f"[test] grabación 5.00 s · transcripción 2.00 s · RTF 0.40{cola}"


# --- GPU libre: el modelo está descargado y la prueba lo recarga como haría un dictado ----------------
def test_con_el_modelo_descargado_la_prueba_lo_recarga_como_un_dictado_y_termina(monkeypatch):
    """stt.model es None (GPU libre). La prueba pasa por Transcriber.transcribe, que espera al modelo
    y lo recarga solo (self-healing de spec 006): termina con el texto del modelo recargado."""
    stt, box = gl._stt(monkeypatch)  # el Transcriber real con _load falso
    assert stt.model is None and stt.device is None
    monkeypatch.setattr(nyx.app, "time", types.SimpleNamespace(monotonic=time.monotonic, sleep=lambda segundos: None))
    eventos: list = []
    res = nyx.app.prueba_de_dictado(_Recorder(eventos, time.monotonic), stt, 5.0, grabando=lambda: None, ocultar=lambda: None)
    assert res["text"] == "hola" and res["device"] == "cpu"
    assert stt.model is not None and box["calls"] == 1  # exactamente una carga, la de la prueba
