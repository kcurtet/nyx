"""`nyx doctor --test` (spec 031, M8, #37): una prueba de dictado de 5 s por el camino real — el
micrófono y el modelo residente DEL SERVICIO — que no pega nada. Todo fingido: micrófono, canal de
control y reloj; Whisper es el Transcriber real con `_load` falso (test_gpu_libre) solo en el test
del modelo descargado. Nunca se habla con el servicio real ni con el micrófono."""
from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import textwrap
import threading
import time
import types
from pathlib import Path

import pytest
import test_doctor as td
import test_gpu_libre as gl
import test_modo as arnes

import nyx.app
import nyx.doctor as doc
import nyx.migrate
import nyx.platform_env
import nyx.stt
from nyx import config

BLOQUEO = "hay un dictado en marcha; espera a que acabe"
BLOQUEO_SESION = "hay una sesión grabando; párala con `nyx record stop` o espera a que acabe"
BLOQUEO_PRUEBA = "ya hay una prueba de dictado en curso; espera a que acabe"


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
    """Whisper falso: transcribe tarda `tarda` s (en el reloj falso) y devuelve `texto`. Con `descargado`
    (GPU libre), `load()` carga en `carga` s —o lanza `falla`— y avisa a quien espera en `ready`."""

    def __init__(self, eventos: list, reloj, texto: str = "hola", tarda: float = 2.0, device: str = "cuda",
                 descargado: bool = False, carga: float = 3.0, falla: Exception | None = None):
        self.eventos, self.reloj, self.texto, self.tarda, self.device = eventos, reloj, texto, tarda, device
        self.carga, self.falla, self.ready = carga, falla, threading.Event()
        self.model = None if descargado else object()
        self.ready.set()

    def load(self):
        self.eventos.append("load")
        if self.falla is not None:
            raise self.falla
        self.reloj.avanzar(self.carga)
        self.model, self.ready = object(), threading.Event()
        self.ready.set()

    def transcribe(self, audio):
        self.eventos.append(("transcribe", audio))
        self.reloj.avanzar(self.tarda)
        return self.texto


class _Pildora:
    """Widget falso: ui.call ejecuta en el acto y deja en `eventos` lo que la píldora muestra."""

    def __init__(self, eventos: list):
        self.eventos = eventos

    def call(self, fn, *args):
        fn(*args)

    def recording(self, level):
        self.eventos.append("grabando")

    def busy(self, msg):
        self.eventos.append(("busy", msg))

    def hide(self):
        self.eventos.append("ocultar")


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
    res = nyx.app.prueba_de_dictado(rec, stt, 5.0, _Pildora(eventos))
    assert eventos == ["grabando", "start", ("sleep", 5.0), "stop", ("busy", "transcribiendo"), ("transcribe", "audio"), "ocultar"]
    assert res == {"record_s": 5.0, "transcribe_s": 2.0, "rtf": 0.4, "text": "hola", "device": "cuda"}


def test_con_el_modelo_descargado_lo_carga_antes_de_cronometrar_y_la_pildora_avisa_de_la_carga(monkeypatch):
    """Primera prueba tras una GPU libre: el modelo se carga ANTES del cronómetro, con «cargando modelo…»
    en la píldora — como stop() de un dictado —, así que el RTF mide solo la transcripción y no dispara
    el consejo de `small`/[cuda] por una carga puntual."""
    stt, box = gl._stt(monkeypatch)
    eventos: list = []
    reloj = _reloj_falso(monkeypatch, eventos)

    def _load(self, device):  # la carga tarda 3 s (en el reloj falso); el modelo, 2 s por transcripción
        box["calls"] += 1
        eventos.append("load")
        reloj.avanzar(3.0)
        self.model, self.device = gl._FakeModel(), device
        self.model.transcribe = lambda audio, **kw: (reloj.avanzar(2.0), ([gl._Seg("hola")], None))[1]

    monkeypatch.setattr(nyx.stt.Transcriber, "_load", _load)
    res = nyx.app.prueba_de_dictado(_Recorder(eventos, reloj.monotonic), stt, 5.0, _Pildora(eventos))
    assert eventos == ["grabando", "start", ("sleep", 5.0), "stop", ("busy", "cargando modelo…"), "load",
                       ("busy", "transcribiendo"), "ocultar"]
    assert res == {"record_s": 5.0, "transcribe_s": 2.0, "rtf": 0.4, "text": "hola", "device": "cpu"}
    assert stt.model is not None and box["calls"] == 1  # exactamente una carga, la de la prueba


def test_si_la_carga_del_modelo_falla_la_pildora_se_oculta(monkeypatch):
    eventos: list = []
    reloj = _reloj_falso(monkeypatch, eventos)
    with pytest.raises(RuntimeError, match="sin modelo"):
        nyx.app.prueba_de_dictado(_Recorder(eventos, reloj.monotonic), _Stt(eventos, reloj, descargado=True, falla=RuntimeError("sin modelo")),
                                  5.0, _Pildora(eventos))
    assert eventos == ["grabando", "start", ("sleep", 5.0), "stop", ("busy", "cargando modelo…"), "load", "ocultar"]


def test_si_el_reloj_no_avanza_durante_la_grabacion_el_rtf_es_cero_y_no_divide_por_cero(monkeypatch):
    """Windows con Python < 3.13 mide con GetTickCount64 (tick de 15,6 ms): un reloj que no avanza
    entre start() y stop() da record_s == 0 — el RTF es 0 y la prueba no muere por una división."""
    eventos: list = []
    reloj = _reloj_falso(monkeypatch, eventos)
    reloj.sleep = lambda s: eventos.append(("sleep", s))  # la siesta no mueve el reloj
    monkeypatch.setattr(config, "_log_file", None)
    res = nyx.app.prueba_de_dictado(_Recorder(eventos, reloj.monotonic), _Stt(eventos, reloj), 5.0,
                                    _Pildora(eventos))
    assert res["record_s"] == 0.0 and res["rtf"] == 0.0 and res["transcribe_s"] == 2.0
    assert "[test] grabación 0.00 s · transcripción 2.00 s · RTF 0.00" in arnes._log()


def test_la_pildora_muestra_grabando_antes_de_tocar_el_microfono(monkeypatch):
    orden: list = []
    reloj = _reloj_falso(monkeypatch, orden)
    rec = _Recorder(orden, reloj.monotonic)
    nyx.app.prueba_de_dictado(rec, _Stt(orden, reloj), 5.0, _Pildora(orden))
    assert orden.index("grabando") < orden.index("start")


def test_sin_microfono_el_error_sube_tal_cual_y_la_pildora_se_oculta(monkeypatch):
    eventos: list = []
    reloj = _reloj_falso(monkeypatch, eventos)
    rec = _Recorder(eventos, reloj.monotonic, falla=True)
    with pytest.raises(OSError, match="Error querying device -1"):
        nyx.app.prueba_de_dictado(rec, _Stt(eventos, reloj), 5.0, _Pildora(eventos))
    assert eventos == ["grabando", "ocultar"]  # ni siesta ni transcripción: nada más que probar


def test_la_pildora_se_oculta_tambien_si_para_el_microfono_falla(monkeypatch):
    eventos: list = []
    reloj = _reloj_falso(monkeypatch, eventos)

    class _RecorderRoto(_Recorder):
        def stop(self):
            raise RuntimeError("stream cerrado")

    with pytest.raises(RuntimeError, match="stream cerrado"):
        nyx.app.prueba_de_dictado(_RecorderRoto(eventos, reloj.monotonic), _Stt(eventos, reloj), 5.0, _Pildora(eventos))
    assert eventos == ["grabando", "start", ("sleep", 5.0), "ocultar"]  # ocultada, y no se transcribe


# --- la guarda: con un dictado en marcha no entra; la voz hablando se calla, no bloquea ------------
@pytest.mark.parametrize("estado, session, motivo", [
    ({"recording": True, "busy": False}, {}, BLOQUEO),
    ({"recording": False, "busy": True}, {}, BLOQUEO),
    ({"recording": False, "busy": False}, {"s": object()}, BLOQUEO_SESION),  # `nyx record` en vivo por el micrófono
    ({"recording": False, "busy": False, "testing": True}, {}, BLOQUEO_PRUEBA),  # otro `doctor --test` en curso
], ids=["grabando", "transcribiendo", "sesion-grabando", "prueba-en-curso"])
def test_con_un_dictado_una_sesion_o_una_prueba_en_marcha_la_prueba_no_entra(estado, session, motivo):
    assert nyx.app.bloqueo_de_prueba(estado, None, session) == motivo


def test_con_la_voz_hablando_la_prueba_la_calla_como_al_empezar_a_dictar():
    llamadas = []
    speaker = types.SimpleNamespace(speaking=True, stop=lambda: llamadas.append("stop"))
    assert nyx.app.bloqueo_de_prueba({"recording": False, "busy": False}, speaker, {"s": None}) is None
    assert llamadas == ["stop"]


def test_sin_nada_en_marcha_la_prueba_entra_y_la_voz_que_no_habla_no_se_toca():
    speaker = types.SimpleNamespace(speaking=False, stop=lambda: pytest.fail("no debe callar a una voz que no habla"))
    assert nyx.app.bloqueo_de_prueba({"recording": False, "busy": False}, speaker, {"s": None}) is None
    assert nyx.app.bloqueo_de_prueba({"recording": False, "busy": False}, None, {"s": None}) is None  # [tts] enabled = false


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
    assert ("ui", "recording") in caja.eventos  # la píldora: «grabando»…
    desde = caja.eventos.index(("ui", "recording"))  # …luego «transcribiendo» mientras transcribe, y se oculta al final
    pildora = [e for e in caja.eventos[desde:] if e[0] == "stt" or e[:2] == ("ui", "busy") or e == ("ui", "hide")]
    assert pildora == [("ui", "busy", "transcribiendo"), ("stt", "hola que tal"), ("ui", "hide")]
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


def test_con_una_sesion_grabando_el_comando_no_entra(monkeypatch, tmp_path):
    """`nyx record` en vivo: la sesión tiene el micrófono; la prueba no abre un segundo stream."""
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes.CFG_SIN_CLAVE, dictado="hola que tal")
    _celda(h["gpu"], "session")["s"] = types.SimpleNamespace(path=tmp_path / "sesion.md", elapsed=1.0, kind="micrófono")
    assert json.loads(h["dictation-test"]()) == {"ok": False, "error": BLOQUEO_SESION}
    assert ("stt", "hola que tal") not in caja.eventos and json.loads(h["status"]())["busy"] is False


def test_dos_pruebas_a_la_vez_la_segunda_recibe_el_motivo_y_solo_una_toca_el_microfono(monkeypatch, tmp_path):
    """La segunda prueba entra cuando la primera ya ha pasado la guarda pero aún no ha puesto su
    marca: guarda y marca van bajo el mismo candado, así que la segunda la ve y no abre otro stream."""
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes.CFG_SIN_CLAVE, dictado="hola que tal")
    monkeypatch.setattr(arnes._UI, "recording", lambda self, level: self.caja.eventos.append(("ui", "recording")))
    real, primera, segunda_entrando = nyx.app.bloqueo_de_prueba, threading.Event(), threading.Event()

    def guarda(*a, **k):  # la primera prueba se detiene tras su guarda hasta que la segunda está entrando
        motivo = real(*a, **k)
        if not primera.is_set():
            primera.set()
            assert segunda_entrando.wait(5)
        return motivo

    monkeypatch.setattr(nyx.app, "bloqueo_de_prueba", guarda)
    resultados = {}

    def segunda():
        assert primera.wait(5)
        segunda_entrando.set()
        resultados["segunda"] = json.loads(h["dictation-test"]())

    t = threading.Thread(target=segunda)
    _durante_la_siesta(monkeypatch, lambda segundos: t.join(5))  # la primera sigue grabando hasta que la segunda tenga respuesta
    t.start()
    resultados["primera"] = json.loads(h["dictation-test"]())
    t.join(5)
    assert not t.is_alive()
    assert sorted(r["ok"] for r in resultados.values()) == [False, True]  # una entra, la otra recibe el motivo
    denegada = next(r for r in resultados.values() if not r["ok"])
    assert denegada == {"ok": False, "error": BLOQUEO_PRUEBA}
    assert caja.eventos.count(("ui", "recording")) == 1 and caja.eventos.count(("stt", "hola que tal")) == 1  # un solo stream
    st = json.loads(h["status"]())
    assert st["busy"] is False and st["recording"] is False


def test_record_start_durante_la_prueba_no_abre_un_segundo_stream(monkeypatch, tmp_path):
    """`nyx record` mientras corre la prueba: el micrófono es de la prueba; la sesión no se construye."""
    import nyx.session

    construidas = []
    monkeypatch.setattr(nyx.session, "Session", lambda *a, **k: construidas.append((a, k)))  # nunca la real: abre el micrófono
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes.CFG_SIN_CLAVE, dictado="hola que tal")
    respuestas = []
    _durante_la_siesta(monkeypatch, lambda segundos: respuestas.append(json.loads(h["record-start"]('{"mic": true}'))))
    assert json.loads(h["dictation-test"]())["ok"] is True
    assert respuestas == [{"ok": False, "error": BLOQUEO_PRUEBA}] and construidas == []
    assert json.loads(h["status"]())["session"] is None


def test_la_tecla_de_dictar_durante_la_prueba_avisa_y_no_abre_otro_stream(monkeypatch, tmp_path):
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes.CFG_SIN_CLAVE, dictado="hola que tal")
    _durante_la_siesta(monkeypatch, lambda segundos: h["start"]())
    assert json.loads(h["dictation-test"]())["ok"] is True
    assert ("ui", "error", "prueba de dictado en curso") in caja.eventos  # toda nega de la tecla avisa
    assert json.loads(h["status"]())["recording"] is False


@pytest.mark.parametrize("fallo, linea", [
    (OSError("Error querying device -1"), "[test] OSError: Error querying device -1"),
    (RuntimeError("falla en dos\nlíneas"), "[test] RuntimeError: falla en dos líneas"),  # una línea de log es una línea física
], ids=["microfono", "mensaje-con-saltos"])
def test_un_fallo_de_la_prueba_deja_una_linea_error_en_el_log(monkeypatch, tmp_path, fallo, linea):
    """El doctor solo ve el error por el canal; el log del servicio guarda el motivo, como [error] en un dictado."""
    monkeypatch.setattr(arnes._Recorder, "start", lambda self: (_ for _ in ()).throw(fallo))
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes.CFG_SIN_CLAVE)
    assert json.loads(h["dictation-test"]())["ok"] is False
    [escrita] = [fisica.split(" ", 3)[2:] for fisica in arnes._log().splitlines() if "[test]" in fisica]
    assert escrita == ["ERROR", linea]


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
    nyx.app.prueba_de_dictado(_Recorder(eventos, reloj.monotonic), _Stt(eventos, reloj), 5.0, _Pildora(eventos))
    [linea] = [fisica.split(" ", 3)[3] for fisica in arnes._log().splitlines() if "[test]" in fisica]
    assert linea == f"[test] grabación 5.00 s · transcripción 2.00 s · RTF 0.40{cola}"


# --- GPU libre: el modelo está descargado y la prueba lo recarga como haría un dictado ----------------
def test_con_el_modelo_descargado_la_prueba_lo_recarga_como_un_dictado_y_termina(monkeypatch):
    """stt.model es None (GPU libre). La prueba pasa por Transcriber.transcribe, que espera al modelo
    y lo recarga solo (self-healing de spec 006): termina con el texto del modelo recargado. El reloj
    es el falso coordinado del fichero: ni la carga ni la transcripción fingidas mueven el reloj."""
    stt, box = gl._stt(monkeypatch)  # el Transcriber real con _load falso
    assert stt.model is None and stt.device is None
    eventos: list = []
    reloj = _reloj_falso(monkeypatch, eventos)
    res = nyx.app.prueba_de_dictado(_Recorder(eventos, reloj.monotonic), stt, 5.0, _Pildora(eventos))
    assert res == {"record_s": 5.0, "transcribe_s": 0.0, "rtf": 0.0, "text": "hola", "device": "cpu"}
    assert stt.model is not None and box["calls"] == 1  # exactamente una carga, la de la prueba


# ---------------------------------------------------------------- `nyx doctor --test`: el informe
_REAL_PATH = doc.Path  # _nvidia() lo sustituye: los Path que no sean el driver siguen siendo Path
RESPUESTA = {"ok": True, "record_s": 5.0, "transcribe_s": 0.4, "rtf": 0.08, "text": "hola que tal", "device": "cuda"}
SIN_SERVICIO = "el servicio no está en marcha: systemctl --user start nyx  (o ejecuta `nyx`) y repite"


def _canal(monkeypatch, respuesta=None, error: Exception | None = None) -> list:
    """hotkey.send_command por atributo del módulo (como hace _status_con_arranque): devuelve
    `respuesta` (str tal cual, o dict serializado), o lanza `error`. Devuelve lo que se le pidió:
    (comando, payload, plazo)."""
    pedido = []

    def send_command(cmd, payload="", timeout=5):

        pedido.append((cmd, payload, timeout))
        if error is not None:
            raise error
        return respuesta if isinstance(respuesta, str) else json.dumps(respuesta)

    monkeypatch.setattr(nyx.hotkey, "send_command", send_command)
    return pedido


def test_sin_servicio_no_avisa_de_hablar_y_dice_como_arrancarlo(monkeypatch, capsys):
    """El doctor ya sabe que el servicio está parado (status None): lo dice ANTES de mandar a hablar;
    nadie se queda hablando solo delante de un micrófono que no hay."""
    pedido = _canal(monkeypatch, error=OSError("No such file or directory"))
    r = td._R()
    doc._doctor_prueba(r, None)
    assert r.lineas == [("warn", "prueba de dictado", SIN_SERVICIO)]
    assert "habla ahora" not in capsys.readouterr().out and pedido == []  # ni aviso ni comando


def test_el_doctor_no_carga_el_servicio_entero_por_la_duracion_de_la_prueba():
    """`nyx doctor --test` solo necesita cuántos segundos graba la prueba (DICTATION_TEST_S, que vive
    con el resto del audio) y el canal de control: importar nyx.app —el servicio entero— por una
    constante, no. Un intérprete limpio corre la prueba y nyx.app no queda cargado."""
    codigo = textwrap.dedent('''
        import contextlib, io, sys
        from nyx import doctor
        class R:
            def warn(self, que, detalle=""): pass
            def ok(self, que, detalle=""): pass
        doctor.send_command = lambda cmd, payload="", timeout=5: '{"error": "nada"}'
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            doctor._doctor_prueba(R(), {"version": "9"})
        assert "habla ahora, 5 s" in out.getvalue(), out.getvalue()  # lo que graba el servicio (5 s, arriba)
        assert "nyx.app" not in sys.modules, sorted(m for m in sys.modules if m.startswith("nyx"))
    ''')
    hijo = subprocess.run([sys.executable, "-c", codigo], capture_output=True, text=True)
    assert hijo.returncode == 0, hijo.stderr


def test_si_el_servicio_muere_antes_del_comando_lo_dice_como_arrancarlo(monkeypatch):
    pedido = _canal(monkeypatch, error=OSError("No such file or directory"))  # vivo en el status, caído al enviar
    r = td._R()
    doc._doctor_prueba(r, {"version": "9.9"})
    assert r.lineas == [("warn", "prueba de dictado", SIN_SERVICIO)]
    assert pedido == [("dictation-test", "", None)]  # sin plazo: la carga del modelo puede tardar


def test_avisa_habla_ahora_antes_de_enviar_el_comando(monkeypatch, capsys):
    visto = []
    import nyx.hotkey

    def send_command(cmd, payload="", timeout=5):
        visto.append(capsys.readouterr().out)  # lo impreso hasta que se envía el comando
        return json.dumps(RESPUESTA)
    monkeypatch.setattr(nyx.hotkey, send_command.__name__, send_command)
    doc._doctor_prueba(td._R(), {})
    assert visto == ["\n▶ prueba de dictado: habla ahora, 5 s…\n"]


def test_doctor_con_test_termina_sin_excepcion_con_el_codigo_de_siempre(monkeypatch, capsys):
    td._OrdenesFalsas(backend="herdr", server_de_nyx=False, agente=None).instalar(monkeypatch)
    td._mundo_falso(monkeypatch, None, td._cfg_entera(False))  # sin servicio (parado)
    codigo = doc.doctor()
    capsys.readouterr()
    _canal(monkeypatch, error=OSError("No such file or directory"))  # después: él finge el canal entero
    assert doc.doctor(prueba=doc._doctor_prueba) == codigo  # el aviso de la prueba no es un problema
    out = capsys.readouterr().out
    assert "▶ prueba de dictado: habla ahora" not in out  # parado: no manda a hablar
    assert f"! prueba de dictado — {SIN_SERVICIO}" in out and "Traceback" not in out


def test_doctor_sin_test_no_pide_la_prueba(monkeypatch, capsys):
    td._OrdenesFalsas(backend="herdr", server_de_nyx=False, agente=None).instalar(monkeypatch)
    td._mundo_falso(monkeypatch, None, td._cfg_entera(False))
    pedido = _canal(monkeypatch, respuesta=RESPUESTA)
    doc.doctor()
    assert pedido == [] and "prueba de dictado" not in capsys.readouterr().out


def test_la_prueba_imprime_segundos_rtf_texto_y_consejo(monkeypatch):
    _canal(monkeypatch, respuesta=RESPUESTA)
    monkeypatch.setattr(doc, "_nvidia_sin_cuda", lambda: False)
    r = td._R()
    doc._doctor_prueba(r, {})
    assert r.lineas == [("ok", "prueba de dictado — RTF 0.08",
                         "grabación 5.00 s · transcripción 0.40 s en cuda · «hola que tal» · bien")]


def test_con_silencio_dice_que_no_ha_oido_nada_y_no_da_consejo_de_modelo(monkeypatch):
    _canal(monkeypatch, respuesta={**RESPUESTA, "text": "", "transcribe_s": 0.3, "rtf": 0.06})
    monkeypatch.setattr(doc, "_nvidia_sin_cuda", lambda: pytest.fail("con silencio no hay consejo de modelo"))
    r = td._R()
    doc._doctor_prueba(r, {})
    assert r.lineas == [("ok", "prueba de dictado", "no he oído nada · grabación 5.00 s · transcripción 0.30 s")]
    assert not any("small" in linea or "[cuda]" in linea for linea in r.lineas)


@pytest.mark.parametrize("respuesta, esperado", [
    ("unknown", ("warn", "prueba de dictado", "el servicio en marcha es de una versión anterior (responde «unknown»): reinícialo y repite")),
    ("error: lo que sea", ("warn", "prueba de dictado", "error: lo que sea")),
    ("no soy json", ("warn", "prueba de dictado", "no soy json")),
    ({"ok": False, "error": "Error querying device -1"}, ("warn", "prueba de dictado", "Error querying device -1")),
], ids=["servicio-viejo", "error-del-canal", "basura", "ok-false"])
def test_respuesta_que_no_es_un_resultado_es_un_aviso_con_el_motivo(monkeypatch, respuesta, esperado):
    _canal(monkeypatch, respuesta=respuesta)
    r = td._R()
    doc._doctor_prueba(r, {})
    assert r.lineas == [esperado]


@pytest.mark.parametrize("rtf, marca", [(2.5, "warn"), (1.2, "warn"), (1.0, "ok"), (0.4, "ok")],
                         ids=["lento", "algo-lento", "justo", "rapido"])
def test_mas_lento_que_el_tiempo_real_es_un_aviso_y_hasta_uno_no(monkeypatch, rtf, marca):
    _canal(monkeypatch, respuesta={**RESPUESTA, "rtf": rtf, "transcribe_s": rtf * 5.0, "device": "cpu"})
    monkeypatch.setattr(doc, "_nvidia_sin_cuda", lambda: False)
    r = td._R()
    doc._doctor_prueba(r, {})
    assert [tipo for tipo, _, _ in r.lineas] == [marca]  # una línea: aviso solo por encima de 1
    assert r.lineas[0][:2] == (marca, f"prueba de dictado — RTF {rtf:.2f}")
    assert "en cpu" in r.lineas[0][2] and "«hola que tal»" in r.lineas[0][2]


@pytest.mark.parametrize("rtf, device, nvidia_sin_cuda, consejo", [
    (0.4, "cuda", False, "bien"),
    (0.8, "cpu", True, "bien"),
    (1.0, "cuda", False, "bien"),  # justo el tiempo real no es «más lento que el tiempo real»
    (2.5, "cpu", False, 'va en CPU: prueba [stt] model = "small"'),
    (2.5, "cpu", True, "instala el extra [cuda] para usar la NVIDIA"),
    (2.5, "cuda", False, "más lenta que el tiempo real con la GPU: mira si otro programa la está usando"),
    (2.5, "cuda", True, "más lenta que el tiempo real con la GPU: mira si otro programa la está usando"),  # la GPU ya es suya
], ids=["rapido-gpu", "rapido-cpu", "justo", "lento-cpu", "lento-cpu-con-nvidia", "lento-gpu", "lento-gpu-con-nvidia"])
def test_el_consejo_segun_el_rtf_el_dispositivo_y_si_hay_nvidia_sin_usar(rtf, device, nvidia_sin_cuda, consejo):
    assert doc._consejo_rtf(rtf, device, nvidia_sin_cuda) == consejo


@pytest.mark.parametrize("rtf, device, se_mira", [
    (0.08, "cuda", False),  # rápida: no hay consejo que dar
    (0.5, "cpu", False),
    (2.5, "cuda", False),  # lenta con la GPU ya en uso: el consejo no depende de la NVIDIA
    (2.5, "cpu", True),  # lenta en CPU: ¿hay una NVIDIA sin usar?
], ids=["rapida-gpu", "rapida-cpu", "lenta-gpu", "lenta-cpu"])
def test_la_nvidia_sin_usar_solo_se_mira_si_el_consejo_la_necesita(monkeypatch, rtf, device, se_mira):
    """_nvidia_sin_cuda hace dlopen de cuBLAS y which(nvidia-smi), que la sección «Dictado» ya pagó:
    no se repite en cada prueba, solo cuando el consejo de una prueba lenta en CPU depende de ello."""
    miradas = []
    monkeypatch.setattr(doc, "_nvidia_sin_cuda", lambda: miradas.append(1) or False)
    _canal(monkeypatch, respuesta={**RESPUESTA, "rtf": rtf, "transcribe_s": rtf * 5.0, "device": device})
    doc._doctor_prueba(td._R(), {})
    assert len(miradas) == (1 if se_mira else 0)


def test_una_respuesta_ok_sin_el_contrato_es_un_aviso_sin_traceback(monkeypatch):
    _canal(monkeypatch, respuesta={"ok": True})  # un servicio que responde «ok» a secas
    r = td._R()
    doc._doctor_prueba(r, {})
    assert r.lineas == [("warn", "prueba de dictado", 'respuesta sin el contrato del comando: {"ok": true}')]


def test_un_texto_con_saltos_de_linea_sale_en_una_sola_linea_del_informe(monkeypatch):
    _canal(monkeypatch, respuesta={**RESPUESTA, "text": "hola\nque   tal\n"})
    r = td._R()
    doc._doctor_prueba(r, {})
    assert r.lineas == [("ok", "prueba de dictado — RTF 0.08", "grabación 5.00 s · transcripción 0.40 s en cuda · «hola que tal» · bien")]


def _nvidia(monkeypatch, dispositivos: int, cublas: bool, driver: bool, nvidia_smi: bool):
    """Lo que _nvidia_sin_cuda mira, fingido: ctranslate2 (dispositivos CUDA), cuBLAS 12 (carga o no),
    el driver (Path de /proc/driver/nvidia/version) y nvidia-smi en el PATH."""
    monkeypatch.setitem(sys.modules, "ctranslate2", types.SimpleNamespace(get_cuda_device_count=lambda: dispositivos))
    monkeypatch.setattr(ctypes, "CDLL", (lambda nombre: None) if cublas else lambda nombre: (_ for _ in ()).throw(OSError(nombre)))
    existe = types.SimpleNamespace(exists=lambda: driver)  # el driver, sí o no; los demás Path, los de verdad
    monkeypatch.setattr(doc, "Path", lambda p: existe if p == "/proc/driver/nvidia/version" else _REAL_PATH(p))
    monkeypatch.setattr(doc.shutil, "which", lambda nombre, *a, **k: "/usr/bin/nvidia-smi" if nvidia_smi and nombre == "nvidia-smi" else None)


@pytest.mark.parametrize("dispositivos, cublas, driver, nvidia_smi, esperado", [
    (1, True, True, True, False),  # la GPU se usa: no hay nada sin usar
    (1, False, True, True, True),  # GPU detectada, sin cuBLAS 12
    (0, True, True, True, True),  # ctranslate2 no la ve pero hay driver
    (0, True, False, True, True),  # …o nvidia-smi (Windows)
    (0, True, False, False, False),  # sin NVIDIA
], ids=["gpu-ok", "sin-cublas", "driver", "nvidia-smi", "sin-nvidia"])
def test_hay_nvidia_sin_cuda_si_el_dictado_no_puede_usar_una_nvidia(monkeypatch, dispositivos, cublas, driver, nvidia_smi, esperado):
    _nvidia(monkeypatch, dispositivos, cublas, driver, nvidia_smi)
    assert doc._nvidia_sin_cuda() is esperado


@pytest.mark.parametrize("cublas, linea", [
    (True, "  ✔ Whisper en GPU (1 CUDA)\n"),
    (False, "  ! GPU detectada pero sin cuBLAS 12 — reinstala con el extra [cuda]; mientras, usará CPU\n"),
], ids=["con-cublas", "sin-cublas"])
def test_la_seccion_de_dictado_sigue_diciendo_si_carga_cublas(monkeypatch, capsys, cublas, linea):
    """La comprobación de cuBLAS 12 vive en _carga_cublas12 y la comparten la sección «Dictado» y el
    consejo de la prueba: la sección dice lo mismo que antes de extraerla."""
    td._OrdenesFalsas(backend="herdr", server_de_nyx=False, agente=None).instalar(monkeypatch)
    td._mundo_falso(monkeypatch, None, td._cfg_entera(False))
    _nvidia(monkeypatch, 1, cublas, driver=True, nvidia_smi=True)  # después: _mundo_falso finge una máquina sin GPU
    doc.doctor()
    assert linea in capsys.readouterr().out


# ---------------------------------------------------------------- el CLI: `nyx doctor --test`
@pytest.mark.parametrize("argumentos, con_test", [(["--test"], True), ([], False), (["--otro"], False)],
                         ids=["--test", "sin-argumentos", "otro-argumento"])
def test_el_cli_pide_la_prueba_solo_con_test(monkeypatch, argumentos, con_test):
    """El cableado de main(): `--test` en cualquier sitio tras `doctor` le pasa a doctor() la prueba
    de dictado; sin `--test`, ninguna. doctor() no lleva un interruptor: recibe la prueba o no recibe
    nada."""
    monkeypatch.setattr(nyx.migrate, "run", lambda home=None: [])  # nunca el migrate real
    monkeypatch.setattr(nyx.platform_env, "prepare", lambda: None)  # no re-ejecuta el proceso
    pedido = []
    monkeypatch.setattr(doc, "doctor", lambda prueba=None: pedido.append(prueba) or 0)
    monkeypatch.setattr(sys, "argv", ["nyx", "doctor", *argumentos])
    with pytest.raises(SystemExit) as salida:
        nyx.app.main()
    assert salida.value.code == 0 and pedido == [doc._doctor_prueba if con_test else None]


# ---------------------------------------------------------------- documentación
RAIZ = Path(__file__).resolve().parents[1]


def test_el_readme_explica_doctor_test_y_que_el_texto_no_va_al_log():
    readme = (RAIZ / "README.md").read_text(encoding="utf-8")
    comprobar = readme[readme.index("### Comprobar"):readme.index("## Uso")]
    assert "nyx doctor --test" in comprobar  # en su bloque de código, como `nyx doctor`
    assert "no pega" in comprobar and "RTF" in comprobar and "tiempo real" in comprobar  # qué hace y qué imprime
    assert "`[log] transcripts = true`" in comprobar  # y dónde va el texto


def test_la_ayuda_del_cli_lista_doctor_test():
    assert "nyx doctor --test" in nyx.app.__doc__
