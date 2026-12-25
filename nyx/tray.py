"""Icono en la bandeja del sistema (`nyx tray`).

Proceso aparte del servicio: el widget usa GTK4 y AppIndicator usa GTK3, que no pueden
convivir en el mismo proceso. Habla con el servicio por el canal de control (status,
toggle, read, hush, transcribe…) y se cierra solo si el servicio desaparece.

Color del icono: gris = listo · rojo = grabando · azul = transcribiendo/cargando ·
morado = leyendo · ámbar apagado = GPU libre (modelos descargados) · naranja = sin servicio.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time

from . import config
from .hotkey import send_command

COLORS = {
    "idle": (142, 142, 147),
    "recording": (255, 69, 58),
    "busy": (10, 132, 255),
    "speaking": (191, 90, 242),
    "free": (200, 130, 50),
    "down": (255, 159, 10),
}
LABELS = {
    "idle": "lista",
    "recording": "grabando…",
    "busy": "trabajando…",
    "speaking": "leyendo en voz alta",
    "free": "GPU libre",
    "down": "sin servicio",
}
GIVE_UP_AFTER = 8.0  # s sin servicio → el tray se cierra (el servicio nuevo arranca otro)
ENTRADA_ORDENES = "Órdenes por voz"  # D1: la entrada marcable que conmuta el modo


def icon_image(state: str, size: int = 64):
    """Micrófono dibujado con Pillow sobre un círculo del color del estado."""
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((2, 2, size - 2, size - 2), fill=COLORS[state] + (255,))
    w = size
    white = (255, 255, 255, 255)
    # cápsula del micro
    d.rounded_rectangle((w * 0.38, w * 0.18, w * 0.62, w * 0.56), radius=int(w * 0.12), fill=white)
    # soporte en U
    d.arc((w * 0.28, w * 0.30, w * 0.72, w * 0.68), start=0, end=180, fill=white, width=max(2, w // 16))
    d.line((w * 0.5, w * 0.68, w * 0.5, w * 0.80), fill=white, width=max(2, w // 16))
    d.line((w * 0.38, w * 0.80, w * 0.62, w * 0.80), fill=white, width=max(2, w // 16))
    return img


def stamp_s(t: float) -> str:
    m, s = divmod(int(t), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def state_of(st: dict | None) -> str:
    if st is None:
        return "down"
    if st.get("recording") or st.get("session"):
        return "recording"
    if st.get("speaking"):
        return "speaking"
    if st.get("gpu_free"):  # antes que "modelo no listo": si no, free se pintaría azul busy
        return "free"
    if st.get("busy") or not st.get("stt_ready"):
        return "busy"
    return "idle"


def fetch_status() -> dict | None:
    try:
        return json.loads(send_command("status", timeout=3))
    except (OSError, ValueError):
        return None


def session_item_visible(status: dict | None) -> bool:
    """«Sesión nueva» (rotación a mano del backend efímero) solo cuando aplica: el status
    ya expone nyx.backend (spec 008, D7)."""
    return ((status or {}).get("nyx") or {}).get("backend") == "efimero"


def notify(title: str, body: str = "") -> None:
    if sys.platform.startswith("linux") and shutil.which("notify-send"):
        subprocess.Popen(["notify-send", "-a", "nyx", "-i", "audio-input-microphone", title, body])


def _aviso_de_fallo(exc: OSError) -> None:
    """Fallo del canal de control desde el tray (#5): timeout = nyx vivo pero ocupado
    (p. ej. «gpu» esperando una inferencia larga); el resto = no está en marcha."""
    if isinstance(exc, TimeoutError):  # socket.timeout es su alias desde Python 3.10
        notify("nyx no responde", "está ocupado con una operación larga — reintenta en un momento")
    else:
        notify("nyx no está en marcha")


def _aviso_de_cambio_fallido(r: str) -> None:
    """La respuesta del comando «mode» cuando no es ok, interpretada en UN solo sitio
    (config.interpretar_respuesta_mode, la misma que usa el CLI). Fuera del contrato se dice que
    no se sabe (nunca «no se ha cambiado nada» sin saberlo); con `persistido` tampoco, si la
    config sí se guardó (no se aplicó en caliente: reiniciar lo aplica)."""
    res = config.interpretar_respuesta_mode(r)
    if res.ok:
        return  # aplicado (o ya estaba): el menú lo dice el status
    if res.desconocido:
        notify("Órdenes por voz: cambio sin confirmar",
               f"nyx no confirma el cambio (respuesta: «{res.error}»); el modo real, en el menú o con nyx mode")
    elif res.persistido:
        notify("Órdenes por voz: guardado en la config, pero no aplicado",
               f"{res.error} — reinicia nyx para aplicarlo")
    else:
        notify("Órdenes por voz: no se ha cambiado nada", res.error)


def pick_files() -> list[str]:
    """Selector de ficheros nativo (kdialog/zenity en Linux, Tk en Windows)."""
    filt = "*.mp3 *.wav *.ogg *.opus *.oga *.m4a *.aac *.flac *.mp4 *.mkv *.webm *.mov"
    start = os.path.expanduser("~/Descargas") if os.path.isdir(os.path.expanduser("~/Descargas")) else os.path.expanduser("~")
    if shutil.which("kdialog"):
        r = subprocess.run(["kdialog", "--title", "Transcribir con nyx", "--multiple", "--separate-output",
                            "--getopenfilename", start, f"Audio y vídeo ({filt})"], capture_output=True, text=True)
        return [line for line in r.stdout.splitlines() if line.strip()]
    if shutil.which("zenity"):
        r = subprocess.run(["zenity", "--file-selection", "--multiple", "--separator=\n", "--title=Transcribir con nyx",
                            f"--filename={start}/", f"--file-filter=Audio y vídeo | {filt}"], capture_output=True, text=True)
        return [line for line in r.stdout.splitlines() if line.strip()]
    from tkinter import Tk, filedialog

    root = Tk()
    root.withdraw()
    files = list(filedialog.askopenfilenames(title="Transcribir con nyx", initialdir=start))
    root.destroy()
    return files


def open_path(path: str) -> None:
    if sys.platform == "win32":
        os.startfile(path)  # noqa: S606
    else:
        subprocess.Popen(["xdg-open", path])


def nyx_cmd(*args: str) -> list[str]:
    return [sys.executable, "-m", "nyx", *args]


def stop_service() -> None:
    """Para el servicio de systemd — y con él este icono (hijo del mismo cgroup).
    Avisa ANTES de parar: el kill del cgroup se comería una notificación posterior."""
    if not shutil.which("systemctl"):
        return
    notify("Parando nyx…", "arranca de nuevo: systemctl --user start nyx  (o reinicia la sesión)")
    time.sleep(0.3)  # margen para que el aviso llegue a pantalla antes del kill
    subprocess.Popen(["systemctl", "--user", "stop", "nyx"])


class Tray:
    """Lo que el icono sabe del servicio (el último status sondeado) y lo que hace al pulsar el
    menú. Sin pystray: `menu()` lo importa solo para construir el menú, así que los tests lo
    consultan sin display. `step()` es un sondeo; `run()` el bucle que lo repite."""

    def __init__(self) -> None:
        self.state = "down"
        self.status: dict | None = None
        self.last_ok = time.monotonic()  # del último status con respuesta; GIVE_UP_AFTER → cerrar

    # ------------------------------------------------------------------ lo que dice el status
    def up(self, _item=None) -> bool:
        return self.state != "down"

    def in_session(self, _item=None) -> bool:
        return bool((self.status or {}).get("session"))

    def no_session(self, _item=None) -> bool:
        return self.up() and not self.in_session()

    def en_ordenes(self, _item=None) -> bool:
        """El modo que publica el status (M4): no se relee la config."""
        return (self.status or {}).get("mode") == config.ORDENES

    def menu_nyx_visible(self, _item=None) -> bool:
        """El menú Nyx (estado del agente, reiniciar, panel, sesión nueva) solo en órdenes (D3),
        pintado por el `mode` del status y nunca por su bloque nyx: en dictar también lo hay
        tras una orden explícita (#17, M7)."""
        return self.en_ordenes()

    def title_text(self, _item=None) -> str:
        st = self.status
        if st and st.get("session"):
            return f"nyx · grabando sesión ({st['session']['kind']}) {stamp_s(st['session']['elapsed'])}"
        base = f"nyx · {LABELS[self.state]}"
        if st and st.get("stt_device"):
            base += f" ({st['stt_device']})"
        return base

    def speak_label(self, _item=None) -> str:
        st = self.status or {}
        return "Callar" if st.get("speaking") else f"Leer selección ({st.get('read_key', 'ctrl+;')})"

    def dictate_label(self, _item=None) -> str:
        st = self.status or {}
        if st.get("recording"):
            return "Terminar dictado"
        key = st.get("dictation_key", "").removeprefix("KEY_").replace("RIGHTCTRL", "Ctrl derecho")
        return f"Dictar ({key})" if key else "Dictar"

    def gpu_label(self, _item=None) -> str:  # spec 006: toggle dinámico según el modo
        st = self.status or {}
        return "Usar GPU (carga modelo)" if st.get("gpu_free") else "Liberar GPU"

    def nyx_label(self, _item=None) -> str:
        t = (self.status or {}).get("nyx") or {}
        if not t:
            return "Nyx"
        if t.get("backend") is None:
            return "Nyx · no disponible"
        state = {"idle": "lista", "working": "trabajando", "blocked": "esperando tu aprobación",
                 "done": "lista", None: "arrancando…"}.get(t.get("state"), t.get("state"))
        where = "herdr" if t["backend"] == "herdr" else "segundo plano"
        return f"Nyx · {state} ({where})"

    def nyx_in_herdr(self, _item=None) -> bool:
        return ((self.status or {}).get("nyx") or {}).get("backend") == "herdr"

    # ------------------------------------------------------------------ acciones del menú
    def send(self, cmd: str, report: bool = False) -> None:
        try:
            r = send_command(cmd)
            if report and r and r != "ok":
                notify("nyx", r)  # p. ej. "espera a que termine": el servicio rechazó (spec A5)
        except OSError as e:
            _aviso_de_fallo(e)

    def speak(self, _icon=None, _item=None) -> None:
        st = self.status or {}
        self.send("hush" if st.get("speaking") else "read")

    def transcribe(self, _icon=None, _item=None) -> None:
        def work():
            files = pick_files()
            if not files:
                return
            notify("Transcribiendo…", "\n".join(os.path.basename(f) for f in files))
            r = subprocess.run(nyx_cmd("transcribe", *files), capture_output=True, text=True)
            lines = [line for line in r.stderr.splitlines() if line.startswith(("✔", "✘"))]
            notify("Transcripción terminada" if r.returncode == 0 else "Transcripción con errores", "\n".join(lines)[:400])
            done = [line.split("→ ", 1)[1].split("  [")[0] for line in lines if line.startswith("✔") and "→ " in line]
            if len(done) == 1:
                open_path(done[0])

        threading.Thread(target=work, daemon=True).start()

    def agent_restart(self, _icon=None, _item=None) -> None:
        def work():
            r = subprocess.run(nyx_cmd("agent", "restart"), capture_output=True, text=True)
            notify("Nyx", (r.stdout or r.stderr).strip()[:300])
        threading.Thread(target=work, daemon=True).start()

    def nyx_focus(self, _icon=None, _item=None) -> None:
        if shutil.which("herdr"):
            subprocess.Popen(["herdr", "agent", "focus", "nyx"])

    def restart(self, _icon=None, _item=None) -> None:
        if shutil.which("systemctl"):
            subprocess.Popen(["systemctl", "--user", "restart", "nyx"])
            notify("Reiniciando nyx…")

    def record(self, *flags: str):
        def go(_icon=None, _item=None):
            r = subprocess.run(nyx_cmd("record", *flags), capture_output=True, text=True)
            if r.returncode != 0:
                notify("No se pudo grabar", (r.stderr or r.stdout).strip()[:300])
        return go

    def record_stop(self, _icon=None, _item=None) -> None:
        def work():
            r = subprocess.run(nyx_cmd("record", "stop"), capture_output=True, text=True)
            path = r.stdout.strip()
            if r.returncode == 0 and path:
                open_path(path)
        threading.Thread(target=work, daemon=True).start()

    def stop(self, _icon=None, _item=None) -> None:
        stop_service()

    def toggle_mode(self, icon, _item=None) -> None:
        """«Órdenes por voz» (D1, R2): manda el comando de control del contrato de #16 con origen tray.
        El servicio es el único que persiste, aplica en caliente y deja la línea R10; aquí solo se
        sondea el status después, que es quien manda en el menú (M4). Puede tardar (herdr: hasta 8 s)."""
        if not self.up():
            return  # sin servicio o sin responder: la entrada está deshabilitada, pulsarla no cambia nada
        target = config.DICTAR if self.en_ordenes() else config.ORDENES
        try:
            r = send_command("mode", json.dumps({"mode": target, "source": config.ORIGEN_TRAY}), timeout=30)
        except OSError as e:
            _aviso_de_fallo(e)  # timeout = vivo pero ocupado; el resto = no está en marcha
        else:
            _aviso_de_cambio_fallido(r)
        # el menú dice lo que el status dice, sin esperar al próximo sondeo
        self.step(icon)

    # ------------------------------------------------------------------ menú y sondeo
    def menu(self):
        """El menú del icono (pystray); `step()` lo recompone con `icon.update_menu()`."""
        from pystray import Menu
        from pystray import MenuItem as Item

        return Menu(
            Item(self.title_text, None, enabled=False),
            Menu.SEPARATOR,
            Item(self.dictate_label, lambda: self.send("toggle"), enabled=self.up, default=True),
            Item(self.speak_label, self.speak, enabled=self.up),
            Item("Transcribir fichero…", self.transcribe, enabled=self.up),
            Item("Grabar sesión", Menu(
                Item("Micrófono", self.record(), enabled=self.no_session),
                Item("Audio del PC", self.record("--system"), enabled=self.no_session),
                Item("Micrófono + audio del PC", self.record("--both"), enabled=self.no_session),
            ), visible=lambda _i=None: not self.in_session()),
            Item("Parar sesión y abrir", self.record_stop, visible=self.in_session),
            Item(self.gpu_label, lambda: self.send("gpu", report=True), enabled=self.up),
            Item(ENTRADA_ORDENES, self.toggle_mode, checked=self.en_ordenes, enabled=self.up),
            Item(self.nyx_label, Menu(
                Item("Reiniciar Nyx", self.agent_restart, enabled=self.up),
                Item("Ir a su panel", self.nyx_focus, visible=self.nyx_in_herdr),
                Item("Sesión nueva", lambda: self.send("session", report=True),
                     visible=lambda _i=None: session_item_visible(self.status)),
            ), visible=self.menu_nyx_visible),
            Menu.SEPARATOR,
            Item("Configuración", lambda: open_path(str(config.ensure_config()))),
            Item("Ver log", lambda: open_path(str(config.LOG_PATH))),
            Item("Reiniciar nyx", self.restart),
            Item("Parar nyx", self.stop),
        )

    def _apply(self, st: dict | None) -> bool:
        """Guarda un status sondeado; True si icono y menú hay que recomponerlos: cambió el color,
        la sesión o el modo (R2: un cambio por CLI se ve en el siguiente sondeo, sin esperar a que
        cambie el icono)."""
        new = state_of(st)
        antes = self.status or {}
        sess_changed = bool((st or {}).get("session")) != bool(antes.get("session"))
        mode_changed = (st or {}).get("mode") != antes.get("mode")
        self.status = st
        changed = new != self.state or sess_changed or mode_changed
        self.state = new
        return changed

    def step(self, icon) -> bool:
        """Un sondeo del status. False: el servicio se fue (el nuevo arranca su propio icono)."""
        st = fetch_status()
        if st is not None:
            self.last_ok = time.monotonic()
        elif time.monotonic() - self.last_ok > GIVE_UP_AFTER:
            return False
        if self._apply(st):
            icon.icon = icon_image(self.state)
            icon.title = self.title_text()
            icon.update_menu()
        return True

    def run(self, icon) -> None:
        icon.visible = True
        while self.step(icon):
            time.sleep(0.5 if self.state in ("recording", "busy", "speaking") else 1.0)
        icon.stop()


def main() -> int:
    if sys.platform.startswith("linux"):
        os.environ.setdefault("PYSTRAY_BACKEND", "appindicator")
    try:
        import pystray
    except ImportError:
        print("nyx tray: falta pystray (pip install pystray)", file=sys.stderr)
        return 1
    tray = Tray()
    icon = pystray.Icon("nyx", icon_image("down"), "nyx", tray.menu())
    icon.run(setup=tray.run)
    return 0
