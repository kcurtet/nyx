"""decode() con ffmpeg fingido (spec 031, M7 — #33): el PCM se lee por trozos, la lectura se corta
al llegar a DECODE_MAX_BYTES, nunca queda un ffmpeg vivo y el error dice cómo partir el fichero.

Sin ffmpeg real: subprocess.Popen se sustituye por FFmpegFingido, que entrega stdout por trozos,
escribe su stderr en el fichero temporal que le pasa decode() y registra kill()/wait()/closes."""
from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
import pytest

import nyx.transcribe as tr

RAIZ = Path(__file__).resolve().parent.parent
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
        self.no_termina = fab.no_termina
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
        if self.returncode is None and (self.killed or (self.stdout.eof and not self.no_termina)):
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
        self.rc, self.stderr, self.falla_en_lectura, self.no_termina = 0, b"", None, False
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
    assert not isinstance(e.value, tr.DecodeError)  # un ffmpeg que falla no es el tope
    [p] = ffmpeg.procs
    assert p.bien_cerrado and not p.killed


# --- criterio 2: tope reducido y salida de ffmpeg más larga → corta, mata y dice cómo partir -------
def test_al_pasar_del_tope_corta_la_lectura_mata_a_ffmpeg_y_dice_como_partir(ffmpeg, tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "DECODE_MAX_BYTES", 200)
    f = tmp_path / "larga.mp4"
    f.write_bytes(b"mp4")
    ffmpeg[f] = _pcm(5, 3)  # 160 000 bytes: 800 veces el tope
    with pytest.raises(tr.DecodeError) as e:
        tr.decode(f)
    msg = str(e.value)
    assert issubclass(tr.DecodeError, RuntimeError)  # los `except Exception` de hoy lo tratan igual
    assert msg.startswith(f"{f}") and "200 bytes" in msg  # el fichero y el tope
    comando = msg[msg.index("ffmpeg -ss "):]  # cómo partir, con este fichero, y que acepta varias partes
    assert f'ffmpeg -ss INICIO -i "{f}" -t DURACIÓN -c copy PARTE.mkv' in comando and "nyx transcribe" in comando
    [p] = ffmpeg.procs
    assert p.killed and p.esperado_tras_matar and p.bien_cerrado
    assert tr.DECODE_MAX_BYTES < p.stdout.entregados <= tr.DECODE_MAX_BYTES + tr.DECODE_CHUNK_BYTES
    assert p.stdout.lecturas == 4  # 64 × 4 = 256 > 200: ni una lectura más; nada se bufferiza «para luego»


def test_el_tope_por_defecto_es_medio_gibi_de_s16le_y_el_aviso_dice_su_duracion(ffmpeg, tmp_path):
    """Sin generar 512 MiB: el aviso se calcula de la constante, asi nunca la contradice."""
    assert tr.DECODE_MAX_BYTES == 512 * 1024 * 1024  # 4,66 h de s16le mono 16 kHz (decisión de Kevin)
    aviso = tr._aviso_tope(tmp_path / "reunion.mp4")
    assert "512 MiB" in aviso and "4,66 h a 16 kHz mono" in aviso
    assert str(tmp_path / "reunion.mp4") in aviso


def test_una_excepcion_a_mitad_de_lectura_tambien_mata_a_ffmpeg(ffmpeg, tmp_path):
    f = tmp_path / "x.ogg"
    f.write_bytes(b"ogg")
    ffmpeg[f] = _pcm(1, 4)
    ffmpeg.falla_en_lectura = 3  # el 3.er read() falla: ffmpeg sigue vivo y escribiendo
    with pytest.raises(OSError, match="tubería rota"):
        tr.decode(f)
    [p] = ffmpeg.procs
    assert p.killed and p.esperado_tras_matar and p.bien_cerrado and p.stdout.entregados == 2 * 64


def test_ffmpeg_que_cierra_stdout_pero_no_muere_se_mata_y_no_se_cuelga(ffmpeg, tmp_path):
    f = tmp_path / "x.ogg"
    f.write_bytes(b"ogg")
    ffmpeg[f] = _pcm(0.1, 5)
    ffmpeg.no_termina = True
    with pytest.raises(RuntimeError, match="no terminó") as e:
        tr.decode(f)
    assert str(f) in str(e.value)
    [p] = ffmpeg.procs
    assert p.killed and p.esperas[0] == tr.DECODE_WAIT_S and p.bien_cerrado  # espera con plazo, luego kill()


# --- criterio 3: varios ficheros, uno por encima del tope → cada uno triunfa o falla por separado ----
class STTFingido:
    dictation_waiting = False

    def __init__(self):
        self.llamadas = []

    def segments(self, audio, context=""):
        self.llamadas.append(audio.size)
        return [NS(start=0, end=1, text=f"nota {int(audio[0] * 32768)}.", no_speech_prob=0, avg_logprob=0,
                   compression_ratio=1)]


def _tres_notas(ffmpeg, tmp_path, monkeypatch) -> list[Path]:
    monkeypatch.setattr(tr, "DECODE_MAX_BYTES", 40 * 1024)
    notas = []
    for i, nombre in enumerate(("a.ogg", "b.ogg", "c.ogg"), 1):
        f = tmp_path / nombre
        f.write_bytes(b"ogg")
        ffmpeg[f] = _pcm(2.0 if nombre == "b.ogg" else 1.0, 10 + i, marca=i)  # solo b (64 KB) pasa del tope
        notas.append(f)
    return notas


def test_varios_ficheros_cada_uno_triunfa_o_falla_por_separado_y_nombra_al_culpable(ffmpeg, tmp_path, monkeypatch):
    a, b, c = _tres_notas(ffmpeg, tmp_path, monkeypatch)
    res = tr.run_request(STTFingido(), None, {"files": [str(a), str(b), str(c)], "format": "txt"})
    assert res["rc"] == 1 and len(res["log"]) == 3
    assert res["log"][0].startswith("✔ a.ogg (00:01)") and res["log"][2].startswith("✔ c.ogg (00:01)")
    assert res["log"][1].startswith("✘ b.ogg: ") and "pasa del tope de 40 KiB" in res["log"][1]
    assert "ffmpeg -ss" in res["log"][1] and "nyx transcribe" in res["log"][1]  # accionable, no solo el número
    assert a.with_suffix(".txt").exists() and c.with_suffix(".txt").exists() and not b.with_suffix(".txt").exists()
    pa, pb, pc = ffmpeg.procs
    assert pb.killed and pb.bien_cerrado and not pa.killed and not pc.killed  # solo el culpable, y muerto
    assert all(p.bien_cerrado for p in (pa, pb, pc))


def test_con_stdout_se_conserva_lo_anterior_y_del_que_falla_no_se_anade_nada(ffmpeg, tmp_path, monkeypatch):
    a, b, c = _tres_notas(ffmpeg, tmp_path, monkeypatch)
    res = tr.run_request(STTFingido(), None, {"files": [str(a), str(b), str(c)], "format": "txt", "stdout": True})
    assert res["rc"] == 1 and len(res["log"]) == 1 and res["log"][0].startswith("✘ b.ogg: ")
    esperado = tr.to_txt([tr.Segment(0, 1, "nota 1.")]) + tr.to_txt([tr.Segment(0, 1, "nota 3.")])
    assert res["out"] == esperado  # a entera, nada de b, c entera
    assert [p.killed for p in ffmpeg.procs] == [False, True, False]


# --- criterio 4: una nota por encima del tope → queda en el log y el vigilante sigue con las demás ----
def _esperar_a(cond, plazo: float = 5.0) -> None:
    t0 = time.monotonic()
    while not cond():
        assert time.monotonic() - t0 < plazo, "el vigilante no llegó a tiempo"
        time.sleep(0.005)


def test_nota_por_encima_del_tope_queda_en_el_log_y_el_vigilante_sigue_con_las_demas(ffmpeg, tmp_path, monkeypatch):
    import nyx.config as config
    from nyx.session import NotesWatcher

    monkeypatch.setattr(tr, "DECODE_MAX_BYTES", 40 * 1024)
    monkeypatch.setattr(config, "_log_file", None)  # log() → LOG_PATH temporal de conftest
    notas = tmp_path / "notas"
    notas.mkdir()
    for i, (nombre, segundos) in enumerate((("grande.ogg", 2.0), ("chica.ogg", 1.0), ("otra.ogg", 1.0))):
        ffmpeg[notas / nombre] = _pcm(segundos, 20 + i, marca=1)  # grande (64 KB) pasa del tope
    (notas / "grande.ogg").write_bytes(b"ogg")
    (notas / "chica.ogg").write_bytes(b"ogg")
    w = NotesWatcher([str(notas)], [".ogg"], lambda p: tr.transcribe_file(STTFingido(), None, p)[0], poll=0.01)
    w.start()
    try:
        _esperar_a(lambda: (notas / "chica.md").exists())  # la misma pasada que falló con grande
        (notas / "otra.ogg").write_bytes(b"ogg")  # y después del error el hilo sigue vivo y trabaja
        _esperar_a(lambda: (notas / "otra.md").exists())
        assert w.is_alive()
    finally:
        w.stop()
        w.join(5)  # el hilo del test termina antes que el test
    assert not w.is_alive() and not (notas / "grande.md").exists()
    lineas = config.LOG_PATH.read_text(encoding="utf-8").splitlines()
    assert any(re.search(r"^\S+ \S+ WARN \[notas\] error con grande\.ogg: .*pasa del tope de 40 KiB.*ffmpeg -ss.*"
                         r"nyx transcribe.*\.$", linea) for linea in lineas), lineas  # warn + aviso accionable
    assert any(re.search(r"^\S+ \S+ INFO \[notas\] chica\.ogg → chica\.md$", linea) for linea in lineas), lineas
    assert any(re.search(r"^\S+ \S+ INFO \[notas\] otra\.ogg → otra\.md$", linea) for linea in lineas), lineas
    [pg] = [p for p in ffmpeg.procs if p.path.endswith("grande.ogg")]
    assert pg.killed and pg.bien_cerrado


# --- documentación: el README dice el límite, por qué y cómo partir ------------------------------------------
def test_el_readme_dice_el_tope_su_duracion_y_como_partir():
    texto = (RAIZ / "README.md").read_text(encoding="utf-8")
    seccion = texto[texto.index("## Transcribir audio y vídeo"):texto.index("### Sesiones largas en vivo")]
    assert tr._tamano(tr.DECODE_MAX_BYTES) in seccion and tr._tamano(tr.DECODE_MAX_BYTES) == "512 MiB"  # el número, igual que el código
    assert tr._duracion(tr.DECODE_MAX_BYTES) in seccion  # la duración sale de la constante: no pueden divergir
    assert "ffmpeg -ss" in seccion and "-t " in seccion and "nyx transcribe" in seccion  # cómo partir y pasar las partes
    assert "16 GB" in seccion and "navegador" in seccion  # por qué
