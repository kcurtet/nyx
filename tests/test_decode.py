"""decode() con ffmpeg fingido (spec 031, M7 — #33): el PCM se lee por trozos, la lectura se corta
al llegar a DECODE_MAX_BYTES, nunca queda un ffmpeg vivo y el error dice cómo partir el fichero.

Sin ffmpeg real: subprocess.Popen se sustituye por FFmpegFingido, que entrega stdout por trozos,
escribe su stderr en el fichero temporal que le pasa decode() y registra kill()/wait()/closes."""
from __future__ import annotations

import subprocess

import numpy as np
import pytest

import nyx.transcribe as tr

COMANDO = ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", "{p}", "-vn", "-f", "s16le", "-ac", "1", "-ar", "16000", "-"]


def _pcm(segundos: float, semilla: int, marca: int | None = None) -> bytes:
    """PCM s16le mono 16 kHz de ruido (nunca silencio: Whisper falso lo acepta)."""
    a = np.random.default_rng(semilla).integers(-32768, 32768, int(tr.SR * segundos), dtype=np.int16)
    if marca is not None:
        a[0] = marca  # el STT falso lee la marca del primer sample
    return a.tobytes()


# ------------------------------------------------------------------ ffmpeg fingido
class SalidaFingida:
    """El stdout de ffmpeg: entrega `pcm` en lecturas de `n` bytes (como un pipe con read(n)) y se
    niega a servir nada tras kill() o close(): decode() tiene que haber dejado de leer."""

    def __init__(self, pcm: bytes, proc: ProcFingido):
        self.pcm, self.proc, self.pos = pcm, proc, 0
        self.closed, self.eof, self.lecturas = False, False, 0

    @property
    def entregados(self) -> int:
        return self.pos

    def read(self, n: int = -1) -> bytes:
        self.lecturas += 1
        assert not self.closed, "decode() leyó el pipe después de cerrarlo"
        assert not self.proc.killed, "decode() siguió leyendo después de matar a ffmpeg"
        if self.lecturas == self.proc.falla_en_lectura:
            raise OSError("tubería rota a mitad de lectura")
        end = len(self.pcm) if n is None or n < 0 else min(len(self.pcm), self.pos + n)
        chunk = self.pcm[self.pos:end]
        self.pos = end
        self.eof = not chunk
        return chunk

    def close(self):
        self.closed = True


class ProcFingido:
    """Un ffmpeg fingido. `stderr` es el fichero temporal que le pasa decode(): escribe en él lo que
    diría ffmpeg. Registra kill(), cada wait(timeout) y si decode() esperó tras matar."""

    def __init__(self, fab: FFmpegFingido, cmd: list[str], stderr):
        self.cmd = list(cmd)
        self.path = cmd[cmd.index("-i") + 1]
        self.rc, self.falla_en_lectura = fab.rc, fab.falla_en_lectura
        self.stdout = SalidaFingida(fab.pcms[self.path], self)
        self.stderr = None  # como el Popen real: stderr no es una tubería
        self.fichero_stderr = stderr
        stderr.seek(0)
        stderr.write(fab.stderr)
        stderr.flush()
        self.returncode = None
        self.killed = False
        self.esperas: list = []  # el timeout de cada wait()
        self.esperado_tras_matar = False

    def kill(self):
        self.killed = True
        self.returncode = -9

    def poll(self):
        return self._rc()

    def _rc(self):
        if self.returncode is None and (self.killed or self.stdout.eof):
            self.returncode = -9 if self.killed else self.rc
        return self.returncode

    def wait(self, timeout=None):
        if self.killed:
            self.esperado_tras_matar = True
        self.esperas.append(timeout)
        if self._rc() is None:  # vivo y aún escribiendo: no ha terminado
            raise subprocess.TimeoutExpired(self.cmd, timeout)
        return self.returncode

    @property
    def vivo(self) -> bool:
        return self._rc() is None

    @property
    def bien_cerrado(self) -> bool:
        """No vivo, esperado con plazo, y stdout y el fichero de stderr cerrados."""
        return (not self.vivo and bool(self.esperas) and all(t is not None for t in self.esperas)
                and self.stdout.closed and self.fichero_stderr.closed)


class FFmpegFingido:
    """Sustituye a subprocess.Popen dentro de decode(). `fake[fichero] = pcm` programa la salida de
    ffmpeg para ese fichero; `rc` y `stderr` son su código de salida y lo que escribe en stderr."""

    def __init__(self):
        self.pcms: dict[str, bytes] = {}
        self.rc, self.stderr, self.falla_en_lectura = 0, b"", None
        self.procs: list[ProcFingido] = []

    def __setitem__(self, path, pcm: bytes):
        self.pcms[str(path)] = pcm

    def __call__(self, cmd, stdout=None, stderr=None, **kw):
        assert stdout == subprocess.PIPE
        assert stderr is not None and stderr not in (subprocess.PIPE, subprocess.DEVNULL, subprocess.STDOUT), \
            "stderr tiene que ir a un fichero temporal: una tubería que nadie drena bloquea a ffmpeg"
        p = ProcFingido(self, list(cmd), stderr)
        self.procs.append(p)
        return p


def _run_prohibido(*_a, **_k):
    raise AssertionError("decode() no puede volver a subprocess.run(capture_output=True): bufferiza todo el PCM")


@pytest.fixture
def ffmpeg(monkeypatch) -> FFmpegFingido:
    monkeypatch.setattr(tr.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    monkeypatch.setattr(tr, "DECODE_CHUNK_BYTES", 64, raising=False)  # trozos pequeños: varios read()
    monkeypatch.setattr(subprocess, "Popen", FFmpegFingido())
    monkeypatch.setattr(subprocess, "run", _run_prohibido)
    return subprocess.Popen


# --- criterio 1: por debajo del tope, el audio es idéntico y el comando ffmpeg el de siempre ---------
def test_por_debajo_del_tope_el_audio_es_identico_y_el_comando_el_mismo(ffmpeg, tmp_path):
    f = tmp_path / "nota.ogg"
    f.write_bytes(b"ogg")
    pcm = _pcm(0.3, 1)  # 9 600 bytes: varios trozos de 64
    ffmpeg[f] = pcm
    audio = tr.decode(f)
    assert audio.dtype == np.float32 and audio.shape == (len(pcm) // 2,)
    assert np.array_equal(audio, np.frombuffer(pcm, np.int16).astype(np.float32) / 32768)
    [p] = ffmpeg.procs
    assert p.cmd == [a.format(p=f) for a in COMANDO]
    assert p.bien_cerrado and not p.killed and p.stdout.lecturas == len(pcm) // 64 + 1


def test_ffmpeg_que_falla_antes_del_tope_dice_su_error_como_antes(ffmpeg, tmp_path):
    f = tmp_path / "roto.ogg"
    f.write_bytes(b"ogg")
    ffmpeg[f] = _pcm(0.1, 2)[:1000]  # corta pronto
    ffmpeg.rc, ffmpeg.stderr = 1, b"roto.ogg: Invalid data found when processing input\n"
    with pytest.raises(RuntimeError, match="Invalid data found") as e:
        tr.decode(f)
    assert str(f) in str(e.value)
    [p] = ffmpeg.procs
    assert p.bien_cerrado and not p.killed
