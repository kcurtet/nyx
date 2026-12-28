"""Dictado en vivo (spec #41): un hilo por dictado que recorta frases por VAD y las transcribe mientras se habla.

El `Recorder` entrega cada bloque de 30 ms a `DictadoEnVivo.push()` (solo encola: lo llama el hilo de
sounddevice). Este hilo (`nyx-dictado`) consume la cola, corre el VAD por ventanas de 32 ms, corta las
frases (≥ 256 ms de voz + ≥ `pausa_ms` sin voz; tope `max_frase_s`), las pasa a `stt.transcribe` en orden,
les aplica los `[replacements]` y publica el texto acumulado por un callback. Las órdenes, el fix y el
pegado se hacen UNA vez al terminar, sobre el texto completo (app.py). Todo trabaja en muestras y
ventanas, nunca con el reloj: los tests avanzan audio (M14). El log (M9): cada frase transcrita deja
`[stt X.XXs]` (con su texto solo si `[log] transcripts = true`) y cada fracaso un aviso sin texto; app.py
resume al terminar con `frases`, `fallos` y `t_stt`."""
from __future__ import annotations

import math
import queue
import threading
import time

import numpy as np

from . import config
from .audio import SR

VENTANA = 512  # muestras por ventana del VAD (32 ms a 16 kHz): la unidad de todo el recorte
MS_VENTANA = 32
MIN_VOZ = 8  # ventanas de voz (256 ms) por debajo de las cuales no hay frase: tos, chasquidos (M1)
CONTEXTO = 32  # ventanas (~1 s) de audio ya clasificado que preceden a cada llamada al VAD (reinicia su estado)
# Cuánto espera app._process() a este hilo antes de darlo por colgado. En condiciones normales el hilo termina en
# milisegundos; el plazo solo manda si se atasca en el modelo (alucinación en bucle, frase larguísima). No puede ser
# de pocos segundos: en CPU una frase de 4 s tarda ~9 s con large-v3-turbo (medido en la máquina de Kevin, bench del
# 2026-12-27). 60 s cubre con holgura y no deja a nadie 5 minutos con `busy` puesto sin poder dictar (#53; antes 300).
ESPERA_S = 60.0


def ventanas_de_pausa(pausa_ms: int) -> int:
    """La pausa en ventanas de 32 ms, hacia arriba: el corte cae en la primera ventana que la completa
    (300 ms → 10 ventanas → 320 ms; M1: aproximado)."""
    return max(1, math.ceil(pausa_ms / MS_VENTANA))


def _vad_real():
    """El VAD de faster-whisper, cargado donde se le llama —el hilo en vivo, nunca start()— con un
    import perezoso (guarda #34: el CLI ligero no paga faster_whisper)."""
    from faster_whisper.vad import get_vad_model

    return get_vad_model()


def texto_de(e: BaseException, *textos: str) -> str:
    """El mensaje de `e` para una línea: str(e), nunca repr(e) —repr escapa `\\` y `'` (un dictado «contrabarra»
    o con comillas) y ocultar() dejaba de encontrar la frase (ronda de arreglo de #35, I1)—, con el texto en
    alcance oculto (spec 031, M2: `[log] transcripts = false`) y en una sola línea."""
    return config.ocultar(str(e), *textos).replace("\n", " ")


def mensaje_de(e: BaseException, *textos: str, corte: int | None = 200) -> str:
    """El error para una línea del log: `Tipo: mensaje` (el de `texto_de`), a lo sumo `corte` caracteres;
    con None, entero (la línea [error] de app, que no se corta)."""
    mensaje = f"{type(e).__name__}: {texto_de(e, *textos)}"
    return mensaje if corte is None else mensaje[:corte]


def linea_stt(dt: float, texto: str) -> str:
    """La línea de tiempos de una transcripción (M9): `[stt X.XXs]`, con el texto solo si `[log] transcripts
    = true` (spec 031, M2). La escribe el hilo por frase y app por el audio entero del camino de hoy."""
    return f"[stt {dt:.2f}s]" + (f" {texto!r}" if config.LOG_TRANSCRIPTS else "")


def plural(n: int, palabra: str) -> str:
    """«1 frase», «2 frases», «3 intentos»: el número con su palabra, en plural salvo uno."""
    return f"{n} {palabra}{'s' if n != 1 else ''}"


class Recortador:
    """Corta frases ventana a ventana (M1, M6). Se le entrega una ventana cada vez —su probabilidad de voz
    y su audio— y devuelve el audio de una frase cuando se cierra, o None. Hay frase tras ≥ 256 ms de voz
    (MIN_VOZ ventanas, seguidas o no: los silencios cortos de en medio quedan dentro) cuando siguen
    `pausa_ventanas` ventanas sin voz; una que no llega a 256 ms se descarta (y la siguiente empieza limpia). El
    audio de la frase va de su primera ventana de voz a la última: el silencio final no entra. Una frase
    que alcanza `max_muestras` se corta ahí y lo que sigue arranca como frase nueva. `umbral` es la
    probabilidad a partir de la cual una ventana es voz ([dictado] umbral_vad): viene de la config."""

    def __init__(self, pausa_ventanas: int, max_muestras: int, umbral: float):
        self.pausa_ventanas, self.max_muestras, self.umbral = pausa_ventanas, max_muestras, umbral
        self._abierta = False
        self._voz = 0  # ventanas de voz de la frase abierta
        self._tras_voz = 0  # ventanas sin voz desde la última con voz
        self._audio: list[np.ndarray] = []

    def ventana(self, prob: float, muestras: np.ndarray) -> np.ndarray | None:
        if not self._abierta:
            if prob < self.umbral:
                return None  # silencio entre frases
            self._abierta, self._voz, self._tras_voz, self._audio = True, 0, 0, []
        self._audio.append(muestras)
        if prob >= self.umbral:
            self._voz, self._tras_voz = self._voz + 1, 0
        else:
            self._tras_voz += 1
        if len(self._audio) * VENTANA >= self.max_muestras:
            return self._cerrar()
        if self._tras_voz >= self.pausa_ventanas:
            return self._cerrar()
        return None

    def cerrar(self) -> np.ndarray | None:
        """Al terminar la grabación: la frase abierta si cuenta (≥ 256 ms de voz), sin el silencio final."""
        return self._cerrar() if self._abierta else None

    def _cerrar(self) -> np.ndarray | None:
        voz, audio, tras = self._voz, self._audio, self._tras_voz
        self._abierta, self._voz, self._tras_voz, self._audio = False, 0, 0, []
        if voz < MIN_VOZ:
            return None  # no había frase, o fue una tos
        return np.concatenate(audio[:len(audio) - tras])  # hasta la última ventana de voz


class DictadoEnVivo(threading.Thread):
    """Un hilo de dictado en vivo por dictado (M2). `stt.transcribe` y `apply_rules` (post.apply_rules)
    por frase; `on_text(texto)` recibe el texto acumulado tras cada frase transcrita. `vad` es un fabricante
    sin argumentos que devuelve el modelo (el real se carga aquí, en el hilo). Al terminar, app.py lee sus
    contadores para el resumen y los avisos (M9, M10): `bloques`, los consumidos (0 → app va al camino de
    hoy); `frases`, las transcritas; `fallos`, las que lanzaron (cada una deja su aviso y se sigue con las
    demás); `t_stt`, los segundos pasados en el modelo; `error`, el último error de una frase; `muerto`, si
    el hilo murió él mismo (VAD, onnxruntime…). `close()`: fin de la grabación —procesa lo pendiente, la
    última frase incluida, y ya no publica—. `cancel()`: se descarta todo, también lo que esté en el modelo;
    ninguna de las dos espera al hilo de la tecla: espera `esperar()`, a la que llama app con el plazo de
    ESPERA_S."""

    def __init__(self, stt, apply_rules, on_text, pausa_ms: int = 300, max_frase_s: float = 25,
                 vad=None, umbral: float = 0.5, sr: int = SR):
        """Los defectos son los de `[dictado]` en la config; `umbral` es `[dictado] umbral_vad` (spec #41, M15)."""
        super().__init__(name="nyx-dictado", daemon=True)
        self.stt, self.apply_rules, self.on_text = stt, apply_rules, on_text
        self._cargar_vad = vad or _vad_real
        self._recortador = Recortador(ventanas_de_pausa(pausa_ms), int(max_frase_s * sr), umbral)
        self._q: queue.Queue = queue.Queue()
        self._parar = threading.Event()  # cancelar: lo que quede, incluido lo en vuelo, se descarta
        self._cerrado = threading.Event()  # fin de la grabación: se procesa lo pendiente y no se publica más
        self._candado = threading.Lock()  # publicar ↔ cerrar/cancelar: nada llega a la píldora después
        self.bloques = 0
        self.frases = 0
        self.fallos = 0
        self.t_stt = 0.0
        self.error: Exception | None = None
        self.muerto = False
        self.texto = ""

    def push(self, bloque: np.ndarray) -> None:
        """El callback de sounddevice: solo encola, nunca bloquea."""
        self._q.put(bloque)

    def close(self) -> None:
        with self._candado:
            self._cerrado.set()
        self._q.put(None)

    def cancel(self) -> None:
        with self._candado:
            self._parar.set()
        self._q.put(None)

    def esperar(self, plazo: float | None = None) -> bool:
        """Espera a que el hilo termine (la cola entera, la última frase incluida), como mucho `plazo`
        segundos (ESPERA_S por defecto). False si venció el plazo."""
        self.join(ESPERA_S if plazo is None else plazo)
        return not self.is_alive()

    def run(self):
        try:
            self._consumir(self._cargar_vad())
        except Exception as e:  # noqa: BLE001  (VAD, onnxruntime…: app decide con muerto/error)
            self.error, self.muerto = e, True

    def _consumir(self, vad) -> None:
        rec = self._recortador
        buf = np.zeros(0, dtype=np.float32)  # lo recibido que aún no completa una ventana
        ctx = np.zeros(0, dtype=np.float32)  # lo ya clasificado que se le da de contexto al VAD
        while True:
            bloque = self._q.get()
            if self._parar.is_set():
                return
            if bloque is None:
                break
            self.bloques += 1
            buf = np.concatenate([buf, bloque])
            n = buf.size // VENTANA
            if not n:
                continue
            nuevo, buf = buf[:n * VENTANA], buf[n * VENTANA:]
            # El VAD real pide múltiplos de 512 y reinicia su estado en cada llamada: ~1 s de contexto
            # delante de lo nuevo, y solo sus últimas n probabilidades son de estas ventanas.
            probs = vad(np.concatenate([ctx, nuevo]))[-n:]
            ctx = np.concatenate([ctx, nuevo])[-CONTEXTO * VENTANA:]
            for i, prob in enumerate(probs):
                frase = rec.ventana(float(prob), nuevo[i * VENTANA:(i + 1) * VENTANA])
                if frase is not None:
                    self._transcribir(frase)
                    if self._parar.is_set():
                        return
        frase = rec.cerrar()  # la última, aunque no hubiera pausa (M3)
        if frase is not None:
            self._transcribir(frase)

    def _transcribir(self, frase: np.ndarray) -> None:
        t0 = time.monotonic()
        try:
            texto = self.apply_rules(self.stt.transcribe(frase)).strip()
        except Exception as e:  # noqa: BLE001  (una frase falla: se sigue con las demás, M10 a)
            self.t_stt += time.monotonic() - t0  # también cuenta: el modelo trabajó lo mismo
            self.fallos += 1
            self.error = e
            # Con [log] transcripts = false el texto en alcance queda oculto; el de esta frase no se conoce (M9, M10 a)
            config.log(f"[dictado] frase no transcrita: {mensaje_de(e, self.texto)}", level="warn")
            return
        dt = time.monotonic() - t0
        self.t_stt += dt
        config.log(linea_stt(dt, texto))  # M9
        with self._candado:
            if self._parar.is_set():
                return  # cancelaron mientras transcribía: se descarta
            if texto:
                self.texto = f"{self.texto} {texto}" if self.texto else texto
            self.frases += 1
            if not self._cerrado.is_set():
                self.on_text(self.texto)
