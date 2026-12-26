"""Texto → voz con phonon (ptts): normalizador para texto técnico + lexicón + streaming.

El normalizador prepara texto pensado para leerse, no para verse:
  - bloques de código  → "Bloque de código en python."
  - `código en línea`  → su contenido
  - [enlace](url)      → el texto del enlace;  https://github.com/x → "un enlace a github.com"
  - /ruta/larga/a/fichero.py → "fichero.py"
  - Markdown (#, **, -, tablas) y emojis → fuera
El lexicón reescribe los términos como suenan ("kubectl" → "kiub ci ti el").
La voz se carga BAJO DEMANDA (spec 010): nada al arrancar; la primera petición espera con
«cargando voz…» y las siguientes la usan; `Speaker.state` cuenta en qué está.
"""
from __future__ import annotations

import gc
import re
import threading
import time
import unicodedata

import numpy as np

from .config import log

# --------------------------------------------------------------- normalizar
_CODE_BLOCK = re.compile(r"```[ \t]*([\w+#.-]*)[^\n]*\n.*?(?:```|\Z)", re.S)
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_MD_LINK = re.compile(r"\[([^\]]+)\]\((?:[^)]+)\)")
_URL = re.compile(r"\bhttps?://(?:www\.)?([^/\s)]+)[^\s)]*")
# rutas: empiezan por / ~/ ./ ../ o tienen 2+ barras (así "CI/CD" o "y/o" no cuentan)
_PATH = re.compile(r"(?<![\w/])(?:~|\.{1,2})?/(?:[\w.@+-]+/)*([\w.@+-]+)|(?<![\w/])(?:[\w.@+-]+/){2,}([\w.@+-]+)")
_TABLE_LINE = re.compile(r"^\s*\|.*\|\s*$|^\s*\|?\s*:?-{3,}:?\s*\|")
# Duraciones de agentes/CLIs: "5m 48s", "2s", "1h30m", "250ms" (en contexto técnico m = minutos)
_DURATION = re.compile(r"(?<![\w.])(\d+(?:[.,]\d+)?)\s?(ms|h|min|m|s)(?![\w/])")
_UNITS = {"ms": ("milisegundo", "milisegundos"), "h": ("hora", "horas"), "min": ("minuto", "minutos"),
          "m": ("minuto", "minutos"), "s": ("segundo", "segundos")}


def _duration(m: re.Match) -> str:
    n, unit = m.group(1), m.group(2)
    one, many = _UNITS[unit]
    return f"{n} {one if n == '1' else many}"


_PANE_ID = re.compile(r"(?<![\w/])w\w+:[ptw]\w+(?![\w/])")
_INLINE_TABLE = re.compile(r"\|(?:[^|\n]*\|){2,}")
_BOX = re.compile(r"[\u2500-\u259f]+")
_RULE = re.compile(r"(?<!\w)[-=_*~]{3,}(?!\w)")


def _strip_emoji(s: str) -> str:
    return "".join(c for c in s if unicodedata.category(c) not in ("So", "Cs") and c not in "️‍")


def normalize(text: str) -> str:
    text = _CODE_BLOCK.sub(lambda m: f"\nBloque de código{' en ' + m.group(1) if m.group(1) else ''}.\n", text)
    lines, in_table = [], False
    for line in text.splitlines():
        if _TABLE_LINE.match(line):
            if not in_table:
                lines.append("Hay una tabla.")
            in_table = True
            continue
        in_table = False
        line = re.sub(r"^\s{0,3}#{1,6}\s+", "", line)  # títulos
        line = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", line)  # viñetas
        line = re.sub(r"^\s*>\s?", "", line)  # citas
        lines.append(line)
    text = "\n".join(lines)
    # Tablas aplanadas en una línea ("| a | b | |---|---| | 1 | 2 |"): fuera entera
    text = _INLINE_TABLE.sub(" Hay una tabla. ", text)
    text = _BOX.sub(" ", text)  # caracteres de dibujo de cajas (│ ─ ┼ █…)
    text = _RULE.sub(" ", text)  # ---, ===, ***, ___
    text = text.replace("|", " ")
    text = _MD_LINK.sub(r"\1", text)
    text = _URL.sub(lambda m: f"un enlace a {m.group(1)}", text)
    text = _INLINE_CODE.sub(r"\1", text)
    text = _PATH.sub(lambda m: m.group(1) or m.group(2), text)
    text = re.sub(r"(\*\*|__|\*|_|~~)(?=\S)(.+?)(?<=\S)\1", r"\2", text)  # negrita/cursiva
    text = _PANE_ID.sub("", text)  # ids de herdr (w23:p1) no aportan nada al oído
    text = re.sub(r"\(\s*[,;:]\s*", "(", text)  # "(w1D:p1, idle)" → "(idle)"
    text = re.sub(r"\(\s*\)", "", text)  # paréntesis que se quedan vacíos
    text = re.sub(r"(\d)(h|m|min)(\d)", r"\1\2 \3", text)  # "1h30m" → "1h 30m"
    text = _DURATION.sub(_duration, text)
    text = text.replace("->", " a ").replace("→", " a ").replace("&", " y ")
    text = _strip_emoji(text)
    text = re.sub(r"[ \t]+", " ", text)
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


class Lexicon:
    def __init__(self, entries: dict[str, str]):
        self.rules = [
            (re.compile(r"(?<!\w)" + re.escape(k) + r"(?!\w)", re.IGNORECASE), v)
            for k, v in sorted(entries.items(), key=lambda kv: -len(kv[0]))
        ]

    def __call__(self, text: str) -> str:
        for rx, rep in self.rules:
            # "El CI/CD" → "La integración…": conserva la mayúscula inicial
            # (solo si es "Título", no una SIGLA: "YAML" → "yámal")
            text = rx.sub(
                lambda m, r=rep: r[:1].upper() + r[1:]
                if m.group(0)[:1].isupper() and not m.group(0).isupper() else r,
                text,
            )
        return text


def sentences(text: str, max_len: int = 220) -> list[str]:
    """Trocea en frases (y agrupa las muy cortas) para empezar a hablar cuanto antes."""
    parts = [p.strip() for p in re.split(r"(?<=[.!?…:;])\s+|\n+", text) if p.strip()]
    out: list[str] = []
    for p in parts:
        while len(p) > max_len:  # frase enorme: cortar por comas o espacios
            cut = p.rfind(",", 0, max_len)
            cut = cut if cut > 40 else p.rfind(" ", 0, max_len)
            cut = cut if cut > 0 else max_len
            out.append(p[: cut + 1].strip())
            p = p[cut + 1:].strip()
        if out and len(out[-1]) + len(p) < 60:
            out[-1] = f"{out[-1]} {p}"
        elif p:
            out.append(p)
    return out


BRIEF_TAIL = "El resto lo tienes en el panel."


def prepare(text: str, lexicon: Lexicon, max_chars: int = 4000, max_spoken: int | None = None) -> list[str]:
    """Texto → frases listas para leer. `max_spoken`: modo breve, recorta por frases ya limpias."""
    text = text[:max_chars]
    # El lexicón va antes que el normalizador de rutas: "CI/CD" no debe leerse como ruta.
    parts = sentences(normalize(lexicon(text)))
    if max_spoken is None:
        return parts
    out, total = [], 0
    for p in parts:
        if out and total + len(p) > max_spoken:
            out.append(BRIEF_TAIL)
            break
        out.append(p)
        total += len(p)
    return out


# ---------------------------------------------------------------- hablar
# Estado de la voz (spec 010, criterio 8): se carga BAJO DEMANDA, no en el arranque.
NO_PEDIDA = "no_pedida"  # sin cargar y nadie la ha pedido todavía (arranque, o tras «Liberar GPU»)
CARGANDO = "cargando"  # un intento de carga en marcha (en segundo plano, o al que una petición espera)
LISTA = "lista"  # phonon en memoria
FALLIDA = "fallida"  # el último intento falló (o no terminó a tiempo); la siguiente petición reintenta
DESACTIVADA = "desactivada"  # [tts] enabled = false: solo en el status (no hay Speaker)
ESTADOS_VOZ = (DESACTIVADA, NO_PEDIDA, CARGANDO, LISTA, FALLIDA)
TOPE_CARGA_S = 30.0  # una construcción de phonon que tarda más se da por colgada (la real: 4-9 s)


class Speaker:
    """La voz del servicio: phonon se construye la primera vez que hace falta y esa petición
    espera (say); las siguientes la usan. `state` es lo que publica el status. Ninguna espera es
    eterna —ni la de quien provoca la carga ni la de quien la encuentra en marcha—: pasada
    `tope_carga` (TOPE_CARGA_S) la petición renuncia y la voz pasa a «fallida»."""

    def __init__(self, cfg: dict, tope_carga: float = TOPE_CARGA_S):
        self.cfg = cfg
        self.lexicon = Lexicon(cfg.get("lexicon") or {})
        self.tts = None
        self.level = 0.0
        self._stop = threading.Event()
        self._cv = threading.Condition()  # guarda state, _cargando, _gen y _fin; reparte el veredicto
        self._state = NO_PEDIDA
        self._gen = 0  # id del intento VÁLIDO; unload() y el tope lo adelantan y el intento viejo se descarta
        self._cargando: int | None = None  # id del intento en construcción (None si no hay)
        self._fin = 0.0  # monotónico en el que el intento en curso se da por colgado
        self._tope = tope_carga
        self._lock = threading.Lock()  # say() ↔ unload(): nadie empieza a leer sobre una voz que se suelta (unload lo toma antes que _cv)
        self._thread: threading.Thread | None = None
        self._stream = None

    @property
    def state(self) -> str:
        """NO_PEDIDA | CARGANDO | LISTA | FALLIDA (DESACTIVADA lo pone el status del servicio)."""
        with self._cv:
            return self._state

    def _en_curso(self) -> bool:
        """(bajo _cv) Hay un intento de carga VÁLIDO en marcha: el que esperan las peticiones."""
        return self._cargando is not None and self._cargando == self._gen

    def load(self) -> bool:
        """Deja la voz lista y espera el veredicto (True: lista). La construcción corre SIEMPRE en
        un hilo aparte: quien provoca la carga y quien la encuentra en marcha esperan por el mismo
        camino. Guard atómico bajo la condición: una sola construcción. Si el último intento falló,
        reintenta. Un fallo no lanza: queda logueado, el estado pasa a FALLIDA y say() devuelve
        False. Y ninguna espera es eterna: si el intento en curso no termina en `tope_carga`
        segundos, la petición renuncia (log), el estado pasa a FALLIDA y un reintento abre otro
        intento — el colgado, si termina tarde, se descarta."""
        with self._cv:
            self._asegurar_intento()
            return self._esperar_veredicto()

    def _asegurar_intento(self) -> None:
        """(bajo _cv) Si hace falta la voz y no hay un intento válido en marcha, abre uno: un hilo
        daemon construye phonon; el intento lleva su plazo (_fin)."""
        if self._state == LISTA or self._en_curso():
            return
        self._gen += 1
        self._cargando, self._fin, self._state = self._gen, time.monotonic() + self._tope, CARGANDO
        threading.Thread(target=self._intentar, args=(self._gen,), daemon=True, name="nyx-voz-carga").start()
        self._cv.notify_all()

    def _intentar(self, intento: int) -> None:
        """El hilo de carga: construye phonon y publica el veredicto si el intento sigue siendo
        válido (si unload() o el tope lo adelantaron, _cerrar_intento lo descarta)."""
        try:
            tts = self._construir()
        except BaseException:
            with self._cv:
                self._cerrar_intento(intento, None)
            raise
        with self._cv:
            self._cerrar_intento(intento, tts)

    def _esperar_veredicto(self) -> bool:
        """(bajo _cv) Espera el intento válido en curso, como mucho hasta su plazo. True si la voz
        quedó lista; False si falló, si venció el plazo (la petición renuncia y lo deja dicho) o si
        la descargaron mientras esperaba."""
        while self._en_curso():
            restante = self._fin - time.monotonic()
            if restante <= 0:
                self._gen += 1  # ese intento deja de ser válido: nadie lo espera, su resultado se descarta
                self._state = FALLIDA
                self._cv.notify_all()
                log(f"[tts] la voz no ha terminado de cargar en {self._tope:g} s; lo dejo (un reintento "
                    "abrirá otro intento)", level="error")
                return False
            self._cv.wait(restante)
        return self._state == LISTA

    def _cerrar_intento(self, intento: int, tts) -> bool:
        """(bajo _cv) Publica el veredicto de un intento si sigue siendo el válido; si unload() o el
        tope adelantaron la generación, lo construido se descarta y no toca nada más."""
        if self._cargando == intento:
            self._cargando = None
        if intento != self._gen:
            log("[tts] phonon descartado (GPU libre o carga abandonada durante la carga)")
            exito = False
        elif tts is None:
            self._state = FALLIDA
            exito = False
        else:
            self.tts, self._state = tts, LISTA
            log(f"[tts] phonon listo · voz {self.cfg['voice']}")
            exito = True
        self._cv.notify_all()
        return exito

    def _construir(self):
        try:
            from ptts import TTS

            tts = TTS(model=self.cfg["model"], lang="es", quant=self.cfg["quant"], voice=self.cfg["voice"])
            list(tts.stream("Hola."))  # calentamiento
            return tts
        except Exception as e:  # noqa: BLE001
            log(f"[tts] no disponible: {e}", level="error")
            return None

    def unload(self):
        """Modo GPU libre: suelta la voz de memoria (idempotente). NO espera una carga en curso
        («Liberar GPU» tiene que responder ya, no dentro de 4-9 s): la invalida (adelanta la
        generación), nadie la espera más y, si termina, descarta lo construido — ESA carga no
        deja la voz dentro. Si después se pide la voz, se carga y se queda (D8: la voz también
        vive en el modo GPU libre; solo la recarga de Whisper lo apaga). Parar la lectura, publicar
        «no pedida» y soltar la voz van en UNA sección crítica (llave → condición): una carga que
        termine entre medias no puede acabar en «lista» con la voz borrada."""
        with self._lock:  # nadie empieza a leer (say()) mientras; la lectura en curso, parada antes de soltar
            self.stop()
            with self._cv:
                en_curso = self._en_curso()
                self._gen += 1
                self._state = NO_PEDIDA
                soltada, self.tts = self.tts, None  # la voz que había al decidir; nunca una publicada después
                self._cv.notify_all()
        if en_curso:
            log("[tts] phonon descargado (GPU libre); la carga en curso se descartará")
        elif soltada is not None:
            gc.collect()
            log("[tts] phonon descargado (GPU libre)")

    def load_async(self):
        """Carga en un hilo daemon sin bloquear a quien la pide (send_order la lanza para que la
        respuesta del agente no espere la voz). Ya lista: no hace nada. Ese hilo espera el veredicto
        con el tope de load(), así que una carga en segundo plano que se cuelga pasa a FALLIDA sola
        al vencer el plazo, aunque nadie pida la voz; un fallo queda en el log. La siguiente
        petición reintenta."""
        if self.state == LISTA:
            return
        threading.Thread(target=self.load, daemon=True).start()

    @property
    def speaking(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def stop(self):
        self._stop.set()
        s = self._stream
        if s is not None:
            try:
                s.abort()
            except Exception:  # noqa: BLE001
                pass
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=2)

    def say(self, text: str, on_start=None, on_end=None, brief: bool = False) -> bool:
        """Lee `text` en segundo plano (interrumpe lo que estuviera leyendo). La voz se carga bajo
        demanda: si no está lista, esta petición ESPERA (la carga en segundo plano, o una nueva
        tras un fallo o una descarga), como mucho el tope de la carga, y devuelve False si no
        quedó lista — nunca se cuelga."""
        if not self.load():
            return False
        with self._lock:
            self.stop()
            if self.tts is None:  # la descargaron entre el veredicto y aquí (GPU libre): aviso, no hang
                return False
            parts = prepare(text, self.lexicon, self.cfg.get("max_chars", 4000),
                            self.cfg.get("brief_chars", 350) if brief else None)
            if not parts:
                return False
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, args=(parts, on_start, on_end), daemon=True)
            self._thread.start()
            return True
    def _run(self, parts, on_start, on_end):
        import sounddevice as sd

        try:
            with sd.OutputStream(samplerate=self.tts.sample_rate, channels=1, dtype="float32") as s:
                self._stream = s
                if on_start:
                    on_start(" ".join(parts))
                for part in parts:
                    if self._stop.is_set():
                        break
                    stream = self.tts.stream(part)
                    for chunk in stream:
                        if self._stop.is_set():
                            break
                        self.level = min(1.0, float(np.sqrt(np.mean(chunk**2))) * 12)
                        s.write(chunk.reshape(-1, 1))
                    del stream  # cerrar el generador detiene la síntesis
        except Exception as e:  # noqa: BLE001
            if not self._stop.is_set():
                log(f"[tts] error: {e}", level="error")
        finally:
            self._stream = None
            self.level = 0.0
            if on_end:
                on_end()
