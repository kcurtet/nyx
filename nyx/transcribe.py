"""Transcribir audio/vídeo a texto: ficheros, notas de voz y sesiones grabadas.

Núcleo común: ffmpeg (cualquier formato) → Whisper con tu vocabulario técnico →
tus reemplazos → segmentos con marcas de tiempo → .md / .srt / .txt.

  nyx transcribe reunion.mp4                 → reunion.md al lado
  nyx transcribe *.ogg --format srt --out ~/notas
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .audio import SR
from .stt import CONTEXT_CHARS

MEDIA_EXT = {".mp3", ".wav", ".ogg", ".opus", ".oga", ".m4a", ".aac", ".flac", ".wma",
             ".mp4", ".mkv", ".webm", ".mov", ".avi", ".3gp"}

# 512 MiB de PCM s16le mono 16 kHz ≈ 4,66 h: más no se decodifica en RAM. No 1 GiB: serían 9,3 h de
# s16le y ~5 GiB de pico (int16 + float32 + temporal) en una máquina de 16 GB compartida con el agente
# y el navegador. Es el doble de pi-voice, que cuenta en float32 (512 MiB de f32 = 2,3 h).
DECODE_MAX_BYTES = 512 * 1024 * 1024
DECODE_CHUNK_BYTES = 1024 * 1024  # tamaño de cada lectura del stdout de ffmpeg
DECODE_WAIT_S = 10.0  # plazo para que ffmpeg termine (solo, o tras un kill())


@dataclass
class Segment:
    start: float
    end: float
    text: str
    speaker: str | None = None  # "Yo" / "Ellos" en grabaciones con dos fuentes


class DecodeError(RuntimeError):
    """El audio decodificado pasa de DECODE_MAX_BYTES. RuntimeError a propósito: los `except Exception`
    de run_request() y del vigilante de notas lo tratan como cualquier fichero que falla."""


def _tamano(n: int) -> str:
    for unidad, div in (("GiB", 1 << 30), ("MiB", 1 << 20), ("KiB", 1 << 10)):
        if n >= div:
            return f"{n / div:g} {unidad}"
    return f"{n} bytes"


def _duracion(n_bytes: int) -> str:
    """Lo que dura `n_bytes` de PCM s16le mono a 16 kHz."""
    s = n_bytes / (SR * 2)
    if s >= 3600:
        return f"{s / 3600:.2f} h".replace(".", ",")  # 4,66 h, no un 4,7 que no casa con la spec
    if s >= 60:
        return f"{s / 60:.1f} min".replace(".", ",")
    return f"{s:.1f} s".replace(".", ",")


def _aviso_tope(path: str | Path) -> str:
    """Mensaje accionable del tope: el fichero, lo que cabe y cómo partirlo. Se calcula de la
    constante: si alguien cambia DECODE_MAX_BYTES, el aviso no se queda atrás."""
    return (f"{path} pasa del tope de {_tamano(DECODE_MAX_BYTES)} de audio decodificado "
            f"(≈ {_duracion(DECODE_MAX_BYTES)} a 16 kHz mono). Pártelo con "
            f'ffmpeg -ss INICIO -i "{path}" -t DURACIÓN -c copy PARTE.mkv '
            f"y pásale las partes a nyx transcribe (acepta varias a la vez).")


def _cerrar_ffmpeg(proc, matar: bool) -> int | None:
    """Espera a que ffmpeg termine y cierra sus pipes. `matar`: tiene que morir ya (tope superado o
    excepción a mitad de lectura). Vuelve cuando ha muerto —o cuando ya lleva un kill() encima, que el
    SO ejecuta en cuanto lo atiende— y devuelve su código de salida, o None si hubo que matarlo o el
    plazo se agotó sin verlo morir. Con `matar=True` el valor de vuelta no importa."""
    try:
        if not matar:
            try:
                return proc.wait(timeout=DECODE_WAIT_S)
            except subprocess.TimeoutExpired:  # cerró stdout pero no termina
                pass
        proc.kill()
        try:
            proc.wait(timeout=DECODE_WAIT_S)
        except subprocess.TimeoutExpired:
            pass
        return None
    finally:
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()


def _stderr(err) -> str:
    err.seek(0)
    return err.read().decode(errors="replace")


def decode(path: str | Path) -> np.ndarray:
    """Cualquier audio o vídeo → float32 mono 16 kHz.

    ffmpeg escribe el PCM en una tubería y nyx lo lee por trozos (DECODE_CHUNK_BYTES), nunca entero.
    Al llegar a DECODE_MAX_BYTES corta: mata a ffmpeg y falla con DecodeError (cómo partir el
    fichero). El stderr de ffmpeg va a un fichero temporal: una tubería que nadie drena lo bloquearía."""
    if not shutil.which("ffmpeg"):
        raise RuntimeError("hace falta ffmpeg para leer audio/vídeo")
    buf = bytearray()
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(path), "-vn",
                                 "-f", "s16le", "-ac", "1", "-ar", str(SR), "-"],
                                stdout=subprocess.PIPE, stderr=err)
        try:
            while chunk := proc.stdout.read(DECODE_CHUNK_BYTES):
                if len(buf) + len(chunk) > DECODE_MAX_BYTES:  # se comprueba antes de guardar: nunca hay más
                    raise DecodeError(_aviso_tope(path))
                buf += chunk
        except BaseException:
            _cerrar_ffmpeg(proc, matar=True)
            raise
        rc = _cerrar_ffmpeg(proc, matar=False)
        if rc is None:
            raise RuntimeError(f"ffmpeg no terminó tras leer {path}")
        if rc != 0:
            raise RuntimeError(f"ffmpeg no pudo leer {path}: {_stderr(err)[-300:]}")
    audio = np.frombuffer(buf, np.int16).astype(np.float32)
    audio /= 32768  # en sitio: mismo valor exacto (potencia de 2) y sin un segundo float32 temporal (1 GiB de pico de menos)
    return audio


SILENCE_RMS = 0.002


def is_hallucination(seg) -> bool:
    """Heurística estándar de Whisper: probable no-voz con poca confianza, o texto en bucle."""
    nsp = getattr(seg, "no_speech_prob", 0.0) or 0.0
    lp = getattr(seg, "avg_logprob", 0.0) or 0.0
    cr = getattr(seg, "compression_ratio", 0.0) or 0.0
    return (nsp > 0.6 and lp < -0.7) or cr > 2.6


def transcribe_audio(stt, audio: np.ndarray, fix=None, offset: float = 0.0, speaker: str | None = None,
                     context: str = "") -> list[Segment]:
    """Audio → segmentos. `stt` es un nyx.stt.Transcriber ya cargado."""
    if audio.size < SR * 0.3 or float(np.sqrt(np.mean(audio**2))) < SILENCE_RMS:
        return []  # silencio: Whisper se inventaría frases ("…protección contra mordiscos")
    out = []
    for s in (stt.segments(audio, context) if context else stt.segments(audio)):
        if is_hallucination(s):
            continue
        text = s.text.strip()
        if fix:
            text = fix(text)
        if text:
            out.append(Segment(offset + s.start, offset + s.end, text, speaker))
    return out


LONG_AFTER_S = 600  # más largo que esto → por bloques
BLOCK_S = 300  # tamaño de bloque
CUT_SEARCH_S = 20  # buscar el silencio en los últimos N s de cada bloque


def last_sentence(segs: list[Segment], n: int = CONTEXT_CHARS) -> str:
    """Final del texto para dárselo como contexto al bloque siguiente."""
    text = " ".join(s.text for s in segs[-3:]).strip()
    return text[-n:]


def blocks(n_samples: int, audio: np.ndarray, block_s: float, search_s: float = CUT_SEARCH_S) -> list[tuple[int, int]]:
    """Límites de bloques de ~block_s cortados en el silencio más cercano al final de cada uno."""
    from .session import quiet_cut

    out, pos, size = [], 0, int(block_s * SR)
    while pos < n_samples:
        end = pos + size
        if end >= n_samples or n_samples - end < SR * 30:  # el resto es corto: va entero
            out.append((pos, n_samples))
            break
        end = pos + quiet_cut(audio[pos:end], search_s)
        out.append((pos, end))
        pos = end
    return out


def transcribe_long(stt, audio: np.ndarray, fix=None, opts: dict | None = None, on_block=None) -> list[Segment]:
    """Ficheros: enteros si son cortos; si pasan de `long_after_s`, en bloques cortados en silencios.

    Entre bloques el modelo queda libre. La cesión del turno al dictado vive en
    `Transcriber.segments()`, que suelta la llave en cada segmento: aquí no se sondea.
    `on_block(segmentos_hasta_ahora, fracción)` permite escribir el resultado por partes.
    """
    opts = opts or {}
    long_after = opts.get("long_after_s", LONG_AFTER_S)
    if audio.size <= long_after * SR:
        return transcribe_audio(stt, audio, fix)
    segs: list[Segment] = []
    limits = blocks(audio.size, audio, opts.get("block_s", BLOCK_S))
    for a, b in limits:
        segs += transcribe_audio(stt, audio[a:b], fix, offset=a / SR, context=last_sentence(segs))
        if on_block:
            on_block(segs, b / audio.size)
    return segs


# ------------------------------------------------------------------ formatos
def stamp(t: float, srt: bool = False) -> str:
    h, rem = divmod(int(t), 3600)
    m, s = divmod(rem, 60)
    if srt:
        return f"{h:02d}:{m:02d}:{s:02d},{int((t - int(t)) * 1000):03d}"
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def paragraphs(segs: list[Segment], gap: float = 2.0, soft: int = 180, hard: int = 600) -> list[list[Segment]]:
    """Agrupa segmentos en párrafos. Nuevo párrafo si: cambia quien habla, hay una pausa larga,
    el párrafo pasa de `soft` caracteres y la frase anterior terminó, o pasa de `hard`."""
    out: list[list[Segment]] = []
    for s in segs:
        cur = out[-1] if out else None
        size = sum(len(x.text) for x in cur) if cur else 0
        ended = bool(cur) and cur[-1].text.rstrip().endswith((".", "?", "!", "…"))
        if (cur and s.speaker == cur[-1].speaker and s.start - cur[-1].end < gap
                and size < hard and not (ended and size >= soft)):
            cur.append(s)
        else:
            out.append([s])
    return out


def to_md(segs: list[Segment], title: str, source: str = "", duration: float | None = None) -> str:
    head = [f"# {title}", ""]
    meta = []
    if source:
        meta.append(f"Fuente: `{source}`")
    if duration:
        meta.append(f"Duración: {stamp(duration)}")
    meta.append(f"Transcrito: {time.strftime('%Y-%m-%d %H:%M')} con nyx")
    head += [" · ".join(meta), ""]
    body = []
    for p in paragraphs(segs):
        who = f"**{p[0].speaker}:** " if p[0].speaker else ""
        body.append(f"`[{stamp(p[0].start)}]` {who}{' '.join(s.text for s in p)}")
        body.append("")
    if not body:
        body = ["*(no se ha detectado voz)*", ""]
    return "\n".join(head + body)


def to_srt(segs: list[Segment]) -> str:
    blocks = []
    for i, s in enumerate(segs, 1):
        who = f"{s.speaker}: " if s.speaker else ""
        blocks.append(f"{i}\n{stamp(s.start, True)} --> {stamp(s.end, True)}\n{who}{s.text}\n")
    return "\n".join(blocks)


def to_txt(segs: list[Segment]) -> str:
    return "\n\n".join(
        (f"{p[0].speaker}: " if p[0].speaker else "") + " ".join(s.text for s in p) for p in paragraphs(segs)
    ) + "\n"


def render(segs: list[Segment], fmt: str, title: str, source: str = "", duration: float | None = None) -> str:
    if fmt == "srt":
        return to_srt(segs)
    if fmt == "txt":
        return to_txt(segs)
    return to_md(segs, title, source, duration)


# ----------------------------------------------------------------------- CLI
def load_stt(cfg: dict):
    from .postprocess import PostProcessor
    from .stt import Transcriber

    stt = Transcriber(cfg["stt"])
    stt.load()
    fix = PostProcessor(cfg["replacements"], {"enabled": False}, cfg["stt"]["vocabulary"]).apply_rules
    return stt, fix


def transcribe_file(stt, fix, path: Path, fmt: str = "md", out_dir: Path | None = None,
                    opts: dict | None = None) -> tuple[Path, float, int]:
    audio = decode(path)
    dur = audio.size / SR
    dest = (out_dir or path.parent) / f"{path.stem}.{fmt}"
    dest.parent.mkdir(parents=True, exist_ok=True)

    def partial(segs, frac):  # ficheros largos: el .md aparece y crece por partes
        if fmt == "md" and frac < 1:
            dest.write_text(render(segs, fmt, path.stem, path.name, dur) + f"\n*(transcribiendo… {frac:.0%})*\n",
                            encoding="utf-8")

    segs = transcribe_long(stt, audio, fix, opts, on_block=partial)
    dest.write_text(render(segs, fmt, path.stem, path.name, dur), encoding="utf-8")
    return dest, dur, len(segs)


def run_request(stt, fix, req: dict) -> dict:
    """Ejecuta una petición de transcripción (en el servicio o en local). Devuelve {rc, out, log}."""
    fmt, out_dir = req.get("format", "md"), req.get("out")
    out_dir = Path(out_dir).expanduser() if out_dir else None
    res = {"rc": 0, "out": "", "log": []}
    for name in req["files"]:
        f = Path(name)
        t0 = time.monotonic()
        try:
            if req.get("stdout"):
                audio = decode(f)
                res["out"] += render(transcribe_long(stt, audio, fix, req.get("opts")), fmt, f.stem, f.name,
                                     audio.size / SR)
                continue
            dest, dur, n = transcribe_file(stt, fix, f, fmt, out_dir, req.get("opts"))
            res["log"].append(f"✔ {f.name} ({stamp(dur)}) → {dest}  [{time.monotonic() - t0:.1f}s, {n} segmentos]")
        except Exception as e:  # noqa: BLE001
            res["rc"] = 1
            res["log"].append(f"✘ {f.name}: {e}")
    return res


def main(args: list[str], cfg: dict) -> int:
    import json

    fmt, out_dir, to_stdout, files = "md", None, False, []
    it = iter(args)
    for a in it:
        if a in ("--format", "-f"):
            fmt = next(it, "md")
        elif a in ("--out", "-o"):
            out_dir = str(Path(next(it, ".")).expanduser().resolve())
        elif a == "--stdout":
            to_stdout = True
        else:
            files.append(Path(a).expanduser().resolve())
    if fmt not in ("md", "srt", "txt") or not files:
        print("uso: nyx transcribe FICHERO... [--format md|srt|txt] [--out DIR] [--stdout]", file=sys.stderr)
        return 2
    missing = [f for f in files if not f.is_file()]
    if missing:
        print(f"no existe: {', '.join(map(str, missing))}", file=sys.stderr)
        return 1
    req = {"files": [str(f) for f in files], "format": fmt, "out": out_dir, "stdout": to_stdout,
           "opts": cfg.get("transcribe", {})}

    from .hotkey import is_running, send_command

    if is_running():
        # El servicio ya tiene Whisper cargado en la GPU: no cargamos un segundo modelo.
        print("transcribiendo con el servicio de nyx…", file=sys.stderr)
        reply = send_command("transcribe", json.dumps(req), timeout=None)
        try:
            res = json.loads(reply)
        except json.JSONDecodeError:
            print(reply, file=sys.stderr)
            return 1
    else:
        print("cargando Whisper…", file=sys.stderr)
        stt, fix = load_stt(cfg)
        res = run_request(stt, fix, req)
    for line in res["log"]:
        print(line, file=sys.stderr)
    if res["out"]:
        sys.stdout.write(res["out"])
    return res["rc"]
