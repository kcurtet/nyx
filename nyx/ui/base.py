"""Estado y animación compartidos por todos los widgets."""
from __future__ import annotations

import math
import threading
import time
from collections import deque

from .. import config
from ..config import log

BARS = 22


def cola(texto: str, ancho: int) -> str:
    """El final de `texto` en `ancho` caracteres (dictado en vivo, spec #41 M4): si no cabe, «…» al principio
    y los últimos ancho - 1; si cabe, tal cual."""
    return texto if len(texto) <= ancho else "…" + texto[len(texto) - (ancho - 1):]


def cola_px(texto: str, mide, max_px: int) -> str:
    """Lo mismo midiendo en píxeles con `mide` (el font.measure de Tk): se recorta por el principio hasta que
    «…» + lo que quede quepa en `max_px`. Un texto ya marcado no acumula dos «…»."""
    cuerpo = texto[1:] if texto.startswith("…") else texto
    while cuerpo and mide("…" + cuerpo) > max_px:
        cuerpo = cuerpo[1:]
    return "…" + cuerpo if cuerpo != texto else texto

COLORS = {
    "bg": "#141416",
    "fg": "#ececf1",
    "muted": "#8a8a90",
    "rec": "#ff453a",
    "busy": "#0a84ff",
    "ok": "#30d158",
    "err": "#ff9f0a",
    "speak": "#bf5af2",
}


class PillModel:
    """Lo que hay que dibujar: punto, barras y texto. El backend pinta y programa ticks."""

    def __init__(self):
        self.levels: deque[float] = deque([0.0] * BARS, maxlen=BARS)
        self.level_source = None
        self.dot = "rec"
        self.text = ""
        self.muted = True
        self.show_meter = True
        self.visible = False
        self.animating = False
        self.t0 = 0.0
        self.timer = True  # mostrar 0:03 (grabando) o el texto (leyendo)
        self.cola = False  # el texto es la cola de uno más largo (dictado en vivo): se recorta por el principio
        self._phase = 0.0

    def tick(self):
        if self.level_source:
            self.levels.append(self.level_source() ** 0.6)
            if self.timer:
                secs = int(time.monotonic() - self.t0)
                self.text = f"{secs // 60}:{secs % 60:02d}"
        else:  # ola "pensando"
            self._phase += 0.25
            for i in range(BARS):
                self.levels[i] = 0.15 + 0.35 * (1 + math.sin(self._phase - i * 0.45)) / 2

    # Transiciones. Devuelven ms tras los que ocultar (o None).
    def recording(self, level_source):
        self.level_source, self.t0 = level_source, time.monotonic()
        self.levels.extend([0.0] * BARS)
        self.dot, self.text, self.muted, self.show_meter = "rec", "0:00", True, True
        self.visible = self.animating = self.timer = True
        self.cola = False

    def live_text(self, text):
        """Dictado en vivo (spec #41, M4): el texto (ya recortado a la cola por el backend) sustituye al
        cronómetro; el punto rojo, el vúmetro y su fuente (recording) siguen como están. Solo sobre una
        píldora visible —recording() la enseña antes de la primera frase—: una oculta se queda oculta, sin
        resucitar con la ola «pensando»; no toca visible ni animando."""
        if not self.visible:
            return
        self.timer, self.cola = False, True
        self.dot, self.text, self.muted, self.show_meter = "rec", text, False, True

    def speaking(self, level_source, text):
        self.level_source, self.timer = level_source, False
        self.levels.extend([0.0] * BARS)
        self.dot, self.text, self.muted, self.show_meter = "speak", text, False, True
        self.visible = self.animating = True
        self.cola = False

    def busy(self, msg):
        self.level_source = None
        self.dot, self.text, self.muted, self.show_meter = "busy", msg, True, True
        self.visible = self.animating = True
        self.cola = False

    def done(self, text):
        self.level_source = None
        self.dot, self.text, self.muted, self.show_meter = "ok", text or "(nada)", False, False
        self.visible, self.animating = True, False
        self.cola = False
        return 1600

    def error(self, msg):
        self.level_source = None
        self.dot, self.text, self.muted, self.show_meter = "err", msg, False, False
        self.visible, self.animating = True, False
        self.cola = False
        return 2500

    def hide(self):
        self.level_source = None
        self.visible = self.animating = False


class HeadlessUI:
    """Sin ventana: mismas llamadas, solo log."""

    def call(self, fn, *a):
        fn(*a)

    def recording(self, level_source):
        log("● grabando")

    def busy(self, msg="transcribiendo"):
        log(f"… {msg}")

    def live_text(self, text):
        if config.LOG_TRANSCRIPTS:  # spec 031, M2: sin texto no hay línea (una por frase sería ruido); con true, una por frase
            log(f"● vivo: «{text[:60]}»")  # spec #41, M9: el texto acumulado tal como va (ruling de #48)

    def speaking(self, level_source, text):
        if config.LOG_TRANSCRIPTS:  # spec 031, M2: el texto leído solo va al log con [log] transcripts = true
            log(f"🔊 {text[:60]}")

    def done(self, text):
        pass

    def error(self, msg):
        log(f"⚠ {msg}", level="warn")

    def hide(self):
        pass

    def run(self, on_ready):
        on_ready()
        threading.Event().wait()
