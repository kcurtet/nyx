"""Modo GPU libre (spec 006): unload/self-healing de Transcriber y Speaker, comando "gpu", tray.

Siempre con fakes: `Transcriber._load` y `Speaker.load` (o un módulo ptts falso) se
monkeypatchean — la suite nunca importa faster_whisper ni ptts de verdad.
"""
import sys
import threading
import time
import types

import numpy as np
import pytest

import nyx.config as o_cfg
import nyx.stt as o_stt
import nyx.tts as o_tts

# ---------------------------------------------------------------- fakes stt
CFG = {"model": "m", "device": "cpu", "compute_type": "int8", "language": "es",
       "beam_size": 1, "vocabulary": []}


class _Seg:
    def __init__(self, text):
        self.text = text


class _FakeModel:
    def transcribe(self, audio, **kw):
        return [_Seg(" hola")], None


def _stt(monkeypatch, lenta=False):
    """Transcriber con _load falso: cuenta llamadas y (si `lenta`) espera a `box["out"]`."""
    monkeypatch.setattr(o_stt, "cuda_available", lambda: False)
    box = {"calls": 0, "in": threading.Event(), "out": threading.Event()}
    if not lenta:
        box["out"].set()

    def _load(self, device):
        box["calls"] += 1
        box["in"].set()
        box["out"].wait(5)
        self.model, self.device = _FakeModel(), device

    monkeypatch.setattr(o_stt.Transcriber, "_load", _load)
    return o_stt.Transcriber(CFG), box


# ---------------------------------------------------------------- T1: Transcriber
def test_unload_suelta_y_es_idempotente(monkeypatch):  # A8
    t, box = _stt(monkeypatch)
    t.load()
    assert t.model is not None and t.ready.is_set()
    t.unload()
    assert t.model is None and t.device is None and t.error is None and not t.ready.is_set()
    t.unload()  # segunda llamada: no-op
    assert t.model is None and not t.ready.is_set()
    assert box["calls"] == 1  # unload no recarga


def test_transcribe_selfheal_descargado(monkeypatch):  # A8: model None + error None → carga y espera
    t, box = _stt(monkeypatch)
    assert t.model is None
    assert t.transcribe(np.zeros(16000, np.float32)) == "hola"
    assert box["calls"] == 1  # disparó exactamente una carga


def test_segments_selfheal_descargado(monkeypatch):  # A8: sesiones y ficheros pasan por aquí
    t, box = _stt(monkeypatch)
    assert [s.text for s in t.segments(np.zeros(16000, np.float32))] == [" hola"]
    assert box["calls"] == 1


def test_transcribe_raise_si_error_de_carga(monkeypatch):  # fallo de carga: como hoy, sin self-heal
    t, box = _stt(monkeypatch)
    t.error, _ = RuntimeError("sin modelo"), t.ready.set()
    with pytest.raises(RuntimeError):
        t.transcribe(np.zeros(1600, np.float32))
    with pytest.raises(RuntimeError):
        t.segments(np.zeros(1600, np.float32))
    assert box["calls"] == 0  # con error no se reintenta solo


def test_load_y_unload_se_serializan(monkeypatch):  # A10: nunca queda modelo con el modo libre
    t, box = _stt(monkeypatch, lenta=True)
    seen = []
    tl = threading.Thread(target=t.load)
    tl.start()
    box["in"].wait(5)
    assert t.lock.locked()  # load() tiene la llave DURANTE TODA la carga
    tu = threading.Thread(target=lambda: (t.unload(), seen.append(t.model is None)))
    tu.start()
    time.sleep(0.2)
    assert seen == []  # unload espera: no descarga bajo la carga en marcha
    box["out"].set()
    tl.join(5)
    tu.join(5)
    assert seen == [True] and t.model is None and not t.ready.is_set()  # cargó y luego descargó


def test_guard_sin_doble_carga(monkeypatch):  # A8: dos load() en marcha → una sola _load
    t, box = _stt(monkeypatch, lenta=True)
    ts = [threading.Thread(target=t.load) for _ in range(2)]
    for x in ts:
        x.start()
    box["in"].wait(5)
    time.sleep(0.2)
    assert box["calls"] == 1  # la 2ª load() volvió por el guard
    box["out"].set()
    for x in ts:
        x.join(5)
    assert box["calls"] == 1 and t.model is not None
    t.load()  # ya cargado: también return temprano
    assert box["calls"] == 1


def test_stt_guard_atomico_barrera(monkeypatch):  # N load() simultáneos → exactamente 1 _load
    """El guard check-then-set (`is_set() or ...` + `set()`) deja pasar a N hilos que evalúan
    a la vez; test_guard_sin_doble_carga solo cubre el secuencial. Con el ganador aparcado
    DENTRO de _load (model aún None) y, si el guard es un Event, el calendario adverso forzado
    (is_set→False), TODOS pasan el guard: solo un guard atómico sobrevive a eso."""
    t, box = _stt(monkeypatch, lenta=True)
    if isinstance(t._loading, threading.Event):
        t._loading.is_set = lambda: False  # type: ignore[method-assign]
    bar = threading.Barrier(8)
    ts = [threading.Thread(target=lambda b=bar, x=t: (b.wait(), x.load())) for _ in range(8)]
    for x in ts:
        x.start()
    box["in"].wait(5)  # el ganador ya está DENTRO de _load (llave tomada, model aún None)
    time.sleep(0.2)  # los otros 7 evalúan el guard con la carga a medias
    box["out"].set()
    for x in ts:
        x.join(10)
    assert box["calls"] == 1


def test_on_loaded_se_llama_tras_exito(monkeypatch):  # y NO tras carga fallida
    t, _box = _stt(monkeypatch)
    hits = []
    t.on_loaded = lambda: hits.append(1)
    t.load()
    assert hits == [1]
    t.unload()

    def roto(self, device):
        raise RuntimeError("roto")

    monkeypatch.setattr(o_stt.Transcriber, "_load", roto)
    with pytest.raises(RuntimeError):
        t.load()
    assert hits == [1] and t.error is not None


def test_load_async_dispara_y_no_bloquea(monkeypatch):  # #4: spawn público (start de un dictado, gpu_toggle)
    t, box = _stt(monkeypatch, lenta=True)
    t0 = time.monotonic()
    t.load_async()
    assert time.monotonic() - t0 < 1.0  # vuelve al momento: no espera al modelo
    assert box["in"].wait(5)
    box["out"].set()
    fin = time.time() + 5
    while t.model is None and time.time() < fin:
        time.sleep(0.02)
    assert t.model is not None and t.ready.is_set()


class _RaceLock:
    """Lock envoltorio que dispara un unload() justo ANTES de la primera adquisición: el
    consumidor ya pasó _ensure_loaded() y va a tomar la llave (la intercalación exacta de la
    carrera NoneType.transcribe, forzada de forma determinista)."""

    def __init__(self, real, t):
        self.real, self.t, self.armed = real, t, True

    def __enter__(self):
        if self.armed:
            self.armed = False
            self.t.unload()  # el unload gana la llave en el hueco y COMPLETA: model = None
        return self.real.__enter__()

    def __exit__(self, *exc):
        return self.real.__exit__(*exc)


def test_transcribe_race_unload_en_hueco(monkeypatch):  # NoneType.transcribe → self-heal
    t, box = _stt(monkeypatch)
    t.load()
    t.lock = _RaceLock(t.lock, t)
    assert t.transcribe(np.zeros(1600, np.float32)) == "hola"  # reintenta y devuelve texto
    assert box["calls"] == 2  # cargó, descargaron en el hueco y volvió a cargar


def test_segments_race_unload_en_hueco(monkeypatch):  # mismo hueco en segments()
    t, box = _stt(monkeypatch)
    t.load()
    t.lock = _RaceLock(t.lock, t)
    assert [s.text for s in t.segments(np.zeros(1600, np.float32))] == [" hola"]
    assert box["calls"] == 2


# ---------------------------------------------------------------- T2: Speaker (voz bajo demanda, spec 010)
TTS_CFG = {"model": "m", "quant": False, "voice": "es", "lexicon": {}}


def _ptts_falso(monkeypatch, cls):
    mod = types.ModuleType("ptts")
    mod.TTS = cls
    monkeypatch.setitem(sys.modules, "ptts", mod)


def _tts_falso(monkeypatch, fallos=0):
    """Módulo ptts falso (el seam público de Speaker): cuenta construcciones; las `fallos` primeras
    revientan; con box["lenta"] cada construcción queda aparcada hasta box["out"] (box["in"] se
    pone al aparcar). `hablado`: las frases que la voz ha leído (menos el calentamiento «Hola.»)."""
    box = {"inits": 0, "fallos": fallos, "lenta": False, "in": threading.Event(), "out": threading.Event(),
           "hablado": []}

    class TTS:
        def __init__(self, **kw):
            box["inits"] += 1
            if box["inits"] <= box["fallos"]:
                raise RuntimeError("sin red")
            box["in"].set()
            if box["lenta"]:
                box["out"].wait(5)
            self.sample_rate = 16000

        def stream(self, part):
            if part != "Hola.":
                box["hablado"].append(part)
            return iter([np.zeros(4, np.float32)])

    _ptts_falso(monkeypatch, TTS)
    return box


def _sin_salida_de_audio(monkeypatch):
    """sounddevice falso: el hilo de _run() «escribe» en un stream que no suena."""

    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def write(self, chunk):
            pass

        def abort(self):
            pass

    mod = types.ModuleType("sounddevice")
    mod.OutputStream = lambda **kw: Stream()
    monkeypatch.setitem(sys.modules, "sounddevice", mod)


def _esperar(cond, que=""):
    fin = time.time() + 5
    while time.time() < fin:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError(f"timeout esperando {que}")


def _en_hilo(fn):
    """Lanza `fn` en un hilo y devuelve (hilo, lista_resultado): para probar que una llamada espera."""
    res = []
    t = threading.Thread(target=lambda: res.append(fn()))
    t.start()
    return t, res


def test_speaker_nace_no_pedida_y_no_construye_nada(monkeypatch):  # criterio 8
    box = _tts_falso(monkeypatch)
    sp = o_tts.Speaker(TTS_CFG)
    assert sp.state == o_tts.NO_PEDIDA and box["inits"] == 0  # nadie la ha pedido
    assert sp.load() is True
    assert sp.state == o_tts.LISTA and box["inits"] == 1


def test_speaker_cargando_mientras_construye(monkeypatch):
    box = _tts_falso(monkeypatch)
    box["lenta"] = True
    sp = o_tts.Speaker(TTS_CFG)
    sp.load_async()
    assert box["in"].wait(5) and sp.state == o_tts.CARGANDO
    box["out"].set()
    _esperar(lambda: sp.state == o_tts.LISTA, "la voz lista")
    assert sp.tts is not None


def test_speaker_carga_fallida_pasa_a_fallida(monkeypatch):
    _tts_falso(monkeypatch, fallos=1)
    sp = o_tts.Speaker(TTS_CFG)
    assert sp.load() is False
    assert sp.state == o_tts.FALLIDA and sp.tts is None


def test_speaker_unload_idempotente(monkeypatch):  # A8
    box = _tts_falso(monkeypatch)
    sp = o_tts.Speaker(TTS_CFG)
    sp.load()
    assert sp.tts is not None and sp.state == o_tts.LISTA
    sp.unload()
    assert sp.tts is None and sp.state == o_tts.NO_PEDIDA  # descargada: sin cargar hasta que se pida
    sp.unload()  # segunda llamada: no-op
    assert sp.tts is None and box["inits"] == 1


def test_say_con_tts_descargado_recarga_y_lee(monkeypatch):  # A8: self-heal en say
    box = _tts_falso(monkeypatch)
    _sin_salida_de_audio(monkeypatch)
    sp = o_tts.Speaker(TTS_CFG)
    sp.load()
    sp.unload()
    assert sp.say("Hola mundo.") is True  # recargó solo y habló: ni hang ni False
    _esperar(lambda: box["hablado"] == ["Hola mundo."], "la lectura")
    assert box["inits"] == 2 and sp.state == o_tts.LISTA


def test_say_espera_la_carga_en_segundo_plano_y_habla(monkeypatch):  # criterio 9
    """La carga que lanza send_order va en segundo plano: la petición de voz la espera y no duplica."""
    box = _tts_falso(monkeypatch)
    box["lenta"] = True
    _sin_salida_de_audio(monkeypatch)
    sp = o_tts.Speaker(TTS_CFG)
    sp.load_async()
    assert box["in"].wait(5)
    t, res = _en_hilo(lambda: sp.say("algo."))
    time.sleep(0.2)
    assert res == [] and sp.state == o_tts.CARGANDO  # la petición espera…
    box["out"].set()
    t.join(5)
    assert res == [True] and box["inits"] == 1  # …y habla con la única construcción
    _esperar(lambda: box["hablado"] == ["algo."], "la lectura")


def test_say_tras_un_fallo_reintenta_espera_y_habla(monkeypatch):  # reintento tras fallo
    box = _tts_falso(monkeypatch, fallos=1)
    _sin_salida_de_audio(monkeypatch)
    sp = o_tts.Speaker(TTS_CFG)
    assert sp.say("primera.") is False and sp.state == o_tts.FALLIDA  # el fallo: aviso, no hang
    box["lenta"] = True
    t, res = _en_hilo(lambda: sp.say("segunda."))
    assert box["in"].wait(5)
    time.sleep(0.2)
    assert res == [] and sp.state == o_tts.CARGANDO  # el reintento vuelve a cargar y la petición espera
    box["out"].set()
    t.join(5)
    assert res == [True] and box["inits"] == 2 and sp.state == o_tts.LISTA
    _esperar(lambda: box["hablado"] == ["segunda."], "la lectura")


def test_say_sigue_fallando_limpio_si_carga_falla(monkeypatch):  # A3: aviso, no hang (también al reintentar)
    box = _tts_falso(monkeypatch, fallos=2)
    sp = o_tts.Speaker(TTS_CFG)
    assert sp.say("algo") is False and sp.say("otro") is False
    assert box["inits"] == 2 and sp.state == o_tts.FALLIDA and sp.tts is None


def test_speaker_guard_sin_doble_carga(monkeypatch):  # una sola construcción aunque llamen dos
    box = _tts_falso(monkeypatch)
    box["lenta"] = True
    sp = o_tts.Speaker(TTS_CFG)
    ts = [_en_hilo(sp.load)[0] for _ in range(2)]
    box["in"].wait(5)
    time.sleep(0.2)
    assert box["inits"] == 1  # la 2ª load() espera el veredicto de la primera
    box["out"].set()
    for x in ts:
        x.join(5)
    assert box["inits"] == 1 and sp.tts is not None and sp.state == o_tts.LISTA
    assert sp.load() is True and box["inits"] == 1  # ya cargada: también vuelve al momento


def test_speaker_load_async_dispara_y_no_bloquea(monkeypatch):  # #4: spawn público (send_order)
    box = _tts_falso(monkeypatch)
    box["lenta"] = True
    sp = o_tts.Speaker(TTS_CFG)
    t0 = time.monotonic()
    sp.load_async()
    assert time.monotonic() - t0 < 1.0  # vuelve al momento: no espera a la voz
    assert box["in"].wait(5)
    box["out"].set()
    _esperar(lambda: sp.state == o_tts.LISTA, "la voz lista")
    assert sp.tts is not None
    sp.load_async()  # ya lista: no construye otra
    time.sleep(0.1)
    assert box["inits"] == 1


def test_tts_guard_atomico_barrera(monkeypatch):  # N load() simultáneos → exactamente 1 TTS()
    """Gemelo del de stt: TTS aparcado en construcción y 8 hilos entrando a la vez."""
    box = _tts_falso(monkeypatch)
    box["lenta"] = True
    sp = o_tts.Speaker(TTS_CFG)
    bar = threading.Barrier(8)
    ts = [threading.Thread(target=lambda b=bar, s=sp: (b.wait(), s.load())) for _ in range(8)]
    for x in ts:
        x.start()
    box["in"].wait(5)
    time.sleep(0.2)
    box["out"].set()
    for x in ts:
        x.join(10)
    assert box["inits"] == 1 and sp.state == o_tts.LISTA


def test_unload_no_espera_la_carga_en_curso_y_la_descarta_al_terminar(monkeypatch):
    """Builder-check: «Liberar GPU» con la voz cargándose en segundo plano no puede esperar 4-9 s
    (el tray diría «nyx no responde (ocupado)»): descarga ya, la carga en curso queda invalidada
    (nadie la espera) y, si termina, se descarta: esa carga no deja la voz dentro. Si después se
    pide la voz, se carga y se queda (D8: la voz también vive en GPU libre)."""
    box = _tts_falso(monkeypatch)
    box["lenta"] = True
    _sin_salida_de_audio(monkeypatch)
    sp = o_tts.Speaker(TTS_CFG)
    colgada, _res = _en_hilo(sp.load)
    try:
        assert box["in"].wait(5)
        t0 = time.monotonic()
        sp.unload()
        assert time.monotonic() - t0 < 1.0 and sp.state == o_tts.NO_PEDIDA
        box["lenta"] = False
        t0 = time.monotonic()
        assert sp.say("hola.") is True  # la petición siguiente no espera la carga invalidada: carga OTRA vez
        assert time.monotonic() - t0 < 2.0
        _esperar(lambda: box["hablado"] == ["hola."], "la lectura")
        assert box["inits"] == 2 and sp.state == o_tts.LISTA
    finally:  # aunque falle: la carga invalidada, al terminar tarde, loguea su descarte; que sea DENTRO del test
        box["out"].set()  # (un hilo de carga que sobreviva al teardown escribiría en el log real)
        _esperar(lambda: _cargas_vivas() == 0, "el descarte de la carga invalidada")
        colgada.join(5)
    assert sp.state == o_tts.LISTA and sp.tts is not None  # la invalidada no pisa la voz buena


def _cargas_vivas() -> int:
    """Hilos de construcción de phonon (nyx-voz-carga) que siguen vivos."""
    return sum(1 for t in threading.enumerate() if t.name == "nyx-voz-carga" and t.is_alive())


def test_la_primera_peticion_que_provoca_la_carga_colgada_tambien_renuncia(monkeypatch):  # G1
    """El dueño de la carga no se libra del tope: `nyx say`, la tecla de leer o «léeme esto» con la
    voz sin cargar son los que PROVOCAN la construcción; si se cuelga, esa petición también renuncia
    dentro del plazo (antes construía en su propio hilo: viva indefinidamente, sin tope ni log)."""
    box = _tts_falso(monkeypatch)
    box["lenta"] = True  # y box["out"] no se suelta: esta carga no termina
    _sin_salida_de_audio(monkeypatch)
    sp = o_tts.Speaker(TTS_CFG, tope_carga=0.2)
    t0 = time.monotonic()
    peticion, res = _en_hilo(lambda: sp.say("algo."))  # nadie la precargó: esta petición es la dueña
    try:
        assert box["in"].wait(5)
        peticion.join(2.0)
        assert not peticion.is_alive(), "la petición seguía viva pasados 2 s (tope: 0.2 s)"
        assert res == [False] and time.monotonic() - t0 < 2.0  # renuncia dentro del plazo…
        assert sp.state == o_tts.FALLIDA  # …el estado lo dice…
        assert "no ha terminado de cargar en 0.2 s" in o_cfg.LOG_PATH.read_text(encoding="utf-8")  # …y el log
        box["lenta"] = False
        assert sp.say("otro.") is True  # «arreglado» el falso, un reintento carga y habla
        _esperar(lambda: box["hablado"] == ["otro."], "la lectura")
    finally:  # aunque falle: ningún hilo aparcado puede sobrevivir al test (loguearía tras el teardown)
        box["out"].set()
        _esperar(lambda: _cargas_vivas() == 0, "el fin del intento colgado")
        peticion.join(5)
    assert sp.state == o_tts.LISTA and sp.tts is not None  # el colgado, al terminar tarde, no pisa nada


def test_estres_load_say_unload_con_cargas_que_se_cuelgan_brevemente(monkeypatch):  # G1
    """El estrés del revisor: 8 hilos alternando load()/say()/unload() mientras las construcciones
    se cuelgan brevemente (a menudo más que el tope) y algunas fallan. Cada llamada vuelve en un
    tiempo acotado; por el camino `lista ⇒ voz asignada` y `_cargando ≤ _gen`; al acabar no queda
    ningún hilo vivo (ni los de carga), `lista ⇔ voz asignada`, no hay intento en vuelo y el
    Speaker sigue usable (calmado el falso, load() carga y devuelve True)."""
    import random

    calma = [False]

    class _TTS:
        def __init__(self, **kw):
            if not calma[0]:
                time.sleep(random.random() * 0.06)  # 0-60 ms: el tope es 20 ms
                if random.random() < 0.2:
                    raise RuntimeError("sin red")
            self.sample_rate = 16000

        def stream(self, part):
            return iter([np.zeros(4, np.float32)])

    random.seed(18)
    _ptts_falso(monkeypatch, _TTS)
    _sin_salida_de_audio(monkeypatch)
    sp = o_tts.Speaker(TTS_CFG, tope_carga=0.02)
    ops = (sp.load, lambda: sp.say("algo."), sp.unload)

    def trabajar(i):
        rng = random.Random(i)
        for _ in range(12):
            ops[rng.choice((0, 1, 1, 2))]()
            time.sleep(rng.random() * 0.01)

    hilos = [threading.Thread(target=trabajar, args=(i,), daemon=True, name=f"estres-{i}") for i in range(8)]
    try:
        for x in hilos:
            x.start()
        while any(x.is_alive() for x in hilos):
            with sp._cv:  # las invariantes, leídas bajo la condición (snapshot coherente)
                assert (sp._state == o_tts.LISTA) == (sp.tts is not None)  # lista ⇔ voz asignada
                assert sp._cargando is None or sp._cargando <= sp._gen
            time.sleep(0.001)
        for x in hilos:
            x.join(5)
        assert not any(x.is_alive() for x in hilos)
    finally:  # aunque falle: ningún hilo del test puede sobrevivirle
        calma[0] = True
        _esperar(lambda: not any(t.is_alive() and (t.name == "nyx-voz-carga" or t.name.startswith("estres-"))
                                 for t in threading.enumerate()), "el fin de todos los hilos")
    assert (sp.state == o_tts.LISTA) == (sp.tts is not None) and sp._cargando is None
    assert sp.load() is True and sp.state == o_tts.LISTA  # tras la tormenta, la voz carga (o ya está)


class _HuecoEnUnload:
    """Lock envoltorio: justo ANTES de que unload() tome la llave (ya publicó «no pedida»), entra
    una carga completa por el hueco — la intercalación que dejaba el estado en «lista» con la voz
    borrada (lo cazó el estrés del revisor, ~1 de 100 bajo carga de CPU)."""

    def __init__(self, real, sp):
        self.real, self.sp, self.armed = real, sp, True

    def __enter__(self):
        if self.armed:
            self.armed = False
            self.sp.load()  # un intento NUEVO y válido: construye (rápido) y publica «lista»
        return self.real.__enter__()

    def __exit__(self, *exc):
        return self.real.__exit__(*exc)


def test_unload_no_deja_el_estado_en_lista_con_la_voz_borrada(monkeypatch):
    """Invariante `lista ⇔ voz asignada` también frente a una carga que termina dentro del hueco de
    unload(): la voz que suelta unload() es la que había al decidir, nunca una recién publicada."""
    _tts_falso(monkeypatch)
    sp = o_tts.Speaker(TTS_CFG)
    assert sp.load() is True and sp.state == o_tts.LISTA
    sp._lock = _HuecoEnUnload(sp._lock, sp)
    sp.unload()
    assert (sp.state == o_tts.LISTA) == (sp.tts is not None)  # coherentes…
    assert sp.state == o_tts.NO_PEDIDA and sp.tts is None  # …y la descarga manda: nada queda en memoria
    assert sp.load() is True and sp.state == o_tts.LISTA  # y la voz vuelve a funcionar


def test_una_carga_colgada_no_cuelga_la_peticion_lo_dice_el_log_y_un_reintento_funciona(monkeypatch):
    """F2 (#18): si la construcción de phonon se cuelga, ninguna petición espera para siempre —
    tampoco la que la provoca (G1). Pasado el tope, la petición renuncia (una línea en el log), el
    estado pasa a «fallida» y un reintento abre OTRO intento; el colgado, si termina tarde, se
    descarta."""
    box = _tts_falso(monkeypatch)
    box["lenta"] = True  # y box["out"] no se suelta: esta carga no termina
    _sin_salida_de_audio(monkeypatch)
    sp = o_tts.Speaker(TTS_CFG, tope_carga=0.2)  # el tope real es TOPE_CARGA_S; aquí, diminuto
    colgada, _res = _en_hilo(sp.load)  # quien provoca el intento que se cuelga
    try:
        assert box["in"].wait(5) and sp.state == o_tts.CARGANDO
        colgada.join(2.0)
        assert not colgada.is_alive() and _res == [False]  # el dueño renuncia: no se cuelga
        assert sp.state == o_tts.FALLIDA
        assert "no ha terminado de cargar en 0.2 s" in o_cfg.LOG_PATH.read_text(encoding="utf-8")
        box["lenta"] = False
        assert sp.say("otro.") is True  # el reintento abre otro intento y funciona
        _esperar(lambda: box["hablado"] == ["otro."], "la lectura")
        assert sp.state == o_tts.LISTA and box["inits"] == 2
    finally:  # aunque falle: ningún hilo aparcado puede sobrevivir al test (loguearía tras el teardown)
        box["out"].set()  # el intento colgado termina tarde: su resultado se descarta, no pisa la voz buena
        _esperar(lambda: _cargas_vivas() == 0, "el fin del intento colgado")
        colgada.join(5)
    assert sp.state == o_tts.LISTA and sp.tts is not None
    assert o_cfg.LOG_PATH.read_text(encoding="utf-8").count("phonon listo") == 1


# ---------------------------------------------------------------- T3: comando "gpu"
class _GateStt:
    def __init__(self):
        self.lock = threading.Lock()
        self.model = object()
        self.unloads = self.loads = 0

    def unload(self):
        self.unloads += 1
        self.model = None

    def load(self):
        self.loads += 1
        self.model = object()

    def load_async(self):
        threading.Thread(target=self.load, daemon=True).start()


class _GateSpeaker:
    def __init__(self):
        self.speaking = False
        self.unloads = 0

    def unload(self):
        self.unloads += 1


def test_gpu_toggle_libera_y_rechaza_con_trabajo():  # A9 + A5
    from nyx.app import gpu_toggle

    avisos = []
    stt, spk = _GateStt(), _GateSpeaker()
    state, session = {"recording": False, "busy": False, "gpu_free": False}, {"s": None}
    assert gpu_toggle(state, stt, spk, session, avisos.append) == ""  # idle: alterna
    assert state["gpu_free"] and stt.unloads == 1 and spk.unloads == 1

    state["gpu_free"], stt.unloads, spk.unloads = False, 0, 0
    state["recording"] = True  # dictado entre keydown y release: sin llave, pero rechaza
    assert gpu_toggle(state, stt, spk, session, avisos.append)
    state["recording"] = False
    state["busy"] = True
    assert gpu_toggle(state, stt, spk, session, avisos.append)
    state["busy"] = False
    session["s"] = object()  # sesión en el hueco entre bloques de 25 s
    assert gpu_toggle(state, stt, spk, session, avisos.append)
    session["s"] = None
    spk.speaking = True  # leyendo en voz alta
    assert gpu_toggle(state, stt, spk, session, avisos.append)
    spk.speaking = False
    with stt.lock:  # transcripción de fichero en curso (llave tomada)
        assert gpu_toggle(state, stt, spk, session, avisos.append)
    assert not state["gpu_free"] and stt.unloads == 0 and spk.unloads == 0
    assert avisos and all(avisos)  # siempre con aviso, nunca en silencio


def test_gpu_toggle_salir_precarga():
    from nyx.app import gpu_toggle

    stt = _GateStt()
    stt.model = None
    state = {"recording": False, "busy": False, "gpu_free": True}
    assert gpu_toggle(state, stt, _GateSpeaker(), {"s": None}, lambda m: None) == ""
    assert not state["gpu_free"]
    fin = time.time() + 5
    while stt.loads == 0 and time.time() < fin:
        time.sleep(0.02)
    assert stt.loads == 1  # recarga (precarga) en segundo plano


def test_recarga_apaga_el_modo(monkeypatch):  # D4b (spec 006) para Whisper; D8 (spec 010) para la voz
    """Solo la recarga de Whisper apaga el modo GPU libre. La voz se carga bajo demanda también en
    GPU libre (D8) y no toca el modo."""
    from nyx.app import _link_gpu_free

    t, _box = _stt(monkeypatch)  # Transcriber real con _load falso
    voz = _tts_falso(monkeypatch)
    spk = o_tts.Speaker(TTS_CFG)  # Speaker real con ptts falso
    state = {"gpu_free": True}
    _link_gpu_free(state, t)
    t.load()
    assert state["gpu_free"] is False
    state["gpu_free"] = True
    spk.load()  # la voz se pide con el modo activo
    assert state["gpu_free"] is True and spk.state == o_tts.LISTA and voz["inits"] == 1
