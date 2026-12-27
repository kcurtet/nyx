"""La transcripción larga cede el turno al dictado en cada segmento (spec 031, M1 — #36).

Siempre con modelo falso: `Transcriber._load` se monkeypatchea — la suite nunca importa
faster_whisper. El modelo falso devuelve un GENERADOR, como faster-whisper, al ritmo del test:
cada segmento largo espera un permiso (el test decide cuándo avanza la larga) y todo lo producido
va a `box["orden"]`, también los dictados, que pasan por `Transcriber.transcribe()` real.
"""
import threading
import time

import numpy as np
import pytest

import nyx.stt as o_stt
import nyx.transcribe as o_transcribe
from nyx.transcribe import SR

CFG = {"model": "m", "device": "cpu", "compute_type": "int8", "language": "es",
       "beam_size": 1, "vocabulary": []}


class _Seg:
    """Lo que faster-whisper produce por segmento: tiempos relativos al audio que recibió."""

    def __init__(self, start, end, text):
        self.start, self.end, self.text = start, end, text
        self.no_speech_prob = 0.0
        self.avg_logprob = 0.0
        self.compression_ratio = 1.0


class _ModeloFingido:
    """`transcribe()` devuelve (generador, info), como faster-whisper: el generador es
    `generate_segments()` y su estado vive en locales. Cada segundo del audio largo lleva su índice
    absoluto en las muestras: el modelo produce un segmento por segundo, con el índice leído del
    audio como texto — así transcribir `audio[k*SR:]` da lo mismo que la parte final del entero.
    Cada segmento espera un permiso de `box["permisos"]` (pidiendo: bajo la llave, sin soltarla
    hasta que llegue). El audio de dictado (1 s negativo) produce «dictado» al momento.
    `box["llamadas"]` guarda (modelo, muestras recibidas, initial_prompt) de cada llamada."""

    def __init__(self, box):
        self.box = box

    def transcribe(self, audio, **kw):
        self.box["llamadas"].append((self, audio.size, kw.get("initial_prompt")))
        return self._segmentos(audio), None

    def _segmentos(self, audio):
        box = self.box
        if audio.size == SR and audio[0] < 0:
            box["orden"].append("dictado")
            yield _Seg(0.0, 1.0, "dictado")
            return
        for i in range(audio.size // SR):
            box["pidiendo"] += 1
            if box["permisos"] is not None:
                box["permisos"].acquire()
            idx = int(audio[i * SR])
            box["orden"].append(f"seg {idx}")
            yield _Seg(float(i), float(i + 1), f"seg {idx}")


class _ModeloMudo:
    """Silencio o audio sin voz: el generador no produce nada (StopIteration al primer next())."""

    def __init__(self, box):
        self.box = box

    def transcribe(self, audio, **kw):
        self.box["llamadas"].append((self, audio.size, kw.get("initial_prompt")))
        return iter(()), None


def _largo(n: int) -> np.ndarray:
    """Audio de n segundos: el segundo i vale i (su índice absoluto)."""
    return np.repeat(np.arange(n, dtype=np.float32), SR)


DICTADO = np.full(SR, -1.0, np.float32)
ESPERADOS = [(f"seg {i}", float(i), float(i + 1)) for i in range(5)]


def _caja(porteria=True):
    """Sin portería (permisos None) el modelo falso produce todo seguido."""
    return {"permisos": threading.Semaphore(0) if porteria else None, "orden": [], "llamadas": [], "pidiendo": 0}


def _soltar(box, n):
    for _ in range(n):
        box["permisos"].release()


def _esperar(cond, que, plazo=5.0):
    fin = time.monotonic() + plazo
    while time.monotonic() < fin:
        if cond():
            return
        time.sleep(0.005)
    raise AssertionError(f"timeout esperando {que}")


def _parada(box, producidos):
    """Condición: la larga lleva `producidos` segmentos y espera su permiso bajo la llave."""
    return lambda: box["pidiendo"] == producidos + 1


def _en_hilo(fn, nombre, daemon=False):
    """Lanza `fn` en un hilo; `res[0]` es su valor de vuelta o la excepción que lo mató."""
    res = []

    def correr():
        try:
            res.append(fn())
        except Exception as e:  # noqa: BLE001
            res.append(e)

    h = threading.Thread(target=correr, name=nombre, daemon=daemon)
    h.start()
    return h, res


def _valor(res):
    assert res and not isinstance(res[0], BaseException), f"el hilo murió: {res}"
    return res[0]


def _stt(monkeypatch, box, modelo=None) -> o_stt.Transcriber:
    """Transcriber real, cargado con el modelo falso: cada load() instala un objeto nuevo."""
    monkeypatch.setattr(o_stt, "cuda_available", lambda: False)
    hacer = modelo or (lambda: _ModeloFingido(box))

    def _load(self, device):
        self.model, self.device = hacer(), device

    monkeypatch.setattr(o_stt.Transcriber, "_load", _load)
    t = o_stt.Transcriber(CFG)
    t.load()
    return t


def _de_larga(llamadas):
    return [c for c in llamadas if c[1] != SR]  # las llamadas con el audio largo (el dictado lleva 1 s)


def _intercalar(monkeypatch, estrategia, dictados=1):
    """La larga (5 segmentos) avanza a permisos; tras el segmento 0 llega cada dictado cuando el
    anterior terminó (transcribe() real). Devuelve (segmentos, orden, llamadas)."""
    box = _caja()
    t = _stt(monkeypatch, box)
    monkeypatch.setattr(o_stt, "YIELD_STRATEGY", estrategia)
    larga, res = _en_hilo(lambda: t.segments(_largo(5)), "larga")
    hilos = [larga]
    try:
        _soltar(box, 1)
        for j in range(dictados):
            _esperar(_parada(box, 1 + j), "la larga parada bajo la llave")
            d, _r = _en_hilo(lambda: t.transcribe(DICTADO), "dictado")
            hilos.append(d)
            _esperar(lambda: t.dictation_waiting, "el dictado esperando el modelo")
            _soltar(box, 1)
            d.join(5)
            assert not d.is_alive(), "el dictado esperaba al final de la lista: la llave no quedó libre"
            assert _valor(_r) == "dictado"
        _soltar(box, 4 - dictados)
        larga.join(5)
        assert not larga.is_alive()
        return _valor(res), box["orden"], box["llamadas"]
    finally:
        _soltar(box, 10)  # aunque falle: ningún hilo del test sobrevive al test
        for h in hilos:
            h.join(5)


# ------------------------------------------------------------------ criterio 1
def test_el_dictado_pasa_delante_antes_del_siguiente_segmento(monkeypatch):
    """Con dos segmentos producidos llega un dictado: la larga suelta la llave tras el segmento en
    curso, el dictado entra, y la larga termina con los 5 segmentos, en orden y sin repetir."""
    box = _caja()
    t = _stt(monkeypatch, box)
    larga, res_larga = _en_hilo(lambda: t.segments(_largo(5)), "larga")
    dictado = [None]
    try:
        _soltar(box, 2)
        _esperar(_parada(box, 2), "la larga parada bajo la llave tras 2 segmentos")
        dictado[0], res_d = _en_hilo(lambda: t.transcribe(DICTADO), "dictado")
        _esperar(lambda: t.dictation_waiting, "el dictado esperando el modelo")
        _soltar(box, 1)  # el segmento 2: la larga lo produce y suelta la llave
        dictado[0].join(5)
        assert not dictado[0].is_alive(), "el dictado esperaba al final de la lista: la llave no quedó libre"
        assert _valor(res_d) == "dictado"
        assert box["orden"] == ["seg 0", "seg 1", "seg 2", "dictado"]  # entró antes del segmento 3
        _soltar(box, 2)
        larga.join(5)
        assert not larga.is_alive()
        assert [(s.text, s.start, s.end) for s in _valor(res_larga)] == ESPERADOS
        assert box["orden"] == ["seg 0", "seg 1", "seg 2", "dictado", "seg 3", "seg 4"]
        assert len(box["llamadas"]) == 2  # la larga abrió UN generador; el dictado, el suyo
    finally:
        _soltar(box, 10)
        for h in (larga, *dictado):
            if h is not None:
                h.join(5)


# ------------------------------------------------------------------ criterio 3
def test_con_el_modelo_falso_reanudar_y_redecodificar_dan_lo_mismo(monkeypatch):
    """Con el modelo falso (sin memoria: un segmento por segundo, leído del audio) la estrategia no
    cambia el resultado y solo cambia el coste: re-decodificar abre un generador nuevo tras cada
    cesión, reanudar sigue con el primero. Con el modelo real re-decodificar NO da lo mismo
    (segmentación distinta desde la re-decodificación): por eso redecode es solo un respaldo —
    ver el comentario de YIELD_STRATEGY."""
    a_segs, a_orden, a_llamadas = _intercalar(monkeypatch, "resume", dictados=2)
    b_segs, b_orden, b_llamadas = _intercalar(monkeypatch, "redecode", dictados=2)
    assert a_orden == b_orden == ["seg 0", "seg 1", "dictado", "seg 2", "dictado", "seg 3", "seg 4"]
    assert [(s.text, s.start, s.end) for s in a_segs] == ESPERADOS
    assert [(s.text, s.start, s.end) for s in b_segs] == ESPERADOS
    assert len(a_llamadas) == 3  # un generador para la larga + los dos dictados
    assert len(b_llamadas) == 5  # el primero, dos re-decodificaciones y los dos dictados
    assert [c[1] for c in _de_larga(b_llamadas)] == [5 * SR, 3 * SR, 2 * SR]  # cada vez desde el último end


# ------------------------------------------------------------------ criterio 4
def test_dictados_encadenados_la_larga_cede_en_cada_segmento(monkeypatch):
    """Tres dictados seguidos: la larga cede en cada segmento hasta que no queda nadie esperando."""
    segs, orden, llamadas = _intercalar(monkeypatch, "resume", dictados=3)
    assert orden == ["seg 0", "seg 1", "dictado", "seg 2", "dictado", "seg 3", "dictado", "seg 4"]
    assert [(s.text, s.start, s.end) for s in segs] == ESPERADOS
    assert len(_de_larga(llamadas)) == 1  # y todo con el mismo generador


# ------------------------------- criterio 4, bis: «hasta que no queda nadie esperando»
PLAZO_COLADA_S = 0.1  # una larga que mira la cola una sola vez vuelve a la llave tras su único sueño (10 ms)


class _DictadosEnLaPuerta:
    """Lock envoltorio: los hilos «dictado» se quedan a la puerta —prioridad ya publicada, llave
    sin tomar— hasta que el test abre la puerta; los demás pasan recto. Con dos dictados a la puerta
    y la llave libre, una larga que mirara la cola una sola vez (un `if` en vez de `while`) entraría
    a la llave con gente esperando; si los dictados esperaran compitiendo por la llave, la larga se
    quedaría bloqueada detrás del que la tuviera y el orden no delataría nada. Si la larga entra con
    alguien en la puerta, queda anotado en `se_colo` y la puerta se abre: el fallo sale en el orden."""

    def __init__(self, real):
        self.real, self.abierta, self.se_colo = real, threading.Event(), False
        self.esperando = 0  # dictados a la puerta

    def __enter__(self):
        if threading.current_thread().name == "dictado":
            self.esperando += 1
            self.abierta.wait(5)  # con plazo: un test que muera sin abrir la puerta no cuelga el proceso
            self.esperando -= 1
            return self.real.__enter__()
        tomada = self.real.__enter__()
        if self.esperando and not self.abierta.is_set():
            self.se_colo = True
            self.abierta.set()
        return tomada

    def __exit__(self, *exc):
        return self.real.__exit__(*exc)


def test_dos_dictados_en_cola_la_larga_espera_a_que_no_quede_nadie(monkeypatch):
    """Dos dictados en cola a la vez —los dos antes de que la larga suelte el hueco—: la larga no
    vuelve al modelo hasta que han pasado los dos, seguidos, sin un segmento de la larga en medio."""
    box = _caja()
    t = _stt(monkeypatch, box)
    larga, res = _en_hilo(lambda: t.segments(_largo(5)), "larga")
    dictados = []
    try:
        _soltar(box, 2)
        _esperar(_parada(box, 2), "la larga parada bajo la llave tras 2 segmentos")
        puerta = _DictadosEnLaPuerta(t.lock)
        t.lock = puerta
        for _ in range(2):  # uno y luego otro: los dos a la puerta antes de que la larga suelte el hueco
            d, r = _en_hilo(lambda: t.transcribe(DICTADO), "dictado")
            dictados.append((d, r))
            _esperar(lambda: puerta.esperando == len(dictados), f"el dictado {len(dictados)} a la puerta")
        _soltar(box, 1)  # el segmento 2: la larga lo produce, suelta la llave y ve a los dos esperando
        _esperar(lambda: "seg 2" in box["orden"], "el segmento 2")
        if not puerta.abierta.wait(PLAZO_COLADA_S):  # la larga no se coló: sigue esperando; se abre la puerta
            puerta.abierta.set()
        _soltar(box, 2)
        for d, r in dictados:
            d.join(5)
            assert not d.is_alive(), "el dictado esperaba al final de la lista: la llave no quedó libre"
            assert _valor(r) == "dictado"
        larga.join(5)
        assert not larga.is_alive()
        assert box["orden"] == ["seg 0", "seg 1", "seg 2", "dictado", "dictado", "seg 3", "seg 4"]
        assert not puerta.se_colo, "la larga volvió al modelo con dictados esperando"
        assert [(s.text, s.start, s.end) for s in _valor(res)] == ESPERADOS
        assert len(box["llamadas"]) == 3  # la larga siguió con su generador; cada dictado abrió el suyo
    finally:
        _soltar(box, 10)
        for d, _r in dictados:
            d.join(5)
        larga.join(5)


# ------------------------------------------------------------------ criterio 5
def test_sin_dictados_un_solo_generador_y_los_mismos_segmentos(monkeypatch):
    """Sin nadie esperando la larga no cambia: un generador para los cinco segmentos."""
    box = _caja()
    t = _stt(monkeypatch, box)
    _soltar(box, 5)
    segs = t.segments(_largo(5))
    assert [(s.text, s.start, s.end) for s in segs] == ESPERADOS
    assert len(box["llamadas"]) == 1
    assert box["llamadas"][0][2] is None  # sin vocabulario ni contexto no hay initial_prompt


def test_sin_dictados_audio_sin_voz_generador_vacio(monkeypatch):
    box = _caja()
    t = _stt(monkeypatch, box, lambda: _ModeloMudo(box))
    assert t.segments(np.zeros(SR * 3, np.float32)) == []
    assert len(box["llamadas"]) == 1


# ------------------------------------------------------------------ la constante
def test_estrategia_desconocida_falla_claro(monkeypatch):
    box = _caja()
    t = _stt(monkeypatch, box, lambda: _ModeloMudo(box))
    monkeypatch.setattr(o_stt, "YIELD_STRATEGY", "loquesea")
    with pytest.raises(ValueError, match="YIELD_STRATEGY"):
        t.segments(_largo(5))


# ------------------------------------------------------------------ criterio 2
class _RecargaEnElHueco:
    """Lock envoltorio: la primera vez que alguien va a tomar la llave a través de él (el dictado,
    que ya publicó su prioridad: la larga lo ve y le cede), unload()+load() REALES cambian el
    modelo en ese hueco. La larga está esperando al dictado y la llave queda libre: es el único
    sitio donde el modelo puede cambiar entre medias (gpu_toggle() rechaza con una larga en curso)."""

    def __init__(self, real, t):
        self.real, self.t, self.armed = real, t, True

    def __enter__(self):
        if self.armed:
            self.armed = False
            self.t.unload()
            self.t.load()
        return self.real.__enter__()

    def __exit__(self, *exc):
        return self.real.__exit__(*exc)


@pytest.mark.parametrize("estrategia", ["resume", "redecode"])
def test_modelo_cambiado_entre_medias_redecodifica_desde_el_ultimo_segmento(monkeypatch, estrategia):
    """Mientras la larga espera al dictado, el modelo se descarga y se carga otro: la larga retoma
    desde el final del último segmento con el modelo nuevo, sin error y sin repetir segmentos."""
    box = _caja()
    t = _stt(monkeypatch, box)
    monkeypatch.setattr(o_stt, "YIELD_STRATEGY", estrategia)
    viejo = t.model
    larga, res = _en_hilo(lambda: t.segments(_largo(5)), "larga")
    dictado = [None]
    try:
        _soltar(box, 2)
        _esperar(_parada(box, 2), "la larga parada bajo la llave tras 2 segmentos")
        t.lock = _RecargaEnElHueco(t.lock, t)
        dictado[0], res_d = _en_hilo(lambda: t.transcribe(DICTADO), "dictado")
        _esperar(lambda: t.dictation_waiting, "el dictado esperando el modelo")
        assert t.model is viejo  # la recarga espera a que la larga suelte la llave
        _soltar(box, 1)  # el segmento 2: la larga lo produce, suelta la llave y espera al dictado
        dictado[0].join(5)
        assert not dictado[0].is_alive()
        assert _valor(res_d) == "dictado" and t.model is not viejo
        _esperar(_parada(box, 3), "la larga parada de nuevo bajo la llave")
        _soltar(box, 2)
        larga.join(5)
        assert not larga.is_alive()
        assert [(s.text, s.start, s.end) for s in _valor(res)] == ESPERADOS
        assert box["orden"] == ["seg 0", "seg 1", "seg 2", "dictado", "seg 3", "seg 4"]
        nuevo = t.model
        assert [c[0] for c in box["llamadas"]] == [viejo, nuevo, nuevo]  # el viejo, el dictado y la re-decodificación
        _m, muestras, prompt = box["llamadas"][2]
        assert muestras == 2 * SR and prompt.endswith("seg 2") and "seg 1" in prompt  # desde el final del segmento 2 quedan 2 s
    finally:
        _soltar(box, 10)
        for h in (larga, *dictado):
            if h is not None:
                h.join(5)


# ------------------------------------------------------------------ criterio 6
def test_transcribe_long_no_espera_a_dictation_waiting_entre_bloques():
    """Un solo mecanismo de cesión: transcribe_long con un STT que dice «dictado esperando» para
    siempre y cuyos segments() no lo miran devuelve el resultado en vez de colgarse en el sondeo."""
    llamadas = []

    class FakeSTT:
        dictation_waiting = True

        def segments(self, audio, context=""):
            llamadas.append(context)
            return [_Seg(0.0, 1.0, f"bloque {len(llamadas)}")]

    audio = np.random.default_rng(7).normal(0, 0.1, SR * 120).astype(np.float32)  # 2 min: por bloques
    limits = o_transcribe.blocks(audio.size, audio, 30)
    n = len(limits)
    assert n >= 2
    h, res = _en_hilo(lambda: o_transcribe.transcribe_long(FakeSTT(), audio, opts={"long_after_s": 60, "block_s": 30}),
                      "transcribe_long", daemon=True)
    h.join(5)
    assert not h.is_alive(), "transcribe_long se colgó esperando a dictation_waiting"
    segs = _valor(res)
    assert [s.text for s in segs] == [f"bloque {i}" for i in range(1, n + 1)]
    assert llamadas[0] == "" and llamadas[-1].endswith(f"bloque {n - 1}")  # el contexto entre bloques, como siempre
    assert segs[1].start == limits[1][0] / SR  # con el offset de cada bloque


def test_transcribe_long_con_transcriber_real_un_generador_por_bloque(monkeypatch):
    """Criterio 5 de punta a punta, sin dictados: el corto abre un generador; el largo, uno por
    bloque con su trozo de audio, y cada bloque da lo que daría transcribirlo solo."""
    box = _caja(porteria=False)
    t = _stt(monkeypatch, box)
    segs = o_transcribe.transcribe_long(t, _largo(3), opts={"long_after_s": 10})
    assert [(s.text, s.start, s.end) for s in segs] == ESPERADOS[:3]
    assert [c[1] for c in box["llamadas"]] == [3 * SR]

    box["llamadas"].clear()
    audio = _largo(120)
    limits = o_transcribe.blocks(audio.size, audio, 30)
    segs = o_transcribe.transcribe_long(t, audio, opts={"long_after_s": 60, "block_s": 30})
    esperados = [(f"seg {int(audio[a + i * SR])}", a / SR + i, a / SR + i + 1)
                 for a, b in limits for i in range((b - a) // SR)]  # un segmento por segundo entero de cada trozo
    assert [(s.text, s.start, s.end) for s in segs] == esperados
    assert [c[1] for c in box["llamadas"]] == [b - a for a, b in limits]  # un generador por bloque
