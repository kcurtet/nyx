"""Whisper (faster-whisper) con vocabulario técnico en el prompt."""
from __future__ import annotations

import gc
import threading
import time
from collections.abc import Callable

import numpy as np

from .audio import SR
from .config import log

# Cómo retoma una transcripción larga tras ceder el turno a un dictado (segments()).
# "resume": el mismo generador, que quedó suspendido en su `yield`. Por qué es viable (vale para
# toda retoma de un generador, también tras un cambio de modelo): el estado de una
# transcripción de faster-whisper (seek, prompt, tokens previos) vive en las locales del generador
# y entre dos `yield` no hay ninguna llamada a CTranslate2 en curso — retomarlo es seguir una
# pausa, no repetir nada. "redecode": generador nuevo desde el final del último segmento, con el
# texto producido como contexto (lo que hace transcribe_long entre bloques). NO da lo mismo: al
# volver a decodificar el resto, desde ahí la segmentación es distinta y algún fraseo puede
# cambiar. Existe solo como respaldo, por si reanudar el generador dejara de ser viable.
YIELD_STRATEGY = "resume"
_YIELD_STRATEGIES = ("resume", "redecode")
# Caracteres de contexto —el final del texto producido— que se le dan al modelo al empezar por medio:
# tramo re-decodificado en segments() o bloque siguiente en transcribe_long().
CONTEXT_CHARS = 200


def cuda_available() -> bool:
    try:
        import ctranslate2

        return ctranslate2.get_cuda_device_count() > 0
    except Exception:  # noqa: BLE001
        return False


class Transcriber:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.model = None
        self.device = None
        self.ready = threading.Event()
        self.error: Exception | None = None
        self.lock = threading.Lock()  # dictado, transcripciones, load y unload comparten el modelo
        self._priority = 0  # dictados esperando el modelo: las transcripciones largas ceden el turno
        self._prio_lock = threading.Lock()
        self.on_loaded: Callable[[], None] | None = None  # avisa de toda recarga exitosa (spec 006 D4b)
        self._loading = threading.Lock()  # guard atómico (acquire no bloqueante): una sola carga en marcha

    def _load(self, device: str):
        from faster_whisper import WhisperModel

        ct = self.cfg["compute_type"]
        if ct == "auto":
            ct = "float16" if device == "cuda" else "int8"
        model = WhisperModel(self.cfg["model"], device=device, compute_type=ct)
        # calentamiento: la primera inferencia carga cuBLAS/cuDNN y compila kernels
        list(model.transcribe(np.zeros(16000, dtype=np.float32), language=self.cfg["language"])[0])
        self.model, self.device = model, device
        log(f"[stt] modelo {self.cfg['model']} listo en {device} ({ct})")

    def load(self):
        """Carga el modelo con la llave TOMADA DURANTE TODA la carga: serializa con unload()
        (un toggle a GPU libre espera a que acabe y luego descarga; nunca queda modelo con el
        modo libre) y con la inferencia. Guard ATÓMICO: `acquire(blocking=False)` es
        check-and-set de una pieza (el patrón is_set()+set() dejaba pasar N hilos a la vez);
        early-return si el modelo ya está o si alguien ya está cargando."""
        if self.model is not None:
            return
        if not self._loading.acquire(blocking=False):  # alguien ya carga: return inmediato
            return
        self.ready.clear()  # carga nueva en marcha: el veredicto anterior (éxito o fallo) caduca
        try:
            want = self.cfg["device"]
            device = ("cuda" if cuda_available() else "cpu") if want == "auto" else want
            try:
                with self.lock:
                    try:
                        self._load(device)
                    except Exception as e:  # noqa: BLE001
                        if device != "cuda" or want == "cuda":
                            raise
                        log(f"[stt] CUDA falló ({e}); uso CPU. Instala el extra [cuda] para usar la GPU.", level="warn")
                        self._load("cpu")
                    self.error = None  # una carga con éxito borra el error de la anterior
                if self.on_loaded:
                    self.on_loaded()
            except Exception as e:  # noqa: BLE001
                self.error = e
                raise
            finally:
                self.ready.set()
        finally:
            self._loading.release()

    def unload(self):
        """Modo GPU libre: suelta el modelo de memoria. Bajo llave (recheck TOCTOU): espera a que
        acaben cargas e inferencias en curso; idempotente. El servicio y la config siguen vivos."""
        with self.lock:
            if self.model is None:
                return
            self.model = None
            self.device = None
            self.error = None
            self.ready.clear()
        gc.collect()
        log(f"[stt] modelo {self.cfg['model']} descargado (GPU libre)")

    def load_async(self):
        """Carga en un hilo daemon, sin bloquear a quien la pide (dictado que empieza, salir
        del modo GPU libre). El fallo se traga a propósito: queda en self.error y ready se
        pone igual — los que esperan en ready ven el veredicto, no un traceback suelto."""
        def go():
            try:
                self.load()
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=go, daemon=True).start()

    def _ensure_loaded(self):
        """Espera al modelo; si falta y nadie está cargando (modo GPU libre), lo recarga solo.
        Self-healing de spec 006 D2: nadie se queda colgado en ready.wait() sin carga en marcha."""
        while self.model is None and self.error is None:
            if not self._loading.locked():
                self.load_async()
            self.ready.wait()
        if self.model is None:
            raise RuntimeError(f"modelo no disponible: {self.error}")

    def prompt(self) -> str:
        vocab = self.cfg.get("vocabulary") or []
        if not vocab:
            return ""
        # Un texto "estilo programador hispano" condiciona mejor que una lista suelta.
        return "Notas de desarrollo, mezclando español e inglés técnico: " + ", ".join(vocab) + "."

    @property
    def dictation_waiting(self) -> bool:
        return self._priority > 0

    def segments(self, audio: np.ndarray, context: str = ""):
        """Audio largo (ficheros, sesiones): segmentos con tiempos y contexto entre ellos.
        `context`: final del bloque anterior, para no perder el hilo entre bloques.

        Cede el turno al dictado en cada segmento: el generador avanza bajo la llave UN segmento
        cada vez y la llave se suelta entre segmento y segmento; si hay un dictado esperando
        (dictation_waiting) se espera a que no quede nadie y se retoma el mismo generador (o uno
        nuevo desde el final del último segmento, según YIELD_STRATEGY; por qué se puede retomar
        el generador y qué cambia con redecode: el comentario de la constante). Es el único
        mecanismo de cesión: transcribe_long no sondea entre bloques. Sin dictados, el ciclo de
        soltar y retomar la llave no cuesta ninguna llamada más al modelo.

        Recheck del modelo DENTRO de la llave: un unload() que gane la llave en el hueco tras
        _ensure_loaded() se reintenta (bucle) SIN la llave tomada — nunca None.transcribe. Y si el
        modelo ya no es el mismo objeto (se descargó y recargó mientras la llave estaba suelta), el
        generador en marcha cuelga de un modelo descargado: se descarta y se re-decodifica como en
        "redecode" (el comentario de la constante); los tiempos del tramo nuevo vuelven al sistema
        del audio recibido."""
        if YIELD_STRATEGY not in _YIELD_STRATEGIES:
            raise ValueError(f"YIELD_STRATEGY desconocida: {YIELD_STRATEGY!r}; esperado una de {_YIELD_STRATEGIES}")
        prompt = " ".join(p for p in (self.prompt(), context.strip()) if p)
        model = gen = None  # el modelo dueño del generador en marcha y el iterador de sus segmentos
        segs = []
        base = 0.0  # dónde empieza, dentro del audio recibido, el audio que le llegó al generador
        redecodificado = False  # el generador en marcha arrancó por medio: sus tiempos son del tramo
        # contexto si hay que re-decodificar: TODO lo producido, crudo —no lo que deja transcribe_audio
        # (alucinaciones fuera, fix aplicado), que es el contexto entre bloques—
        last_text = ""
        while True:
            self._ensure_loaded()
            with self.lock:
                if self.model is None:  # unload() ganó la llave en el hueco: salir y reintentar
                    continue  # (nunca _ensure_loaded() con la llave tomada: su load() la necesita)
                if gen is None or self.model is not model:
                    model = self.model
                    if segs:  # re-decodificación: desde el final del último segmento, con su texto como contexto
                        base = segs[-1].end
                        redecodificado = True
                        chunk = audio[int(base * SR):]
                        prompt = " ".join(p for p in (self.prompt(), last_text) if p)
                    else:
                        base, chunk = 0.0, audio
                    nuevo, _ = self.model.transcribe(
                        chunk,
                        language=self.cfg["language"],
                        beam_size=self.cfg["beam_size"],
                        initial_prompt=prompt or None,
                        vad_filter=True,
                        condition_on_previous_text=True,  # coherencia en textos largos
                    )
                    gen = iter(nuevo)
                try:
                    s = next(gen)
                except StopIteration:
                    return segs
                if redecodificado:  # los tiempos del tramo vuelven al sistema del audio recibido
                    s.start, s.end = s.start + base, s.end + base
                segs.append(s)
                last_text = (last_text + s.text)[-CONTEXT_CHARS:]
            if self.dictation_waiting:  # tu dictado primero: esperar a que no quede nadie
                while self.dictation_waiting:
                    time.sleep(0.01)
                if YIELD_STRATEGY == "redecode":
                    gen = None  # tras ceder de verdad: generador nuevo en la próxima vuelta

    def transcribe(self, audio: np.ndarray) -> str:
        """Recheck del modelo DENTRO de la llave (igual que segments): un unload() que gane la
        llave en el hueco tras _ensure_loaded() se reintenta en bucle SIN la llave tomada."""
        while True:
            self._ensure_loaded()
            with self._prio_lock:
                self._priority += 1  # el dictado pasa delante de los bloques de transcripciones largas
            try:
                with self.lock:
                    if self.model is None:  # unload() ganó la llave en el hueco: salir y reintentar
                        continue  # (el continue suelta la llave ANTES de volver a _ensure_loaded)
                    segs, _ = self.model.transcribe(
                        audio,
                        language=self.cfg["language"],
                        beam_size=self.cfg["beam_size"],
                        initial_prompt=self.prompt() or None,
                        vad_filter=True,
                        condition_on_previous_text=False,
                    )
                    return " ".join(s.text.strip() for s in segs).strip()
            finally:
                with self._prio_lock:
                    self._priority -= 1
