"""Dictado en vivo (spec #41, #48): el sumidero del Recorder, el recortador de frases, el hilo
`nyx-dictado` y la sección `[dictado]` de la config. Todo con dobles: VAD falso (una probabilidad por
ventana de 512), stt falso con latencia por audio; el audio avanza empujando bloques, nunca esperando
al reloj. Ni micro (Recorder real solo con su callback, sin stream), ni modelo, ni servicio."""
from __future__ import annotations

import subprocess
import sys
import threading

import numpy as np
import pytest
from test_modo import _VAD, BLOQUE, SR, VENTANA, _silencio, _voz  # noqa: E402  (los dobles del arnés)

import nyx.audio
import nyx.dictado


# ---------------------------------------------------------------- el Recorder entrega los bloques (R1)
def _bloque(valor: float) -> np.ndarray:
    return np.full((BLOQUE, 1), valor, dtype=np.float32)


def test_el_recorder_entrega_cada_bloque_al_sumidero_ademas_de_acumularlo():
    al_sumidero: list[np.ndarray] = []
    rec = nyx.audio.Recorder()
    rec.on_block = al_sumidero.append  # el sumidero se pone por dictado (app.start()), no en el constructor
    rec._cb(_bloque(0.5), BLOQUE, 0, None)
    rec._cb(_bloque(0.25), BLOQUE, 0, None)
    assert [b.shape for b in al_sumidero] == [(BLOQUE,), (BLOQUE,)] and al_sumidero[0][0] == 0.5  # cada bloque, tal cual
    audio = rec.stop()
    assert audio.shape == (2 * BLOQUE,) and audio[BLOQUE] == 0.25  # …y los acumula como hoy


def test_sin_sumidero_el_recorder_es_exactamente_el_de_hoy():
    rec = nyx.audio.Recorder()
    assert rec.on_block is None
    rec._cb(_bloque(0.5), BLOQUE, 0, None)
    rec._cb(_bloque(0.05), BLOQUE, 0, None)
    assert rec.level == pytest.approx(0.05 * 12)  # el vúmetro sale del último bloque (RMS × 12), como hoy
    audio = rec.stop()
    assert audio.shape == (2 * BLOQUE,) and audio[0] == 0.5 and audio[BLOQUE] == 0.05 and rec.level == 0.0


def test_la_firma_del_recorder_es_la_de_hoy_el_sumidero_es_un_atributo():
    import inspect

    firma = inspect.signature(nyx.audio.Recorder.__init__)
    assert list(firma.parameters) == ["self", "samplerate", "device"]  # ni un parámetro más: se cambia por dictado
    assert firma.parameters["samplerate"].default == nyx.audio.SR and firma.parameters["device"].default is None
    assert nyx.audio.Recorder().on_block is None  # sin sumidero hasta que alguien lo pone


# ---------------------------------------------------------------- el recortador de frases (M1, M6): ventana a ventana, sin reloj
from nyx.dictado import CONTEXTO, DictadoEnVivo, Recortador, ventanas_de_pausa  # noqa: E402


def _ventana(valor: float) -> np.ndarray:
    return np.full(VENTANA, valor, dtype=np.float32)


def _r(pausa: int = 10, max_s: float = 25.0, umbral: float = 0.5) -> Recortador:
    """Un recortador con la pausa en ventanas, el tope en segundos y el umbral de voz."""
    return Recortador(pausa, int(max_s * SR), umbral)


@pytest.mark.parametrize("pausa_ms, ventanas", [(300, 10), (320, 10), (288, 9), (150, 5), (1000, 32)],
                         ids=["300", "320", "288", "150", "1000"])
def test_la_pausa_pasa_a_ventanas_de_32_ms_redondeando_hacia_arriba(pausa_ms, ventanas):  # I1, M1: 300 ms → 320 ms
    assert ventanas_de_pausa(pausa_ms) == ventanas


def _frases(recortador: Recortador, guion: list[tuple[int, float]]) -> list[np.ndarray]:
    """Alimenta el recortador con `guion` — pares (n.º de ventanas, amplitud) — y devuelve las frases cortadas."""
    salidas = []
    for n, amplitud in guion:
        for _ in range(n):
            frase = recortador.ventana(0.9 if amplitud > 0.05 else 0.1, _ventana(amplitud))
            if frase is not None:
                salidas.append(frase)
    return salidas


@pytest.mark.parametrize("voz, hay_frase", [(7, False), (8, True)], ids=["224ms", "256ms"])  # literales: 256 ms = 8 ventanas
def test_hace_falta_un_cuarto_de_segundo_de_voz_para_que_haya_frase(voz, hay_frase):
    frases = _frases(_r(), [(voz, 0.5), (10, 0.0)])
    assert [f.size for f in frases] == ([8 * VENTANA] if hay_frase else [])


@pytest.mark.parametrize("silencio, corta", [(9, False), (10, True)], ids=["288ms", "320ms"])
def test_la_pausa_de_300_ms_corta_en_la_primera_ventana_que_la_completa(silencio, corta):
    """M1, aproximado: con pausa_ms = 300 el corte cae en 10 ventanas (320 ms); 9 ventanas (288 ms) no bastan."""
    frases = _frases(_r(), [(8, 0.5), (silencio, 0.0)])
    assert len(frases) == int(corta)
    if corta:
        assert frases[0].size == 8 * VENTANA  # hasta la última ventana de voz: el silencio final no entra


def test_la_frase_abarca_los_silencios_cortos_de_en_medio_y_la_pausa_la_cierra():
    frases = _frases(_r(), [(4, 0.5), (3, 0.0), (4, 0.5), (10, 0.0)])
    assert len(frases) == 1 and frases[0].size == 11 * VENTANA and frases[0][4 * VENTANA] == 0.0


def test_un_chasquido_seguido_de_pausa_no_cuenta_y_la_frase_siguiente_empieza_limpia():
    frases = _frases(_r(), [(1, 0.5), (10, 0.0), (8, 0.5), (10, 0.0)])
    assert len(frases) == 1 and frases[0].size == 8 * VENTANA  # solo la frase de verdad: sin el chasquido delante


def test_al_cerrar_la_frase_abierta_cuenta_si_tiene_un_cuarto_de_segundo_de_voz():
    r = _r()
    assert _frases(r, [(7, 0.5)]) == [] and r.cerrar() is None
    r = _r()
    assert _frases(r, [(8, 0.5), (5, 0.0)]) == []  # sin pausa completa no hay corte…
    frase = r.cerrar()
    assert frase.size == 8 * VENTANA and r.cerrar() is None  # …pero al terminar sí, sin el silencio final


def test_treinta_segundos_sin_pausa_se_cortan_en_dos_frases_de_25_y_5():  # criterio 12
    r = _r()
    total = 30 * SR // VENTANA  # 937 ventanas de voz seguidas
    (primera,) = _frases(r, [(total, 0.5)])
    assert primera.size / SR == pytest.approx(25.0, abs=0.05)  # el tope corta en 25 s…
    cola = r.cerrar()
    assert cola.size / SR == pytest.approx(5.0, abs=0.05)  # …lo que queda sigue como frase nueva, hasta el final
    assert primera.size + cola.size == total * VENTANA  # ni una ventana perdida


def test_una_frase_casi_muda_que_llega_al_tope_no_cuenta():
    """Con una pausa tan larga que nunca se completa, un chasquido seguido de 25 s sin voz llega al tope: se corta y se descarta."""
    r = _r(pausa=1000)
    assert _frases(r, [(1, 0.5), (25 * SR // VENTANA, 0.0)]) == []
    assert r.cerrar() is None


# ---------------------------------------------------------------- el hilo `nyx-dictado` (M2, M5, M14), con VAD y stt falsos
class _Stt:
    """stt falso con latencia por audio: el texto de una frase sale de su amplitud (0.5 → «uno»…). Con `puerta`,
    cada transcripción espera a que el test la abra —la lentitud del modelo la decide el test, no el reloj—;
    con `falla`, esa frase lanza."""

    TEXTOS = {0.5: "uno", 0.6: "dos", 0.7: "tres"}

    def __init__(self, caja, puerta=None, falla=None):
        self.caja, self.puerta, self.falla, self.en_stt = caja, puerta, falla, threading.Event()

    def transcribe(self, audio):
        texto = self.TEXTOS.get(round(float(np.abs(audio).max()), 2), "?")  # una ventana a caballo empieza en silencio
        self.caja.eventos.append(("stt", texto, audio.size))
        if self.puerta is not None:
            self.en_stt.set()
            self.puerta.wait(5)
        if texto == self.falla:
            raise RuntimeError(f"fallo en {texto}")
        return texto


class _Caja:
    """Lo que vio el test: lo que llegó al modelo y a la píldora, en orden. `esperar(n)` espera (sin reloj)
    a que haya n publicaciones: el usuario sigue manteniendo la tecla mientras llegan."""

    def __init__(self):
        self.eventos: list[tuple] = []  # lo que llegó al modelo, en orden
        self.publicados: list[str] = []  # lo que llegó a la píldora, en orden
        self._cond = threading.Condition()

    def on_text(self, texto):
        with self._cond:
            self.publicados.append(texto)
            self._cond.notify_all()

    def esperar(self, n: int) -> list[str]:
        with self._cond:
            assert self._cond.wait_for(lambda: len(self.publicados) >= n, timeout=5), f"no llegaron {n} publicaciones"
            return list(self.publicados)


def _vivo(caja: _Caja, stt: _Stt, vad=None, **kw) -> DictadoEnVivo:
    """Un dictado en vivo arrancado, con apply_rules fingido ([frase]) para ver que se aplica por frase."""
    d = DictadoEnVivo(stt, lambda t: f"[{t}]", caja.on_text, vad=vad or _VAD, **kw)
    d.start()
    return d


def _empujar(vivo: DictadoEnVivo, *trozos: np.ndarray) -> int:
    """Trozos de audio → bloques de 30 ms por push(), como el callback de sounddevice. Devuelve cuántos."""
    audio = np.concatenate(trozos)
    n = audio.size // BLOQUE
    for i in range(n):
        vivo.push(audio[i * BLOQUE:(i + 1) * BLOQUE])
    return n


def _terminado(vivo: DictadoEnVivo, plazo=5.0) -> bool:
    assert vivo.esperar(plazo), "el hilo de dictado no terminó"
    assert not [t for t in threading.enumerate() if t.name == "nyx-dictado"], "hilos de dictado vivos tras la prueba"
    return True


def _stts(caja: _Caja) -> list[str]:
    return [e[1] for e in caja.eventos if e[0] == "stt"]


def test_la_primera_frase_llega_a_la_pildora_antes_de_que_empiece_la_segunda(monkeypatch):  # criterio 1
    caja = _Caja()
    vivo = _vivo(caja, _Stt(caja))
    try:
        n = _empujar(vivo, _voz(1.0, 0.5), _silencio(0.4))
        assert caja.esperar(1) == ["[uno]"] and _stts(caja) == ["uno"]  # la pausa cerró la primera frase: en la píldora…
        n += _empujar(vivo, _voz(1.0, 0.6), _silencio(0.4))  # …antes de que la segunda existiera; con sus reemplazos, sola en el modelo
        assert caja.esperar(2) == ["[uno]", "[uno] [dos]"]  # la segunda llega mientras se mantiene la tecla…
        vivo.close()
        assert _terminado(vivo)
        assert vivo.texto == "[uno] [dos]"  # …y al terminar se pega todo
        assert vivo.frases == 2 and vivo.bloques == n and vivo.error is None  # ningún bloque perdido
    finally:
        vivo.cancel()


def test_solo_ruido_ninguna_frase_ninguna_llamada_al_modelo():  # criterio 6
    caja = _Caja()
    vivo = _vivo(caja, _Stt(caja))
    try:
        n = _empujar(vivo, np.full(3 * SR, 0.01, dtype=np.float32))
        vivo.close()
        assert _terminado(vivo)
        assert vivo.bloques == n and vivo.frases == 0 and vivo.texto == "" and caja.eventos == [] and caja.publicados == []
    finally:
        vivo.cancel()


def test_terminar_a_mitad_la_ultima_frase_se_transcribe_y_se_suma_al_texto():  # criterio 2
    caja = _Caja()
    vivo = _vivo(caja, _Stt(caja))
    try:
        _empujar(vivo, _voz(1.0, 0.5), _silencio(0.4), _voz(1.0, 0.6))  # la segunda, sin pausa final
        vivo.close()
        assert _terminado(vivo)
        assert _stts(caja) == ["uno", "dos"] and vivo.texto == "[uno] [dos]"
    finally:
        vivo.cancel()


def test_con_stt_lento_las_siguientes_esperan_su_turno_en_orden_y_el_audio_no_se_pierde():  # criterio 4
    caja, puerta = _Caja(), threading.Event()
    stt = _Stt(caja, puerta=puerta)
    vivo = _vivo(caja, stt)
    try:
        n = _empujar(vivo, _voz(1.0, 0.5), _silencio(0.4))
        assert stt.en_stt.wait(5)  # la primera está en el modelo (lento: la puerta sigue cerrada)…
        n += _empujar(vivo, _voz(1.0, 0.6), _silencio(0.4), _voz(1.0, 0.7), _silencio(0.4))  # …mientras llegan las otras dos
        assert _stts(caja) == ["uno"] and caja.publicados == []  # en orden: nada se le cuela
        puerta.set()  # el modelo acaba
        assert caja.esperar(3) == ["[uno]", "[uno] [dos]", "[uno] [dos] [tres]"]  # las tres, en orden
        vivo.close()
        assert _terminado(vivo)
        assert _stts(caja) == ["uno", "dos", "tres"] and vivo.texto == "[uno] [dos] [tres]"
        assert vivo.bloques == n  # el audio que llegó durante la espera no se perdió
    finally:
        vivo.cancel()


def test_tras_cerrar_nada_llega_a_la_pildora_pero_el_texto_de_la_ultima_frase_queda():  # M4: «transcribiendo» manda
    caja, puerta = _Caja(), threading.Event()
    stt = _Stt(caja, puerta=puerta)
    vivo = _vivo(caja, stt)
    try:
        _empujar(vivo, _voz(1.0, 0.5), _silencio(0.4))
        assert stt.en_stt.wait(5)
        vivo.close()  # se soltó la tecla con la frase en el modelo
        puerta.set()
        assert _terminado(vivo)
        assert vivo.texto == "[uno]" and vivo.frases == 1 and caja.publicados == []
    finally:
        vivo.cancel()


def test_cancelar_durante_una_transcripcion_la_descarta_y_no_publica_nada():  # criterio 3
    caja, puerta = _Caja(), threading.Event()
    stt = _Stt(caja, puerta=puerta)
    vivo = _vivo(caja, stt)
    try:
        _empujar(vivo, _voz(1.0, 0.5), _silencio(0.4))
        assert stt.en_stt.wait(5)
        vivo.cancel()  # la transcripción en curso acaba…
        puerta.set()
        assert _terminado(vivo)  # …el hilo para en limpio, sin hilos vivos
        assert vivo.texto == "" and vivo.frases == 0 and caja.publicados == []
    finally:
        puerta.set()
        vivo.cancel()


def test_una_frase_fallida_se_sigue_con_las_demas_y_queda_el_ultimo_error():  # M10 (a)
    caja = _Caja()
    vivo = _vivo(caja, _Stt(caja, falla="dos"))
    try:
        _empujar(vivo, _voz(1.0, 0.5), _silencio(0.4), _voz(1.0, 0.6), _silencio(0.4), _voz(1.0, 0.7), _silencio(0.4))
        assert caja.esperar(2) == ["[uno]", "[uno] [tres]"]  # la que falló no aparece; las otras sí
        vivo.close()
        assert _terminado(vivo)
        assert vivo.texto == "[uno] [tres]" and vivo.frases == 2 and not vivo.muerto
        assert isinstance(vivo.error, RuntimeError) and str(vivo.error) == "fallo en dos"
    finally:
        vivo.cancel()


# ---------------------------------------------------------------- el log del hilo (M9, M10 a; #49): una línea por frase, sin reloj
import types  # noqa: E402

from test_log_transcripts import _lineas_con_nivel  # noqa: E402  (los helpers del log sin texto, #35)

from nyx import config  # noqa: E402
from nyx.dictado import mensaje_de  # noqa: E402


class _Reloj:
    """El reloj de un hilo, parcheado en `nyx.dictado.time` (o el de app): avanza solo cuando el stt falso
    «trabaja» — la lentitud del modelo la decide el test, no el reloj."""

    def __init__(self, paso: float = 0.0):
        self.t, self.paso = 0.0, paso

    def monotonic(self) -> float:
        return self.t


def _stt_lento(caja, reloj: _Reloj, falla=None, puerta=None):
    class _SttLento(_Stt):
        def transcribe(self, audio):
            reloj.t += reloj.paso  # `paso` segundos en el modelo, diga lo que diga
            return super().transcribe(audio)

    return _SttLento(caja, falla=falla, puerta=puerta)


def test_cada_frase_deja_su_linea_stt_con_su_tiempo_y_el_total_se_acumula_para_el_resumen(monkeypatch):  # M9
    reloj = _Reloj(2.0)
    monkeypatch.setattr(nyx.dictado, "time", types.SimpleNamespace(monotonic=reloj.monotonic))
    caja = _Caja()
    vivo = _vivo(caja, _stt_lento(caja, reloj, falla="dos"))
    try:
        _empujar(vivo, _voz(1.0, 0.5), _silencio(0.4), _voz(1.0, 0.6), _silencio(0.4), _voz(1.0, 0.7), _silencio(0.4))
        assert caja.esperar(2) == ["[uno]", "[uno] [tres]"]
        vivo.close()
        assert _terminado(vivo)
        assert vivo.t_stt == 6.0 and vivo.fallos == 1  # las tres pasaron por el modelo, también la que falló
        lineas = _lineas_con_nivel()
        assert [li for li in lineas if "[stt" in li] == ["INFO [stt 2.00s]"] * 2, lineas  # una por frase transcrita, con su tiempo
        assert "WARN [dictado] frase no transcrita: RuntimeError: fallo en dos" in lineas, lineas  # y la que falló, dicho
    finally:
        vivo.cancel()


def test_la_frase_descartada_por_cancelar_paso_por_el_modelo_deja_su_stt_y_cuenta_en_t_stt(monkeypatch):  # #52 C2
    """Ruling del orquestador: al cancelar durante una transcripción la frase no se publica (criterio 3), pero
    pasó por el modelo: su línea [stt] sale (M9) y su tiempo cuenta en t_stt —el resumen mide lo que trabajó
    el modelo, no lo que se publicó—. Se escriben antes de mirar el candado de la cancelación."""
    reloj = _Reloj(2.0)
    monkeypatch.setattr(nyx.dictado, "time", types.SimpleNamespace(monotonic=reloj.monotonic))
    caja, puerta = _Caja(), threading.Event()
    stt = _stt_lento(caja, reloj, puerta=puerta)  # 2 s por llamada al modelo, con puerta para cancelar a mitad
    vivo = _vivo(caja, stt)
    try:
        _empujar(vivo, _voz(1.0, 0.5), _silencio(0.4))
        assert stt.en_stt.wait(5)
        vivo.cancel()  # la transcripción en curso acaba…
        puerta.set()
        assert _terminado(vivo)
        assert vivo.texto == "" and vivo.frases == 0 and caja.publicados == []  # …y no se publica
        assert vivo.t_stt == 2.0  # pero el modelo trabajó sus 2 s
        lineas = _lineas_con_nivel()
        assert [li for li in lineas if "[stt" in li] == ["INFO [stt 2.00s]"], lineas  # y su línea salió
    finally:
        puerta.set()
        vivo.cancel()


def test_mensaje_de_un_error_del_dictado_esconde_el_texto_en_alcance_aplana_y_recorta(monkeypatch):  # M10 (a), #35
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", False)
    assert mensaje_de(RuntimeError("OOM con «uno»\ny dos"), "uno") == "RuntimeError: OOM con ««…»» y dos"  # oculto y en una línea
    largo = mensaje_de(RuntimeError("y" * 190 + " uno"), "uno")  # a caballo del corte de 200: lo que queda no lleva el texto
    assert len(largo) == 200 and "uno" not in largo
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", True)
    assert mensaje_de(RuntimeError("OOM con «uno»\ny dos"), "uno") == "RuntimeError: OOM con «uno» y dos"  # con transcripts, tal cual


def test_si_el_vad_no_carga_el_hilo_muere_sin_procesar_nada():  # M10 (d): app va al camino de hoy
    caja = _Caja()

    def roto():
        raise OSError("onnxruntime roto")

    vivo = DictadoEnVivo(_Stt(caja), str, caja.on_text, vad=roto)
    vivo.start()
    try:
        _empujar(vivo, _voz(1.0))
        vivo.close()
        assert _terminado(vivo)
        assert vivo.muerto and vivo.bloques == 0 and vivo.frases == 0 and vivo.texto == ""
        assert isinstance(vivo.error, OSError) and caja.eventos == []
    finally:
        vivo.cancel()


def test_treinta_segundos_sin_pausa_dos_frases_de_25_y_5_ambas_transcritas():  # criterio 12
    caja = _Caja()
    vivo = _vivo(caja, _Stt(caja))
    try:
        _empujar(vivo, _voz(30.0))
        vivo.close()
        assert _terminado(vivo)
        tamaños = [e[2] for e in caja.eventos]
        assert len(tamaños) == 2 and tamaños[0] / SR == pytest.approx(25.0, abs=0.05) and tamaños[1] / SR == pytest.approx(5.0, abs=0.05)
        assert vivo.texto == "[uno] [uno]"
    finally:
        vivo.cancel()


def test_el_umbral_de_voz_llega_al_recortador_desde_la_config():  # M15: con el umbral fijo, un falso negativo del VAD perdería la frase
    for umbral, esperado in ((0.5, []), (0.3, ["uno"])):  # un VAD que da 0.4 de probabilidad a la voz
        caja = _Caja()
        vivo = _vivo(caja, _Stt(caja), vad=lambda: _VAD(prob_voz=0.4), umbral=umbral)
        try:
            _empujar(vivo, _voz(1.0, 0.5), _silencio(0.4))
            vivo.close()
            assert _terminado(vivo) and _stts(caja) == esperado
        finally:
            vivo.cancel()


def test_al_vad_se_le_da_contexto_y_siempre_multiplos_de_ventana():
    vad, caja = _VAD(), _Caja()
    vivo = _vivo(caja, _Stt(caja), vad=lambda: vad)
    try:
        _empujar(vivo, _voz(2.0), _silencio(1.0))
        vivo.close()
        assert _terminado(vivo)
        assert not vivo.muerto and vad.llamadas  # ninguna aserción del contrato rompió el hilo
        assert max(vad.llamadas) >= CONTEXTO + 1  # ~1 s de audio ya clasificado delante de lo nuevo
    finally:
        vivo.cancel()


def test_el_hilo_se_llama_nyx_dictado_es_daemon_y_nunca_bloquea_a_quien_empuja():
    vivo = DictadoEnVivo(_Stt(_Caja()), str, lambda t: None, vad=_VAD)
    assert vivo.name == "nyx-dictado" and vivo.daemon
    for _ in range(1000):
        vivo.push(np.zeros(BLOQUE, dtype=np.float32))  # nadie consume: solo encola
    assert vivo._q.qsize() == 1000


def test_nyx_dictado_no_importa_faster_whisper_al_importar():
    """Guarda #34: el VAD real se carga en el hilo, con un import perezoso; el módulo no arrastra faster_whisper."""
    hijo = subprocess.run([sys.executable, "-c", "import sys, nyx.dictado; assert 'faster_whisper' not in sys.modules"],
                          capture_output=True, text=True, timeout=60)
    assert hijo.returncode == 0, hijo.stderr


# ---------------------------------------------------------------- la sección [dictado] de la config (M7, R5)
from nyx.config import tomllib  # noqa: E402

DEFECTO = {"en_vivo": True, "pausa_ms": 300, "max_frase_s": 25, "umbral_vad": 0.5}


def _dictado(tmp_path, monkeypatch, toml: str) -> dict:
    """`toml` como config temporal; la [dictado] que rige tras load() (sus avisos van a stdout: capsys)."""
    p = tmp_path / "nyx" / "config.toml"
    p.parent.mkdir(parents=True)
    p.write_text(toml, encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", p)
    monkeypatch.setattr(config, "CONFIG_DIR", p.parent)
    monkeypatch.setattr(config, "LOG_LEVEL", "info")
    return config.load()["dictado"]


def test_sin_seccion_dictado_rigen_los_defectos_y_no_dependen_del_ejemplo(tmp_path, monkeypatch, capsys):
    assert config.DEFAULTS["dictado"] == DEFECTO
    assert _dictado(tmp_path, monkeypatch, '[stt]\nmodel = "small"\n') == DEFECTO
    assert "[dictado]" not in capsys.readouterr().out  # sin clave no hay aviso: es el estado de toda instalación


def test_la_seccion_dictado_que_devuelve_load_es_un_dict_nuevo_y_no_toca_el_defecto(tmp_path, monkeypatch):
    seccion = _dictado(tmp_path, monkeypatch, "[dictado]\nen_vivo = false\n")
    assert seccion == {**DEFECTO, "en_vivo": False}
    seccion["pausa_ms"] = 1
    assert config.DEFAULTS["dictado"] == DEFECTO  # _merge copia superficialmente: load() devuelve un dict nuevo


@pytest.mark.parametrize("clave, toml, rige, aviso", [
    ("pausa_ms", "149", 300, "150–1000"),
    ("pausa_ms", "1001", 300, "150–1000"),
    ("pausa_ms", '"300"', 300, "150–1000"),
    ("pausa_ms", "true", 300, "150–1000"),  # un bool no es un número
    ("max_frase_s", "0", 25, "1 o más"),
    ("max_frase_s", "0.1", 25, "1 o más"),  # ninguna frase llega a 8 ventanas: «no se ha oído nada» siempre (#52 A7)
    ("max_frase_s", "-5", 25, "1 o más"),
    ("max_frase_s", '"largo"', 25, "1 o más"),
    ("en_vivo", '"false"', True, "true | false"),
    ("en_vivo", "1", True, "true | false"),
    ("max_frase_s", "true", 25, "1 o más"),  # un bool no es un número: True > 0 pasaría sin la guarda
    ("max_frase_s", "inf", 25, "1 o más"),  # tumbaba start() en cada pulsación (OverflowError en int())
    ("max_frase_s", "nan", 25, "1 o más"),
    ("pausa_ms", "inf", 300, "150–1000"),
    ("umbral_vad", "0.0", 0.5, "0.1–0.9"),
    ("umbral_vad", "1.0", 0.5, "0.1–0.9"),
    ("umbral_vad", '"0.5"', 0.5, "0.1–0.9"),
    ("umbral_vad", "true", 0.5, "0.1–0.9"),
], ids=["pausa-baja", "pausa-alta", "pausa-cadena", "pausa-bool", "tope-cero", "tope-decima", "tope-negativo", "tope-cadena",
        "envivo-cadena", "envivo-entero", "tope-bool", "tope-inf", "tope-nan", "pausa-inf",
        "umbral-bajo", "umbral-alto", "umbral-cadena", "umbral-bool"])
def test_un_valor_que_no_vale_rige_el_defecto_con_un_aviso(tmp_path, monkeypatch, capsys, clave, toml, rige, aviso):
    seccion = _dictado(tmp_path, monkeypatch, f"[dictado]\n{clave} = {toml}\n")
    assert seccion[clave] == rige
    [linea] = [linea for linea in capsys.readouterr().out.splitlines() if "[dictado]" in linea]
    valor = tomllib.loads(f"v = {toml}")["v"]
    assert linea.endswith(f"WARN [dictado] {clave} = {valor!r} no vale ({aviso}); rige {str(rige).lower()}")


@pytest.mark.parametrize("clave, toml", [("pausa_ms", "150"), ("pausa_ms", "1000"), ("pausa_ms", "320"),
                                         ("max_frase_s", "1"), ("max_frase_s", "25"), ("max_frase_s", "30.5"), ("en_vivo", "false"),
                                         ("umbral_vad", "0.1"), ("umbral_vad", "0.9"), ("umbral_vad", "0.3")],
                         ids=["pausa-150", "pausa-1000", "pausa-320", "tope-piso", "tope-25", "tope-float", "envivo-false",
                              "umbral-0.1", "umbral-0.9", "umbral-0.3"])
def test_un_valor_valido_rige_tal_cual_y_sin_aviso(tmp_path, monkeypatch, capsys, clave, toml):
    seccion = _dictado(tmp_path, monkeypatch, f"[dictado]\n{clave} = {toml}\n")
    assert seccion[clave] == tomllib.loads(f"v = {toml}")["v"] and "[dictado]" not in capsys.readouterr().out


def test_dictado_que_no_es_una_tabla_rige_los_defectos_y_lo_dice(tmp_path, monkeypatch, capsys):
    seccion = _dictado(tmp_path, monkeypatch, 'dictado = "vivo"\n')
    assert seccion == DEFECTO
    assert "WARN [dictado] no es una tabla" in capsys.readouterr().out
