"""Dictado en vivo (spec #41, #48): el sumidero del Recorder, el recortador de frases, el hilo
`nyx-dictado` y la sección `[dictado]` de la config. Todo con dobles: VAD falso (una probabilidad por
ventana de 512), stt falso con latencia por audio; el audio avanza empujando bloques, nunca esperando
al reloj. Ni micro (Recorder real solo con su callback, sin stream), ni modelo, ni servicio."""
from __future__ import annotations

import numpy as np
import pytest

import nyx.audio

VENTANA = 512  # muestras por ventana del VAD (32 ms a 16 kHz)
BLOQUE = 480  # muestras por bloque del Recorder (30 ms)


# ---------------------------------------------------------------- el Recorder entrega los bloques (R1)
def _bloque(valor: float) -> np.ndarray:
    return np.full((BLOQUE, 1), valor, dtype=np.float32)


def test_el_recorder_entrega_cada_bloque_al_sumidero_ademas_de_acumularlo():
    al_sumidero: list[np.ndarray] = []
    rec = nyx.audio.Recorder(on_block=al_sumidero.append)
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


def test_la_firma_del_recorder_no_cambia_y_el_sumidero_es_opcional():
    import inspect

    firma = inspect.signature(nyx.audio.Recorder.__init__)
    assert list(firma.parameters) == ["self", "samplerate", "device", "on_block"]
    assert firma.parameters["samplerate"].default == nyx.audio.SR and firma.parameters["device"].default is None
    assert firma.parameters["on_block"].default is None
