"""Rutas, configuración (TOML) y log."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from functools import partial
from pathlib import Path
from typing import NamedTuple

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")


def _dir(env: str, fallback: Path) -> Path:
    v = os.environ.get(env)
    return Path(v) if v else fallback


if IS_WINDOWS:
    CONFIG_DIR = _dir("APPDATA", Path.home() / "AppData" / "Roaming") / "nyx"
    STATE_DIR = _dir("LOCALAPPDATA", Path.home() / "AppData" / "Local") / "nyx"
else:
    CONFIG_DIR = _dir("XDG_CONFIG_HOME", Path.home() / ".config") / "nyx"
    STATE_DIR = _dir("XDG_STATE_HOME", Path.home() / ".local" / "state") / "nyx"

CONFIG_PATH = CONFIG_DIR / "config.toml"
LOG_PATH = STATE_DIR / "nyx.log"
EXAMPLE_PATH = Path(__file__).resolve().parent / "config.example.toml"
LEGACY_CONFIG = Path.home() / ".config" / "voice-agent" / "config.toml"
# Spec 010, M5: la migración de [orders] enabled corre ANTES de que exista la config; el único momento
# que sabe «esta versión la ha creado» (luego no es preexistente y no se migra) es ensure_config().
ORDERS_MIGRATED_MARKER = ".orders-enabled-migrated"
# Spec 031, M2 (#35): lo mismo para [log] transcripts. Hasta ahora el log guardaba todo lo dictado; con
# esta versión es opt-in, así que una config PREEXISTENTE sin la clave recibe «transcripts = true» (quien
# minaba el log no pierde el flujo) y la que crea esta versión empieza sin la clave (rige false).
LOG_MIGRATED_MARKER = ".log-transcripts-migrated"

# ------------------------------------------------------ vocabulario del modo (spec 010, D1/D2)
# Este módulo es el dueño de `[orders] enabled` (DEFAULTS, la migración y el escritor
# set_orders_enabled): lo que el flag significa vive aquí, y no en el módulo del CLI, para que
# el servicio, el tray y el doctor lo consuman sin importar nyx.app.
DICTAR, ORDENES = "dictar", "ordenes"  # el «mode» del status y lo que imprime `nyx mode`
MODOS = {DICTAR: False, ORDENES: True}  # modo → [orders] enabled


def mode_name(orders_enabled: bool | None) -> str:
    """El modo que corresponde a `[orders] enabled` (D2); sin clave (None) es dictar."""
    return ORDENES if orders_enabled else DICTAR

ORIGEN_CLI, ORIGEN_TRAY = "CLI", "tray"  # quién cambia el modo (R10): el CLI y el tray (#19)
ORIGENES = (ORIGEN_CLI, ORIGEN_TRAY)  # los únicos que el servicio acepta

# D6/R6: lo único que nyx hace en dictar con lo que solo tiene sentido en órdenes (arrancar o
# reiniciar el agente, sesión nueva): decir esto, sin lanzar nada. Un solo texto para el CLI y el servicio.
ORDENES_DESACTIVADAS = ("Las órdenes están desactivadas (modo dictar). Actívalas con `nyx mode ordenes` "
                        "o con «Órdenes por voz» en el icono de bandeja.")


def log_mode_change(de: str, a: str, origen: str, nota: str = "") -> None:
    """R10: cada cambio de modo deja una línea con el sentido (de → a) y el origen; `nota`
    añade lo que no se pudo aplicar del todo."""
    log(f"[modo] {de} → {a} (origen: {origen})" + (f" — {nota}" if nota else ""))


class RespuestaModo(NamedTuple):
    """Lo que el servicio contestó al comando de control «mode» (contrato de #16): una sola
    interpretación para el CLI y el tray (#19); cada uno compone su mensaje con estos hechos."""
    ok: bool  # aplicó el cambio o ya estaba en ese modo
    modo: str | None  # el modo del servicio (solo con ok)
    cambio: bool | None  # True: aplicado en caliente; False: ya estaba; None: no ok o desconocido
    persistido: bool | None  # ¿la config ya dice el modo pedido? None: no se sabe
    error: str  # el motivo del servicio; con `desconocido`, la respuesta tal cual
    desconocido: bool  # no cumple el contrato: no se sabe qué pasó (ni si la config cambió)


def interpretar_respuesta_mode(respuesta: str) -> RespuestaModo:
    """Interpreta la respuesta cruda del comando «mode»: {"ok": true, "mode", "changed"} o
    {"ok": false, "persisted", "error"}. Cualquier otra cosa es `desconocido`: el «unknown» de un
    servicio de la versión anterior, el «error: …» con que el servidor responde a una excepción del
    handler, o una respuesta vacía."""
    try:
        res = json.loads(respuesta)
    except ValueError:
        res = None
    if not isinstance(res, dict) or "ok" not in res:
        return RespuestaModo(False, None, None, None, respuesta.strip() or "sin respuesta", True)
    if res["ok"]:
        return RespuestaModo(True, res.get("mode"), bool(res.get("changed")), True, "", False)
    return RespuestaModo(False, None, None, bool(res.get("persisted")), str(res.get("error") or "").strip(), False)


DEFAULTS: dict = {
    "hotkey": {
        "key": "KEY_RIGHTCTRL", "mode": "hold", "min_seconds": 0.35,
        # Teclas físicas extra que cuentan como Ctrl en los atajos (las de xkb como ctrl:swapcaps
        # se detectan solas en KDE, GNOME y wlroots). Ej.: ["KEY_CAPSLOCK"]
        "ctrl_keys": [],
    },
    "audio": {"samplerate": 16000, "device": None},
    "stt": {
        "model": "large-v3-turbo",
        "device": "auto",  # auto | cuda | cpu
        "compute_type": "auto",  # auto → float16 en GPU, int8 en CPU
        "language": "es",
        "beam_size": 5,
        # Palabras de los comandos «ruta» (símbolos de paths), «vim» (frases del mapa)
        # y «programar» (símbolos y números), para que Whisper las espere.
        "vocabulary": [
            "ruta", "tilde", "barra", "contrabarra", "barra invertida", "punto", "guion",
            "guion bajo", "bajo", "dos puntos", "espacio", "arroba",
            "vim", "modo vim", "bim", "modo bim", "beam", "modo beam", "borrar línea", "borrar palabra", "borrar carácter",
            "copiar línea", "pegar", "deshacer", "rehacer", "insertar",
            "insertar al final", "insertar línea abajo", "insertar línea arriba",
            "siguiente palabra", "buscar", "buscar y reemplazar", "línea de comando",
            "guardar", "salir", "guardar y salir", "forzar salir",
            "principio del fichero", "final del fichero",
            "programar", "modo programar", "es igual a", "no igual a", "distinto de",
            "mayor que", "menor que", "mayor o igual", "menor o igual", "flecha",
            "entre comillas", "cierra comillas", "entre comillas simples",
            "cierra comillas simples", "punto y coma", "coma", "más", "por", "entre",
            "por ciento", "barra vertical", "ampersand",
            "cero", "uno", "dos", "tres", "cuatro", "cinco", "seis", "siete", "ocho",
            "nueve", "diez", "once", "doce", "trece", "catorce", "quince", "dieciséis",
            "diecisiete", "dieciocho", "diecinueve", "veinte", "treinta", "cuarenta",
            "cincuenta", "sesenta", "setenta", "ochenta", "noventa", "cien", "mil",
        ],
    },
    "replacements": {},
    "commands": {
        # Si la frase termina con una de estas palabras, se quita y se ponen los signos.
        "question_words": ["interrogante", "signo de interrogación"],
        "exclamation_words": ["exclamación", "signo de exclamación", "punto de exclamación"],
        "spanish_open_marks": True,  # añade "¿" / "¡" al principio
        "quote_words": ["entre comillas"],
        "lowercase_words": ["en minúsculas", "minúsculas"],
        "send_words": ["envía", "enviar"],
        "discard_words": ["borra eso", "bórralo"],
        "code_words": ["código"],
        "path_words": ["ruta"],
        # «vim …»: frase → secuencia de teclas para la ventana con foco (spec 007).
        # TODAS las secuencias empiezan con esc (salva desde insert/command mode).
        # Tokens lógicos «slash»/«colon» los resuelve vim_layout; % y ! son shift+5/shift+1
        # (universales en US y ES). El mapa del usuario se MERGE con este (gana por frase).
        "vim_words": ["vim", "modo vim", "bim", "modo bim", "beam", "modo beam"],  # /bim/ fonético
        "vim_layout": "us",  # us | es (cómo se escriben / y : en tu teclado físico)
        "vim_map": {
            "borrar línea": "esc d d",
            "borrar palabra": "esc d w",
            "borrar carácter": "esc x",
            "copiar línea": "esc y y",
            "pegar": "esc p",
            "deshacer": "esc u",
            "rehacer": "esc ctrl+r",
            "insertar": "esc i",
            "insertar al final": "esc shift+a",
            "insertar línea abajo": "esc o",
            "insertar línea arriba": "esc shift+o",
            "siguiente palabra": "esc w",
            "buscar": "esc slash",
            "buscar y reemplazar": "esc colon shift+5 s slash",
            "línea de comando": "esc colon",
            "guardar": "esc colon w enter",
            "salir": "esc colon q enter",
            "guardar y salir": "esc colon w q enter",
            "forzar salir": "esc colon q shift+1 enter",
            "principio del fichero": "esc g g",
            "final del fichero": "esc shift+g",
        },
        # «programar …»: código de una línea con símbolos hablados (spec 007).
        "code_line_words": ["programar", "modo programar"],
        "newline_words": ["nueva línea", "salto de línea"],
        "paragraph_words": ["punto y aparte"],
        # Frases-orden (solo si es TODO lo que dices): leer en voz alta lo seleccionado / callar.
        "read_words": ["léeme esto", "lee esto", "léelo", "lee la selección", "léeme la selección"],
        "hush_words": ["calla", "cállate", "silencio", "para de leer"],
    },
    "llm": {
        "enabled": False,
        "url": "http://localhost:11434",
        "model": "qwen2.5:3b",
        "timeout": 4.0,
    },
    "output": {
        "method": "paste",  # paste | type | clipboard
        # Windows: ctrl+v. Linux: shift+insert (pega en terminales y apps).
        "paste_keys": "ctrl+v" if IS_WINDOWS else "shift+insert",
        "restore_clipboard": True,
        "trailing_space": True,
        "strip_final_period": False,
    },
    "ui": {"backend": "auto"},  # auto | gtk | tk | none
    # Dictado en vivo (spec #41): el texto de cada frase aparece en la píldora mientras se dicta.
    # pausa_ms: silencio que cierra una frase (aproximado: ventanas de 32 ms); max_frase_s: tope de una
    # frase sin pausa; umbral_vad: probabilidad a partir de la cual una ventana es voz. Los documenta el
    # ejemplo y el README (#50).
    "dictado": {"en_vivo": True, "pausa_ms": 300, "max_frase_s": 25, "umbral_vad": 0.5},
    "log": {
        # Nivel mínimo que se escribe (en el fichero y en la salida): debug | info | warn | error.
        "level": "info",
    },
    "tray": {"enabled": True},  # icono en la bandeja del sistema
    "record": {
        "dir": "",  # "" = ~/Documentos/nyx (carpeta de documentos de tu sistema)
        "labels": ["Yo", "Ellos"],  # micrófono / audio del sistema cuando se graban los dos
        "mic_device": None,
    },
    "transcribe": {
        # Ficheros más largos que esto se transcriben por bloques cortados en silencios:
        # el dictado no se queda bloqueado (pasa delante entre bloques) y Whisper no entra en bucle.
        "long_after_s": 600,
        "block_s": 300,
    },
    "notes": {
        # Transcribe las notas de voz NUEVAS que TÚ dejes en estas carpetas (deja el .md al lado).
        # [] = solo ~/Documentos/nyx/notas (se crea sola). No pongas Descargas: ahí cae de todo.
        "enabled": True,
        "dirs": [],
        "extensions": [".ogg", ".opus", ".oga", ".m4a"],
    },
    "vision": {
        # nyx look: captura de pantalla → modelo de visión local (Ollama)
        "model": "lfm3-omni:latest",
        "url": "http://localhost:11434",
        "max_side": 1600,
        "timeout": 60,
        "keep_alive": "1m",  # cuánto mantiene Ollama el modelo en la GPU tras usarlo
    },
    "orders": {
        # Modo de nyx (spec 010, D2/D5): una instalación nueva arranca en DICTAR; quien ya usaba
        # nyx conserva las órdenes (migrate_orders_enabled). Se cambia con `nyx mode dictar|ordenes`.
        "enabled": MODOS[DICTAR],
        # Si el dictado empieza por una de estas palabras, es una orden para la orquestadora.
        "wake_words": ["nyx"],
        "agent": "nyx-agent",  # nombre del agente en herdr (y de su workspace)
        "model": "",  # modelo de pi para Nyx ("" = el que uses por defecto)
        "debug": False,  # log de la extensión de voz en ~/.local/state/nyx/voice.log
        # Dónde vive la orquestadora. herdr: su propio workspace (la ves trabajar).
        # pi: en segundo plano dentro del servicio. efimero: nada encendido — cada orden
        # arranca un pi one-shot (memoria en el fichero de sesión; sesión nueva cada día),
        # responde en voz alta y muere. auto: herdr si puede; si no, pi en segundo plano.
        "backend": "auto",
        "autostart": True,  # el servicio la arranca y la vuelve a levantar si se cae
        # Extensiones de pi extra para Nyx (nombre de paquete instalado con `pi install`, o ruta).
        # pi-web-access: buscar en internet y leer páginas. Las que no estén instaladas se omiten.
        "extensions": ["pi-web-access"],
        # Arrancar solo con lo necesario (estado de herdr + pi-herdr + voz), sin tus otras extensiones/skills.
        "isolated": True,
        "topology": "workspace",  # workspace propio (recomendado) o "tab" en el workspace actual
        # Ruta a pi-herdr (paquete o index.ts). "" = el instalado con `pi install`.
        "pi_herdr": "",
    },
    "tts": {
        "enabled": True,
        "key": "ctrl+0",  # leer el texto seleccionado (otra vez: callar). También por voz: «léeme esto»
        "model": "hf://gradium/phonon-40m-es",
        "voice": "Nerea",
        # copy: pulsa "copiar" (Ctrl+Insert) y lee el portapapeles (fiable en todas las apps)
        # primary: solo la selección primaria de Linux (sin pulsar nada; algunas apps no la actualizan)
        "selection": "copy",
        "quant": "q8_0",
        "max_chars": 4000,
        # Cómo debe sonar cada término (afinado a oído con la voz Nerea).
        "lexicon": {
            "git": "guit",
            "kubectl": "kiub ci ti el",
            "el CI/CD": "la integración continua",
            "del CI/CD": "de la integración continua",
            "al CI/CD": "a la integración continua",
            "CI/CD": "integración continua",
            "YAML": "yámal",
            "JSON": "yéison",
            "Claude": "clod",
            "docker compose": "dóker, compóus",
            "pipeline": "paip-láin",
            "pipelines": "paip-láins",
        },
    },
}


def docs_root() -> Path:
    """Carpeta de documentos del usuario (xdg-user-dir si está; si no, ~/Documents)."""
    docs = None
    if shutil.which("xdg-user-dir"):
        docs = subprocess.run(["xdg-user-dir", "DOCUMENTS"], capture_output=True, text=True).stdout.strip()
    return Path(docs or Path.home() / "Documents")


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def ensure_config() -> Path:
    if not CONFIG_PATH.exists():
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        if LEGACY_CONFIG.exists():
            shutil.copy(LEGACY_CONFIG, CONFIG_PATH)
            # config de un usuario anterior a esta versión: cuenta como preexistente y las dos
            # migraciones se evalúan YA (criterio 6: «al primer arranque»); el marcador lo pone cada una
            for migrar in (migrate_orders_enabled, migrate_log_transcripts):
                for msg in migrar(CONFIG_DIR):
                    log("[migración]", msg)
        else:
            shutil.copy(EXAMPLE_PATH, CONFIG_PATH)
            # la crea esta versión: no es preexistente (spec 010, M5; spec 031, M2)
            mark_orders_migrated(CONFIG_DIR)
            mark_log_migrated(CONFIG_DIR)
    return CONFIG_PATH


def _marcar(cfg_dir: Path, marcador: str) -> None:
    """Deja el marcador de una migración. Silencioso ante OSError: lo peor que ocurre sin él es
    volver a evaluar en el próximo arranque."""
    try:
        (cfg_dir / marcador).touch()
    except OSError:
        pass


def mark_orders_migrated(cfg_dir: Path) -> None:
    """Marcador de «la migración de [orders] enabled ya evaluó esta config»."""
    _marcar(cfg_dir, ORDERS_MIGRATED_MARKER)


def mark_log_migrated(cfg_dir: Path) -> None:
    """Marcador de «la migración de [log] transcripts ya evaluó esta config»."""
    _marcar(cfg_dir, LOG_MIGRATED_MARKER)


def _migrar_bool(cfg_dir: Path, section: str, key: str, marcador: str, motivo: str, escribir) -> list[str]:
    """El esqueleto de las dos migraciones de una clave booleana ([orders] enabled, [log] transcripts):
    una config PREEXISTENTE sin la clave recibe `key = true` por medio de `escribir(value, path)` (el
    escritor que conserva comentarios y formato; la sección se crea si falta). Si la clave ya está, a
    cualquier valor, no se toca. Devuelve un mensaje por cada cosa hecha (para log y doctor; `motivo`
    cierra el de éxito); ante fallo no deja marcador: se reintenta en el próximo arranque. Vive aquí
    y no en migrate para que ensure_config() pueda evaluar la config legacy sin import circular."""
    path = cfg_dir / "config.toml"
    if not path.exists() or (cfg_dir / marcador).exists():
        return []  # sin config la creará esta versión (y se marca); con marcador, ya evaluada
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
        if isinstance(data.get(section), dict) and key in data[section]:
            _marcar(cfg_dir, marcador)
            return []
        escribir(True, path=path)
    except (OSError, ValueError) as e:  # TOMLDecodeError y UnicodeError son ValueError
        return [f"config.toml: no pude fijar [{section}] {key} = true ({e}); nada se ha perdido"]
    _marcar(cfg_dir, marcador)
    return [f"config.toml: [{section}] {key} = true ({motivo})"]


def migrate_orders_enabled(cfg_dir: Path) -> list[str]:
    """Hasta ahora «sin clave» valía true; con la spec 010 pasa a significar dictar, así que una
    config PREEXISTENTE sin la clave recibe «enabled = true»: quien ya usaba nyx conserva las órdenes."""
    return _migrar_bool(cfg_dir, "orders", "enabled", ORDERS_MIGRATED_MARKER,
                        "config anterior sin la clave: conservas las órdenes", set_orders_enabled)


def migrate_log_transcripts(cfg_dir: Path) -> list[str]:
    """Spec 031, M2 (#35): hasta ahora el log guardaba todo lo dictado; con esta versión es opt-in,
    así que una config PREEXISTENTE sin la clave recibe «transcripts = true»: quien minaba el log
    no pierde el flujo."""
    return _migrar_bool(cfg_dir, "log", "transcripts", LOG_MIGRATED_MARKER,
                        "config anterior sin la clave: sigues guardando el texto en el log; ponlo a false para no guardarlo",
                        partial(set_bool_key, "log", "transcripts"))


def load() -> dict:
    ensure_config()
    with open(CONFIG_PATH, "rb") as f:
        user = tomllib.load(f)
    cfg = _merge(DEFAULTS, user)
    cfg["log"] = _fijar_log(cfg)
    cfg["dictado"] = _fijar_dictado(cfg.get("dictado"))
    return cfg


def _fijar_log(cfg: dict) -> dict:
    """La sección `[log]` que devuelve load(): un dict NUEVO (nunca el de DEFAULTS, que _merge copia
    superficialmente) con el nivel y `transcripts` que rigen (los que _fijar_nivel y _fijar_transcripts
    acaban de poner en vigor). Una sección que no sea una tabla (`log = "debug"`, `[[log]]`) cuenta
    como ausente —rigen info y false— y una línea warn dice qué pasó: load() no cae."""
    seccion = cfg.get("log")
    if not isinstance(seccion, dict):
        log("[log] no es una tabla de la config (¿`log = …` o `[[log]]` en vez de `[log]`?); rige info", level="warn")
        seccion = {}
    # lo que rige, no lo que estaba escrito
    return {**seccion, "level": _fijar_nivel(seccion.get("level", "info")),
            "transcripts": _fijar_transcripts(seccion.get("transcripts"))}


def _fijar_dictado(seccion) -> dict:
    """La sección `[dictado]` que devuelve load() (spec #41, M7): un dict NUEVO —nunca el de DEFAULTS, que
    _merge copia superficialmente— con lo que rige. Sin clave, el defecto y sin aviso. Una sección que no sea
    una tabla cuenta como ausente; `en_vivo` solo admite bool; `pausa_ms` un número finito en 150–1000,
    `max_frase_s` uno finito de 1 o más (con un piso menor ninguna frase llega a las 8 ventanas mínimas del
    recortador: «no se ha oído nada» siempre) y `umbral_vad` uno en 0.1–0.9: cualquier otra cosa rige el
    defecto y lo dice en el log (una línea warn, como [log])."""
    if not isinstance(seccion, dict):
        log("[dictado] no es una tabla de la config (¿`dictado = …` o `[[dictado]]` en vez de `[dictado]`?); rigen los defectos",
            level="warn")
        seccion = {}
    d = DEFAULTS["dictado"]
    en_vivo = seccion.get("en_vivo", d["en_vivo"])
    if not isinstance(en_vivo, bool):
        log(f"[dictado] en_vivo = {en_vivo!r} no vale (true | false); rige {str(d['en_vivo']).lower()}", level="warn")
        en_vivo = d["en_vivo"]
    return {**seccion, "en_vivo": en_vivo,
            "pausa_ms": _fijar_numero("pausa_ms", seccion.get("pausa_ms", d["pausa_ms"]), d["pausa_ms"],
                                      lambda v: 150 <= v <= 1000, "150–1000"),
            "max_frase_s": _fijar_numero("max_frase_s", seccion.get("max_frase_s", d["max_frase_s"]), d["max_frase_s"],
                                         lambda v: v >= 1 and math.isfinite(v), "1 o más"),
            "umbral_vad": _fijar_numero("umbral_vad", seccion.get("umbral_vad", d["umbral_vad"]), d["umbral_vad"],
                                        lambda v: 0.1 <= v <= 0.9, "0.1–0.9")}


def _fijar_numero(clave: str, valor, defecto, vale, rango: str):
    """Una clave numérica de `[dictado]`: el valor si es un número (no bool) que cumple `vale`; si no, el
    defecto y una línea warn con el rango. inf y nan no son configuración: el que los deje pasar se los
    encuentra `int()` en cada pulsación."""
    if isinstance(valor, (int, float)) and not isinstance(valor, bool) and vale(valor):
        return valor
    log(f"[dictado] {clave} = {valor!r} no vale ({rango}); rige {defecto}", level="warn")
    return defecto


def _fijar_nivel(valor) -> str:
    """Pone en vigor `[log] level` (LOG_LEVEL) y devuelve el nivel efectivo. Sin distinguir
    mayúsculas ni espacios; cualquier otra cosa rige info y lo dice en el log (una línea warn:
    pasa el filtro que acaba de fijar)."""
    global LOG_LEVEL
    nivel = valor.strip().lower() if isinstance(valor, str) else ""
    if nivel in _RANK:
        LOG_LEVEL = nivel
    else:
        LOG_LEVEL = "info"
        log(f"[log] level = {valor!r} no vale (debug | info | warn | error); rige info", level="warn")
    return LOG_LEVEL


def _fijar_transcripts(valor) -> bool:
    """Pone en vigor `[log] transcripts` (LOG_TRANSCRIPTS) y devuelve el valor efectivo. Solo vale un
    bool. Sin la clave rige false en silencio: es el estado de toda instalación nueva (el ejemplo trae
    la línea comentada). Cualquier otra cosa ("true", 1) rige false y lo dice en el log —una línea warn,
    igual que el nivel— porque quien la escribió cree que lo tiene activado."""
    global LOG_TRANSCRIPTS
    if isinstance(valor, bool):
        LOG_TRANSCRIPTS = valor
    else:
        LOG_TRANSCRIPTS = False
        if valor is not None:
            log(f"[log] transcripts = {valor!r} no vale (true | false); rige false", level="warn")
    return LOG_TRANSCRIPTS


# ------------------------------------------------ escritor de claves booleanas sección.clave (spec 010, M3; spec 031, M2)
_HEADER = re.compile(r"\s*\[[^\]]*\]\s*(?:#.*)?")  # [seccion] / [[tabla]] / [a.b], con comentario final


def _name(name: str) -> str:
    """Identificador TOML tal como se escribe: desnudo o entre comillas simples/dobles (la entrada
    ya es TOML válido, así que unas comillas desemparejadas no pueden colar)."""
    return rf'["\']?{re.escape(name)}["\']?'


def _sin_clave(data: dict, section: str, key: str) -> dict:
    """El documento parseado sin la única clave que el escritor puede cambiar (una [sección] que
    quedaría vacía cuenta como ausente: la clave puede ser lo único que haya en ella)."""
    rest = {k: v for k, v in data.items() if k != section}
    if isinstance(data.get(section), dict):
        demas = {k: v for k, v in data[section].items() if k != key}
        if demas:
            rest[section] = demas
    return rest


def set_bool_key(section: str, key: str, value: bool, path: Path | None = None) -> bool | None:
    """Cambia la clave booleana `[section] key` en el fichero de config reescribiendo SOLO esa
    clave: comentarios, orden, espaciado y demás claves quedan byte a byte idénticos. Escribe por
    la misma ruta que lee nyx, a través de symlinks (el enlace sigue siéndolo). Devuelve el valor
    anterior (None si no había clave). Contrato: TOML inválido de entrada → TOMLDecodeError del
    parser; resultado que no sea TOML válido → TOMLDecodeError; resultado válido pero sin la clave
    al valor pedido, o con cualquier otra cosa cambiada → ValueError. En ningún caso se escribe nada."""
    path = CONFIG_PATH if path is None else path
    text = path.read_bytes().decode("utf-8")
    parsed = tomllib.loads(text)  # inválido → TOMLDecodeError, antes de tocar nada
    # la existencia de [section] la decide el parser, no una cabecera escaneada
    # (una línea «[section]» puede vivir dentro de una cadena del usuario)
    has_table = isinstance(parsed.get(section), dict)
    new = _rewrite_key(text, section, key, value, has_table)
    # NUNCA escribir algo que no sea TOML válido CON la clave al valor pedido (review #14, F1)
    try:
        result = tomllib.loads(new)
    except tomllib.TOMLDecodeError as e:
        raise tomllib.TOMLDecodeError(f"el resultado no sería TOML válido ({e}); no se ha escrito nada") from e
    if (not isinstance(result.get(section), dict) or result[section].get(key) is not value
            or _sin_clave(result, section, key) != _sin_clave(parsed, section, key)):  # nada más que la clave
        raise ValueError(f"no pude fijar [{section}] {key} = {str(value).lower()} sin estropear el fichero "
                         "(¿una línea con forma de la clave dentro de otro valor?); no se ha escrito nada")
    if new != text:
        path.write_bytes(new.encode("utf-8"))  # open(path, "wb"): sigue el symlink en vez de sustituirlo
    prev = parsed.get(section)
    return prev.get(key) if isinstance(prev, dict) else None


def set_orders_enabled(enabled: bool, path: Path | None = None) -> bool | None:
    """`[orders] enabled` con el escritor genérico: mismo contrato que set_bool_key. El valor anterior
    (None si no había clave: dictar) dice el sentido del cambio (R10)."""
    return set_bool_key("orders", "enabled", enabled, path)


def _rewrite_key(text: str, section: str, key: str, value: bool, has_table: bool) -> str:
    """`section.key = value` en el texto TOML tocando solo la línea de esa clave (su comentario
    inline y sus espacios se conservan)."""
    header = re.compile(rf'\s*\[\s*{_name(section)}\s*\]\s*(?:#.*)?')
    kline = re.compile(rf'(\s*{_name(key)}\s*=\s*)(true|false)(\s*(?:#.*)?)')
    dotted = re.compile(rf'(\s*{_name(section)}\s*\.\s*{_name(key)}\s*=\s*)(true|false)(\s*(?:#.*)?)')
    nl = "\r\n" if "\r\n" in text else "\n"
    out: list[str] = []
    root, ours, seen = True, False, False  # root: aún sin cabecera; ours: bajo [seccion]
    at = None  # dónde iría la clave si falta: justo bajo la cabecera de la sección
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        end = line[len(body):]  # el salto de línea, antes de tocar body (su longitud cambia)
        if _HEADER.fullmatch(body):
            root, ours = False, bool(header.fullmatch(body))
            if ours:
                at = len(out) + 1
        else:
            pat = kline if ours else dotted if root else None  # en otra sección, key = … es de ella
            if pat and (m := pat.fullmatch(body)):
                body, seen = f"{m[1]}{str(value).lower()}{m[3]}", True
        out.append(body + end)
    if seen:
        return "".join(out)
    value = str(value).lower()
    # sin cabecera utilizable, o la tabla solo existe por subtablas/inline: se crea al final
    # (el original queda como prefijo exacto)
    if at is None or not has_table:
        text = "".join(out)
        if text and not text.endswith("\n"):
            text += nl
        sep = nl if text.strip() else ""  # línea en blanco de separación si el fichero tiene contenido
        return f"{text}{sep}[{section}]{nl}{key} = {value}{nl}"
    if not out[at - 1].endswith("\n"):  # cabecera final sin salto: la clave entra en su propia línea
        out[at - 1] += nl
    out.insert(at, f"{key} = {value}{nl}")
    return "".join(out)


# ------------------------------------------------------------------------- log (spec 031, M3/M4)
LEVELS = ("debug", "info", "warn", "error")  # de más a menos detalle
_RANK = {nivel: i for i, nivel in enumerate(LEVELS)}
LOG_LEVEL = "info"  # el mínimo que se escribe; load() lo fija desde [log] level (antes de load(): info)
LOG_TRANSCRIPTS = False  # ¿el log lleva el texto dictado o generado? load() lo fija desde [log] transcripts
LOG_MAX_BYTES = 1024 * 1024  # umbral de rotación: 1 MiB
LOG_ROTATE = False  # True solo en el proceso del servicio (app.run()): el único que rota
_log_file = None
_log_lock = threading.Lock()


def log(*parts, level: str = "info") -> None:
    """Imprime y guarda en el log una línea `AAAA-MM-DD HH:MM:SS NIVEL mensaje` (útil en Windows,
    donde nyx-gui no tiene consola). `level` filtra igual la salida y el fichero: lo que queda por
    debajo de LOG_LEVEL no se escribe en ninguno de los dos. Un nivel desconocido cuenta como info
    y se escribe tal cual (log() nunca lanza por lo que recibe)."""
    if _RANK.get(str(level).lower(), _RANK["info"]) < _RANK[LOG_LEVEL]:
        return
    msg = " ".join(str(p) for p in parts)
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {str(level).upper()} {msg}"
    try:
        with _log_lock:  # una línea cada vez: los hilos del servicio no intercalan medias líneas
            _imprimir(line)
            _escribir(line)
    except OSError:
        pass


def _imprimir(line: str) -> None:
    try:
        print(line, flush=True)
    except Exception:  # noqa: BLE001  (sin consola en pythonw)
        pass


def _escribir(line: str) -> None:
    """Una línea más en el fichero del log. OSError si no se puede.

    Dos modos, según LOG_ROTATE. El servicio guarda el handle (y rota al llegar al umbral).
    Cualquier otro ny —un CLI, el tray— abre en append, escribe y cierra en cada línea: nunca deja
    el fichero abierto (en Windows un fichero abierto no se puede renombrar: le bloquearía la
    rotación al servicio) ni escribe en el viejo tras una rotación (cada línea abre el camino
    actual). Si ya hay handle —el del servicio, o el sumidero de los tests— se escribe en él y no
    se abre nada."""
    global _log_file
    if _log_file is None:
        if not LOG_ROTATE:
            with _abrir() as f:
                f.write(line + "\n")
            return
        _log_file = _abrir()
    if LOG_ROTATE and _tamano(_log_file) >= LOG_MAX_BYTES:  # sin leer el fichero: fstat del handle
        _rotar()
    _log_file.write(line + "\n")


def _abrir():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    return open(LOG_PATH, "a", encoding="utf-8", buffering=1)


def _tamano(f) -> int:
    """Lo que pesa el fichero de `f`; 0 si no se puede saber (un doble sin fd, un handle cerrado)."""
    try:
        return os.fstat(f.fileno()).st_size
    except (OSError, AttributeError, ValueError):
        return 0


def _rotar() -> None:
    """nyx.log pasa a ser nyx.log.1 (reemplazando al anterior) y se sigue escribiendo en un nyx.log
    nuevo. Si el reemplazo no se puede (OSError; en Windows, otro ny con el fichero abierto justo
    en ese instante) se reabre el mismo y se sigue sin rotar: la línea no se pierde y el servicio
    sigue; se reintenta en la siguiente."""
    global _log_file
    _log_file, viejo = None, _log_file  # None ya: si reabrir falla, la siguiente línea lo reintenta
    viejo.close()
    try:
        os.replace(LOG_PATH, LOG_PATH.with_name(LOG_PATH.name + ".1"))
    except OSError:
        pass
    _log_file = _abrir()


def ocultar(msg: str, *textos: str) -> str:
    """Spec 031, M2: con `[log] transcripts = false`, cada `texto` (el dictado, la orden, la respuesta)
    que aparezca en `msg` pasa a «…» — para las líneas de error o aviso cuyo mensaje puede llevarlo
    dentro (el str(e) del procesado de un dictado, la salida de herdr o de pi). Con true, `msg` tal
    cual. Solo palabras enteras (un dictado «a» no toca ValueError), cada texto es literal y los más
    largos primero («hola mundo» antes que «hola»); los vacíos no cuentan."""
    if LOG_TRANSCRIPTS:
        return msg
    for texto in sorted((t for t in textos if t), key=len, reverse=True):
        msg = re.sub(rf"(?<!\w){re.escape(texto)}(?!\w)", "«…»", msg)
    return msg
