"""`nyx doctor`: comprueba el equipo, función a función, y dice cómo arreglar lo que falte.

✘ = rompe algo básico (dictar, pegar, leer en voz alta, transcribir) · ! = opcional o mejorable.
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import time
from collections.abc import Callable
from pathlib import Path

from . import __version__, config
from .audio import DICTATION_TEST_S
from .tts import CARGANDO, DESACTIVADA, ESTADOS_VOZ, FALLIDA, LISTA, NO_PEDIDA

OK, WARN, BAD = "✔", "!", "✘"


class Report:
    def __init__(self):
        self.problems = 0
        self.warnings = 0

    def section(self, title: str):
        print(f"\n{title}")

    def ok(self, what, detail=""):
        self._line(OK, what, detail)

    def warn(self, what, detail=""):
        self.warnings += 1
        self._line(WARN, what, detail)

    def bad(self, what, detail=""):
        self.problems += 1
        self._line(BAD, what, detail)

    @staticmethod
    def _line(mark, what, detail):
        print(f"  {mark} {what}" + (f" — {detail}" if detail else ""))


def _pkg_hint(arch: str, debian: str, fedora: str = "") -> str:
    """Nombre del paquete según la distro detectada."""
    try:
        ids = Path("/etc/os-release").read_text()
    except OSError:
        ids = ""
    if any(x in ids for x in ("arch", "cachyos", "manjaro", "endeavouros")):
        return f"sudo pacman -S {arch}"
    if any(x in ids for x in ("debian", "ubuntu")):
        return f"sudo apt install {debian}"
    if "fedora" in ids and fedora:
        return f"sudo dnf install {fedora}"
    return f"instala {arch}"


def _typelib(name: str) -> bool:
    dirs = ["/usr/lib/girepository-1.0", "/usr/lib64/girepository-1.0",
            "/usr/lib/x86_64-linux-gnu/girepository-1.0", "/usr/lib/aarch64-linux-gnu/girepository-1.0"]
    dirs += [d for d in os.environ.get("GI_TYPELIB_PATH", "").split(":") if d]
    return any(Path(d, name).exists() for d in dirs)


def _doctor_orders(r: Report, oc: dict) -> None:
    """Las líneas de la sección de órdenes (el título lo pone _doctor_modo) — aparte para poder
    testearla sin levantar todo el doctor. OJO: choose_backend, con backend herdr o auto, puede
    ARRANCAR un herdr server como efecto colateral: solo se llama en modo órdenes."""
    from . import orders as o
    from .orders import Orchestrator, _ext_file, _pi_herdr_path, choose_backend

    kind, reason = choose_backend(oc)
    if kind is None:
        r.warn("no disponible", reason)
        return
    if kind == "pi":
        r.ok("pi en segundo plano (sin herdr)", "funciona igual, pero sin paneles ni avisos de tus agentes de herdr")
        return
    if kind == "efimero":
        r.ok("pi efímero", "arranca con cada orden; memoria en el fichero de sesión")
        return
    r.ok("herdr + pi", "en su propio workspace; vigila a tus agentes con pi-herdr")
    if o._SERVER_STARTED_BY_NYX:  # choose_backend puede arrancar el server como efecto colateral (D5)
        r.ok("herdr server arrancado por nyx", "estará en marcha aunque cierres todas las terminales")
    pkg = _pi_herdr_path(oc)  # la misma ruta que usa la orquestadora (orders.py)
    if _ext_file(pkg):
        r.ok(f"pi-herdr: {pkg}")
    else:
        r.warn("pi-herdr no encontrado: sin avisos de agentes", "pi install github:kcurtet/pi-herdr")
    st = Orchestrator(oc).status()
    if st:
        r.ok(f"{oc['agent']} en marcha ({st})", f"dile «{oc['agent'].capitalize()}, …»")
    else:
        r.warn(f"{oc['agent']} no está en marcha", "el servicio la arranca solo; o: nyx agent")


def _modo_activo(st: dict | None, cfg: dict) -> str:
    """El modo que aplica el doctor (spec 010, R8): el que publica el servicio en su status
    («mode», M4) y, sin servicio o con un servicio anterior a #16 que no lo publica, el del flag
    de la config (D2). La misma regla que `nyx mode` (nyx.app.active_mode), con el status que el
    doctor ya ha leído. Un «mode» desconocido no se interpreta: config."""
    modo = (st or {}).get("mode")
    return modo if modo in config.MODOS else config.mode_name(cfg["orders"]["enabled"])


def _doctor_modo(r: Report, cfg: dict, st: dict | None) -> None:
    """Sección «Modo» y, solo en órdenes, la de órdenes — aparte para poder testearla. En dictar no
    se evalúa NADA de órdenes (D3): ni which("pi")/herdr, ni el agente. Dictar es el modo por
    defecto (D5), no un aviso: la línea es ✔ en los dos modos."""
    modo = _modo_activo(st, cfg)
    r.section("Modo")
    if modo == config.DICTAR:
        r.ok(config.DICTAR, "solo dictado: las órdenes por voz están desactivadas "
                            f"(`nyx mode {config.ORDENES}` las activa)")
        return
    r.ok(config.ORDENES, f"con órdenes por voz: lo que empiece por la palabra de activación va al agente "
                         f"(`nyx mode {config.DICTAR}` vuelve a solo dictado)")
    oc = cfg["orders"]
    r.section(f"{oc['agent'].capitalize()} (órdenes por voz)")
    _doctor_orders(r, oc)


# ------------------------------------------------------------------ prueba de dictado (`nyx doctor --test`, spec 031 M8)
def _carga_cublas12() -> bool:
    """Si carga cuBLAS 12, lo que faster-whisper necesita para usar la GPU."""
    try:
        import ctypes

        ctypes.CDLL("cublas64_12.dll" if config.IS_WINDOWS else "libcublas.so.12")
        return True
    except OSError:
        return False


def _nvidia_sin_cuda() -> bool:
    """Hay una NVIDIA en el equipo y el dictado no la usa: ctranslate2 ve dispositivos CUDA pero
    no carga cuBLAS 12, o no ve ninguno y hay driver (/proc/driver/nvidia/version, Linux) o nvidia-smi."""
    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() > 0:
            return not _carga_cublas12()
    except Exception:  # noqa: BLE001  (faster-whisper no carga: la sección «Dictado» dice el motivo)
        pass
    return Path("/proc/driver/nvidia/version").exists() or bool(shutil.which("nvidia-smi"))


RTF_TIEMPO_REAL = 1.0  # RTF = transcripción / grabación; por encima, más lento que el tiempo real


def _lento(rtf: float) -> bool:
    """Más lento que el tiempo real: la línea de la prueba es un aviso, no un ✔."""
    return rtf > RTF_TIEMPO_REAL


def _una_linea(texto) -> str:
    """Un informe es una línea por resultado: los saltos de línea y las corridas de espacios, fuera."""
    return " ".join(str(texto).split())


def _consejo_rtf(rtf: float, device: str, nvidia_sin_cuda: bool) -> str:
    """El consejo tras la prueba: a tiempo real o mejor → «bien»; si no, el arreglo más probable:
    hay una NVIDIA sin usar → el extra [cuda]; va en CPU → probar `small`; y con la GPU ya en uso
    y lenta, mirar quién más la usa."""
    if not _lento(rtf):
        return "bien"
    if device != "cuda":
        return "instala el extra [cuda] para usar la NVIDIA" if nvidia_sin_cuda else 'va en CPU: prueba [stt] model = "small"'
    return "más lenta que el tiempo real con la GPU: mira si otro programa la está usando"


SIN_SERVICIO = "el servicio no está en marcha: systemctl --user start nyx  (o ejecuta `nyx`) y repite"


def _doctor_prueba(r: Report, st: dict | None) -> None:
    """La prueba de dictado por el camino real: el micrófono y el modelo residente del servicio
    (comando de control «dictation-test», nyx.app). `st` es el status que el doctor ya ha leído:
    con el servicio parado (None) no manda a hablar —el doctor acaba de decir «no está en marcha»—.
    Si no, avisa antes de enviarlo y espera sin plazo (la carga del modelo puede tardar). Con una
    respuesta que no es un resultado o con el micrófono caído: un aviso con el motivo, nunca un
    traceback. El texto solo sale por pantalla: al log lo manda el servicio, según [log] transcripts."""
    from .hotkey import send_command

    if st is None:
        r.warn("prueba de dictado", SIN_SERVICIO)
        return
    print(f"\n▶ prueba de dictado: habla ahora, {DICTATION_TEST_S:g} s…", flush=True)
    try:
        respuesta = send_command("dictation-test", timeout=None)
    except OSError:  # vivía en el status y cayó antes de llegar el comando
        r.warn("prueba de dictado", SIN_SERVICIO)
        return
    if respuesta == "unknown":  # un servicio de la versión anterior no conoce el comando
        r.warn("prueba de dictado", "el servicio en marcha es de una versión anterior (responde «unknown»): reinícialo y repite")
        return
    try:
        res = json.loads(respuesta)
    except ValueError:
        res = None
    if not isinstance(res, dict) or "ok" not in res:  # no es JSON («error: …», basura) o no es el contrato
        r.warn("prueba de dictado", _una_linea(respuesta))
        return
    if not res["ok"]:
        r.warn("prueba de dictado", _una_linea(res.get("error", respuesta)))
        return
    try:
        lenta, que, detalle = _linea_de_la_prueba(res)
    except (KeyError, TypeError, ValueError):  # falta una clave del contrato, o un valor no es del tipo
        r.warn("prueba de dictado", f"respuesta sin el contrato del comando: {_una_linea(respuesta)}")
        return
    (r.warn if lenta else r.ok)(que, detalle)


def _linea_de_la_prueba(res: dict) -> tuple[bool, str, str]:
    """(lenta, qué, detalle): la línea del informe con el resultado del servicio. KeyError si falta
    una clave, TypeError o ValueError si un valor no es del tipo: lo cuida _doctor_prueba."""
    text, rtf, device = res["text"], res["rtf"], res["device"]
    rec_s, t_s = res["record_s"], res["transcribe_s"]
    if not text:
        return False, "prueba de dictado", f"no he oído nada · grabación {rec_s:.2f} s · transcripción {t_s:.2f} s"
    # la NVIDIA sin usar solo importa para el consejo de una prueba lenta en CPU; dlopen de cuBLAS y
    # which(nvidia-smi) los pagó ya la sección «Dictado»: no se repiten en cada prueba
    nvidia_sin_cuda = _nvidia_sin_cuda() if _lento(rtf) and device != "cuda" else False
    detalle = (f"grabación {rec_s:.2f} s · transcripción {t_s:.2f} s en {device} · «{_una_linea(text)}» · "
               f"{_consejo_rtf(rtf, device, nvidia_sin_cuda)}")
    return _lento(rtf), f"prueba de dictado — RTF {rtf:.2f}", detalle


def _status_con_arranque(r: Report, settle: float = 2.0) -> dict | None:
    """Status del servicio esperando el arranque: tras `systemctl --user restart` la
    unidad está activa ~1 s antes de que el socket de control acepte pings, y el
    doctor veía «no está en marcha» en ese hueco (#9). None = caída de verdad."""
    from .hotkey import is_running, send_command

    fin = time.monotonic() + settle
    while True:
        if is_running():
            try:
                return json.loads(send_command("status"))
            except (OSError, ValueError):
                r.ok("en marcha")  # responde pings aunque no dé status: no está caída
                return {}
        if time.monotonic() >= fin:
            r.warn("no está en marcha", "systemctl --user start nyx  (o ejecuta `nyx`)")
            return None
        time.sleep(0.2)


def _ultimo_error_tts() -> str:
    """El último fallo del TTS del log, recortado — el porqué sin abrir el fichero."""
    try:
        lineas = config.LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "sin detalle en el log"
    for line in reversed(lineas):
        if "[tts] no disponible:" in line:
            return line.split("no disponible:", 1)[1].strip()[:200]
        if "[tts] la voz no ha terminado de cargar" in line:  # venció el tope de carga (#18): el motivo es la línea entera
            return line.split("[tts] ", 1)[1].strip()[:200]
    return "sin detalle en el log"


def _estado_de_la_voz(st: dict) -> str:
    """El estado de la voz que publica el servicio (nyx.tts.ESTADOS_VOZ, spec 010 R8): se carga
    bajo demanda, así que «no pedida» es lo normal tras el arranque y no un fallo. Un servicio de
    la versión anterior no publica «tts_state»: se deduce de sus campos viejos (tts_ready = lista;
    tts_loading = cargando; GPU libre = no pedida, que también se cargaba al pedirla; el resto,
    fallida). Con los campos viejos a solas no se distinguía «no pedida» de «cargando»."""
    estado = st.get("tts_state")
    if estado in ESTADOS_VOZ:
        return estado
    if st.get("tts_ready"):
        return LISTA
    if st.get("gpu_free"):
        return NO_PEDIDA
    return CARGANDO if st.get("tts_loading") else FALLIDA


def _resumen_voz(st: dict) -> str:
    """La voz en la línea «Servicio»: lo mismo que la sección «Leer en voz alta», en corto."""
    return {LISTA: "lista", CARGANDO: "cargando", NO_PEDIDA: "bajo demanda (se carga al pedirla)",
            FALLIDA: "no disponible", DESACTIVADA: "desactivada"}[_estado_de_la_voz(st)]


def _doctor_voz(r: Report, cfg: dict, st: dict | None) -> None:
    """Sección «Leer en voz alta» — aparte para poder testearla. `st` es el status vivo del
    servicio: el veredicto es su estado de la voz (_estado_de_la_voz), que solo da quien la ha
    pedido; `import ptts` solo comprueba la librería y daba ✔ con el modelo caído (#8)."""
    r.section("Leer en voz alta")
    if not cfg["tts"]["enabled"]:
        r.warn("desactivado", "[tts] enabled = true")
        return
    try:
        import ptts  # noqa: F401
    except Exception as e:  # noqa: BLE001
        r.bad("ptts no instalado", str(e))
    else:
        voz = f"voz phonon · {cfg['tts']['voice']} · tecla {cfg['tts']['key']} (o «léeme esto»)"
        if st:  # el servicio está y publica su estado: es el veredicto
            estado = _estado_de_la_voz(st)
            if estado == LISTA:
                r.ok(voz)
            elif estado == CARGANDO:
                r.warn(voz, "cargando: vuelve a lanzar doctor en unos segundos")
            elif estado == NO_PEDIDA:  # carga bajo demanda: se cargará la primera vez que se pida
                r.ok(voz, "carga bajo demanda: se cargará la primera vez que la pidas")
            elif estado == DESACTIVADA:
                r.warn("desactivada en el servicio", "[tts] enabled = false")
            else:
                r.bad("la voz no carga", f"{_ultimo_error_tts()} · log: {config.LOG_PATH}")
        elif st is not None:  # viva pero sin status: no hay veredicto en caliente
            r.warn(voz, "status incompleto: voz no comprobada en caliente")
        else:  # sin servicio no se puede saber: no inventar un ✔
            r.warn(voz, "sin servicio en marcha: estado real no comprobado")
    _doctor_salida_audio(r)


def _doctor_salida_audio(r: Report) -> None:
    """Salida de audio del «Leer en voz alta» — aparte para testearla sin hardware."""
    try:
        import sounddevice as sd

        r.ok(f"salida de audio: {sd.query_devices(kind='output')['name']}")
    except Exception as e:  # noqa: BLE001
        r.warn("sin salida de audio", str(e))


def _tamano_log() -> str:
    """Lo que pesa nyx.log, en KiB o MiB (un decimal si no es entero); 0 KiB si aún no existe."""
    try:
        n = config.LOG_PATH.stat().st_size
    except OSError:
        n = 0
    mib = config.LOG_MAX_BYTES  # el mismo umbral que rota el servicio
    if n >= mib:
        return f"{round(n / mib, 1):g} MiB"
    return f"{round(n / 1024, 1):g} KiB"


def _linea_log() -> str:
    """La línea del log del doctor (spec 031, M5): ruta, tamaño, nivel y si guarda transcripciones —
    el nivel y el flag efectivos (los que load() puso en vigor), no lo que el fichero diga."""
    return (f"log:    {config.LOG_PATH} · {_tamano_log()} · nivel {config.LOG_LEVEL} · "
            f"transcripciones: {'sí' if config.LOG_TRANSCRIPTS else 'no'}")


def doctor(prueba: Callable[[Report, dict | None], None] | None = None) -> int:
    """`nyx doctor` (`--test`: `prueba` es la prueba de dictado por el servicio, `_doctor_prueba`, que
    añade su línea al informe; sin ella, solo el diagnóstico). Devuelve el código de salida: 1 si hay
    problemas, 0 si solo avisos o nada."""
    r = Report()
    from .migrate import run as migrate_run

    migrado = migrate_run()  # antes de cargar la config: no crear rutas nuevas vacías
    cfg = config.load()
    linux = config.IS_LINUX
    wl = bool(os.environ.get("WAYLAND_DISPLAY"))
    session = os.environ.get("XDG_SESSION_TYPE", "") or ("windows" if config.IS_WINDOWS else "?")
    print(f"nyx {__version__} · Python {platform.python_version()} · {platform.system()} {platform.release()}"
          f" · {session} {os.environ.get('XDG_CURRENT_DESKTOP', '')}".rstrip())
    print(f"  config: {config.ensure_config()}")
    print(f"  {_linea_log()}")
    for m in migrado:
        print(f"  migrado: {m}")

    # ------------------------------------------------------------- servicio
    r.section("Servicio")
    st = _status_con_arranque(r)  # dict: viva (vacío si no da status) · None: caída
    if st:
        r.ok(f"en marcha (nyx {st.get('version')})",
             f"Whisper {'listo en ' + str(st.get('stt_device')) if st.get('stt_ready') else 'cargando'}"
             f" · voz {_resumen_voz(st)}")

    # -------------------------------------------------------------- dictado
    r.section("Dictado")
    try:
        import ctranslate2

        n = ctranslate2.get_cuda_device_count()
        if n:
            if _carga_cublas12():
                r.ok(f"Whisper en GPU ({n} CUDA)")
            else:
                r.warn("GPU detectada pero sin cuBLAS 12", "reinstala con el extra [cuda]; mientras, usará CPU")
        else:
            r.warn("sin GPU CUDA", 'usará CPU (más lento); si va lento: [stt] model = "small"')
    except Exception as e:  # noqa: BLE001
        r.bad("faster-whisper no carga", str(e))
    try:
        import sounddevice as sd

        r.ok(f"micrófono: {sd.query_devices(kind='input')['name']}")
    except Exception as e:  # noqa: BLE001
        r.bad("sin micrófono utilizable", f"{e} · {_pkg_hint('portaudio', 'libportaudio2', 'portaudio') if linux else ''}")

    if config.IS_WINDOWS:
        r.ok("tecla global con pynput")
    else:
        try:
            import evdev

            readable = sum(1 for p in evdev.list_devices() if _can_open(evdev, p))
            if readable:
                r.ok(f"tecla global: {readable} dispositivos de entrada legibles ({cfg['hotkey']['key']})")
            else:
                r.bad("no puedo leer el teclado", "sudo usermod -aG input $USER y vuelve a iniciar sesión")
            from .hotkey import ctrl_key_names, xkb_options

            opts = xkb_options()
            remap = [o for o in opts if o.startswith(("ctrl:", "caps:"))]
            if remap:
                keys = ", ".join(sorted(ctrl_key_names(opts, cfg["hotkey"].get("ctrl_keys"))))
                r.ok(f"opciones de teclado {remap}", f"en los atajos, Ctrl = {keys}")
        except ImportError:
            r.bad("python-evdev no instalado", _pkg_hint("python-evdev", "python3-evdev", "python3-evdev"))

    # ---------------------------------------------------- pegar en el cursor
    if config.IS_WINDOWS:
        r.ok("pegar: portapapeles + Ctrl+V")
    else:
        if not wl and not os.environ.get("DISPLAY"):
            r.warn("no hay sesión gráfica (ni WAYLAND_DISPLAY ni DISPLAY)")
        elif wl and shutil.which("wl-copy"):
            r.ok("portapapeles: wl-clipboard")
        elif not wl and (shutil.which("xclip") or shutil.which("xsel")):
            r.ok("portapapeles: xclip/xsel")
        else:
            r.bad("sin herramienta de portapapeles", _pkg_hint("wl-clipboard" if wl else "xclip", "wl-clipboard" if wl else "xclip"))
        if os.access("/dev/uinput", os.W_OK):
            r.ok("teclado virtual (/dev/uinput) para pulsar Shift+Insert")
        elif shutil.which("ydotool") or (not wl and shutil.which("xdotool")):
            r.warn("/dev/uinput no escribible", "usaré ydotool/xdotool")
        else:
            r.bad("no puedo simular Shift+Insert", "ejecuta install.sh (regla udev de /dev/uinput) o instala ydotool")

    # ------------------------------------------------------- leer en voz alta
    _doctor_voz(r, cfg, st)

    # ------------------------------------------------------------ transcribir
    r.section("Transcribir")
    if shutil.which("ffmpeg"):
        r.ok("ffmpeg: ficheros de audio/vídeo y notas de voz")
    else:
        r.bad("sin ffmpeg: nyx transcribe y las notas de voz no funcionarán",
              _pkg_hint("ffmpeg", "ffmpeg", "ffmpeg-free") if linux else "winget install Gyan.FFmpeg")
    if linux:
        if shutil.which("parec"):
            r.ok("audio del sistema (nyx record --system/--both)")
        else:
            r.warn("sin parec: no se puede grabar el audio del PC", _pkg_hint("libpulse", "pulseaudio-utils", "pulseaudio-utils"))
    if cfg["notes"]["enabled"]:
        from .session import notes_dirs

        dirs = [d for d in notes_dirs(cfg["notes"], cfg["record"]) if Path(os.path.expanduser(d)).is_dir()]
        if dirs:
            r.ok(f"notas de voz: deja los audios en {', '.join(dirs)}")
        else:
            r.warn("notas de voz: ninguna carpeta vigilada existe", f"[notes] dirs = {cfg['notes']['dirs']}")

    # ------------------------------------------------------------- interfaz
    r.section("Interfaz")
    from .ui import available

    av = available()
    if av[0] != "none":
        r.ok(f"widget: {av[0]}")
    else:
        r.warn("sin widget", "instala gtk4-layer-shell + python-gobject (KDE/Sway/Hyprland) o tk")
    if cfg["tray"]["enabled"]:
        import importlib.util

        if importlib.util.find_spec("pystray") is None:
            r.warn("icono de bandeja: falta pystray", "reinstala nyx")
        elif linux and not (_typelib("AyatanaAppIndicator3-0.1.typelib") or _typelib("AppIndicator3-0.1.typelib")):
            r.warn("icono de bandeja: falta AppIndicator",
                   _pkg_hint("libayatana-appindicator", "gir1.2-ayatanaappindicator3-0.1", "libayatana-appindicator-gtk3"))
        else:
            r.ok("icono de bandeja")
    if linux:
        if shutil.which("notify-send"):
            r.ok("notificaciones (notify-send)")
        else:
            r.warn("sin notify-send: no verás avisos de notas de voz ni sesiones", _pkg_hint("libnotify", "libnotify-bin", "libnotify"))
        if not (shutil.which("kdialog") or shutil.which("zenity")):
            r.warn("sin kdialog/zenity: «Transcribir fichero…» usará un selector básico", _pkg_hint("zenity", "zenity", "zenity"))

    # ------------------------------------------------------- ver la pantalla
    r.section("Ver la pantalla (nyx look)")
    vc = cfg["vision"]
    try:
        import httpx

        tags = httpx.get(vc["url"].rstrip("/") + "/api/tags", timeout=2).json().get("models", [])
        names = {m.get("name", "") for m in tags} | {m.get("name", "").split(":")[0] for m in tags}
        if vc["model"] in names or vc["model"].split(":")[0] in names:
            r.ok(f"Ollama con {vc['model']}")
        else:
            r.warn(f"Ollama responde pero falta {vc['model']}", f"ollama pull {vc['model'].split(':')[0]}")
    except Exception:  # noqa: BLE001
        r.warn("Ollama no responde (opcional)", "instala Ollama y: ollama pull lfm3-omni")
    if linux and not any(shutil.which(t) for t in ("spectacle", "grim", "gnome-screenshot", "maim", "scrot")):
        r.warn("sin herramienta de captura", "instala spectacle (KDE), grim (wlroots) o gnome-screenshot")

    # ----------------------------------------------------------- modo (y Nyx solo en órdenes)
    _doctor_modo(r, cfg, st)

    # --------------------------------------------------------- LLM opcional
    if cfg["llm"]["enabled"]:
        r.section("Corrección con LLM")
        try:
            import httpx

            httpx.get(cfg["llm"]["url"], timeout=2)
            r.ok(f"Ollama responde en {cfg['llm']['url']}")
        except Exception as e:  # noqa: BLE001
            r.warn("Ollama no responde", str(e))

    if prueba is not None:
        prueba(r, st)

    print()
    if r.problems:
        print(f"{r.problems} problema(s) por resolver, {r.warnings} aviso(s).")
    elif r.warnings:
        print(f"Todo lo básico está listo. {r.warnings} aviso(s) sobre extras opcionales.")
    else:
        print("Todo listo.")
    return 1 if r.problems else 0


def _can_open(evdev, path) -> bool:
    try:
        evdev.InputDevice(path)
        return True
    except OSError:
        return False
