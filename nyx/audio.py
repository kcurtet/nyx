"""Grabación del micrófono y la frecuencia de muestreo a la que nyx trabaja."""
from __future__ import annotations

import time

import numpy as np

SR = 16000  # mono float32: lo que decodifica ffmpeg, lo que graba el micrófono y lo que recibe Whisper
DICTATION_TEST_S = 5.0  # lo que graba la prueba de `nyx doctor --test`: el doctor avisa «habla ahora, 5 s»


class Recorder:
    def __init__(self, samplerate: int = SR, device=None):
        import sounddevice as sd

        self.sd = sd
        self.sr = samplerate
        self.device = device
        self._chunks: list[np.ndarray] = []
        self._stream = None
        self.level = 0.0  # RMS del último bloque (0..1 aprox), para el widget
        self.started_at = 0.0
        # Dictado en vivo (spec #41, M2): cada bloque de 30 ms va también a este sumidero, además de
        # acumularse como siempre. Lo pone app.start() por dictado (None = nadie escucha); lo llama el
        # hilo de sounddevice: solo puede ENCOLAR, nunca bloquear.
        self.on_block = None

    def _cb(self, indata, frames, t, status):
        mono = indata[:, 0].copy()
        self._chunks.append(mono)
        self.level = min(1.0, float(np.sqrt(np.mean(mono**2))) * 12)
        if self.on_block is not None:
            self.on_block(mono)

    def start(self):
        self._chunks = []
        self.level = 0.0
        self._stream = self.sd.InputStream(
            samplerate=self.sr, channels=1, dtype="float32",
            device=self.device, blocksize=int(self.sr * 0.03), callback=self._cb,
        )
        self._stream.start()
        self.started_at = time.monotonic()

    def stop(self) -> np.ndarray:
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None
        self.level = 0.0
        if not self._chunks:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(self._chunks)
