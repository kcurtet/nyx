"""Escribir el texto donde está el cursor: portapapeles + atajo de pegar.

Linux: wl-clipboard (Wayland) o xclip/xsel (X11) para el portapapeles;
       teclado virtual vía /dev/uinput (python-evdev), con ydotool/xdotool/wtype de reserva.
Windows: pyperclip + pynput.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time

from .config import IS_WINDOWS, log
from .platform_env import clean_child_env

UINPUT_NAME = "nyx-virtual-keyboard"
# Par ATÓMICO con el autofiltro de hotkey/app.keys: teclado_simulado casa ESTE nombre (por
# prefijo), no un substring, para no escuchar las teclas que nosotros mismos pulsamos… sin
# filtrar de paso un teclado real que lleve "nyx" dentro de su nombre (p.ej. «ONYX Pro»).


def teclado_simulado(name: str) -> bool:
    """True si el dispositivo genera teclas por software (nosotros con uinput, o ydotool):
    escucharlo sería escuchar nuestras propias pulsaciones."""
    n = name.lower()
    return n.startswith(UINPUT_NAME) or "ydotool" in n


def _parse_combo(combo: str) -> list[str]:
    return [k.strip().lower() for k in combo.split("+") if k.strip()]


# ------------------------------------------------------------- portapapeles
class Clipboard:
    """Interfaz: get(primary) -> bytes|None, set(data, primary)."""

    has_primary = False

    def get(self, primary=False):
        return None

    def set(self, data: bytes, primary=False):
        raise NotImplementedError


class WaylandClipboard(Clipboard):
    has_primary = True

    def __init__(self):
        self.env = clean_child_env()

    def get(self, primary=False):
        try:
            r = subprocess.run(["wl-paste", "--no-newline"] + (["--primary"] if primary else []),
                               capture_output=True, timeout=1, env=self.env)
            return r.stdout if r.returncode == 0 else None
        except Exception:  # noqa: BLE001
            return None

    def set(self, data, primary=False):
        subprocess.run(["wl-copy"] + (["--primary"] if primary else []),
                       input=data, check=False, env=self.env)


class XClipboard(Clipboard):
    has_primary = True

    def __init__(self):
        self.env = clean_child_env()
        self.tool = "xclip" if shutil.which("xclip") else "xsel"

    def _args(self, primary, write):
        if self.tool == "xclip":
            return ["xclip", "-selection", "primary" if primary else "clipboard"] + ([] if write else ["-o"])
        return ["xsel", "--primary" if primary else "--clipboard"] + (["--input"] if write else ["--output"])

    def get(self, primary=False):
        try:
            r = subprocess.run(self._args(primary, False), capture_output=True, timeout=1, env=self.env)
            return r.stdout if r.returncode == 0 else None
        except Exception:  # noqa: BLE001
            return None

    def set(self, data, primary=False):
        subprocess.run(self._args(primary, True), input=data, check=False, env=self.env)


class WindowsClipboard(Clipboard):
    def __init__(self):
        import pyperclip

        self.pc = pyperclip

    def get(self, primary=False):
        try:
            return self.pc.paste().encode()
        except Exception:  # noqa: BLE001
            return None

    def set(self, data, primary=False):
        self.pc.copy(data.decode())


# ----------------------------------------------------------------- teclado
class UInputKeys:
    """Teclado virtual del kernel: funciona en Wayland y X11 sin daemons."""

    PRESS_CAPABLE = True  # cubre TODO el set de teclas de press() (spec 007, D6)

    def __init__(self):
        from evdev import UInput, ecodes

        self.e = ecodes
        self.ui = UInput({ecodes.EV_KEY: [c for c in ecodes.keys if 0 < c < 256]}, name=UINPUT_NAME)
        time.sleep(0.3)  # dar tiempo al compositor a registrar el dispositivo

    def code(self, k: str) -> int:
        # "ctrl" = Ctrl DERECHO: con ctrl:swapcaps el escritorio convierte el izquierdo en Bloq Mayús
        alias = {"ctrl": "RIGHTCTRL", "shift": "LEFTSHIFT", "alt": "LEFTALT", "super": "LEFTMETA",
                 "meta": "LEFTMETA", "ins": "INSERT"}
        return self.e.ecodes["KEY_" + alias.get(k, k).upper()]

    def combo(self, combo: str):
        codes = [self.code(k) for k in _parse_combo(combo)]
        for c in codes:
            self.ui.write(self.e.EV_KEY, c, 1)
            self.ui.syn()
            time.sleep(0.01)
        for c in reversed(codes):
            self.ui.write(self.e.EV_KEY, c, 0)
            self.ui.syn()
            time.sleep(0.01)

    def type(self, text: str):
        raise NotImplementedError("usa method = 'paste' (uinput no sabe tu distribución de teclado)")


class YdotoolKeys:
    CODES = {"shift": 42, "ctrl": 97, "alt": 56, "super": 125, "insert": 110, "v": 47, "c": 46, "enter": 28}

    def __init__(self):
        self.env = clean_child_env()
        self.env.setdefault("YDOTOOL_SOCKET", f"/run/user/{os.getuid()}/.ydotool_socket")

    def combo(self, combo):
        codes = [self.CODES[k] for k in _parse_combo(combo)]
        seq = [f"{c}:1" for c in codes] + [f"{c}:0" for c in reversed(codes)]
        subprocess.run(["ydotool", "key", *seq], env=self.env, check=False)

    def type(self, text):
        subprocess.run(["ydotool", "type", "--", text], env=self.env, check=False)


class XdotoolKeys:
    def __init__(self):
        self.env = clean_child_env()

    def combo(self, combo):
        names = {"insert": "Insert", "enter": "Return", "ctrl": "ctrl", "shift": "shift", "alt": "alt", "super": "super"}
        subprocess.run(["xdotool", "key", "--clearmodifiers",
                        "+".join(names.get(k, k) for k in _parse_combo(combo))], env=self.env, check=False)

    def type(self, text):
        subprocess.run(["xdotool", "type", "--clearmodifiers", "--", text], env=self.env, check=False)


class WtypeKeys:  # compositores wlroots (Sway, Hyprland…)
    def __init__(self):
        self.env = clean_child_env()

    def combo(self, combo):
        keys = _parse_combo(combo)
        mods, key = keys[:-1], keys[-1]
        names = {"insert": "Insert", "enter": "Return", "v": "v"}
        args = ["wtype"]
        for m in mods:
            args += ["-M", m]
        args += ["-k", names.get(key, key)]
        for m in reversed(mods):
            args += ["-m", m]
        subprocess.run(args, env=self.env, check=False)

    def type(self, text):
        subprocess.run(["wtype", "--", text], env=self.env, check=False)


class PynputKeys:
    PRESS_CAPABLE = True  # cubre TODO el set de teclas de press() (spec 007, D6)

    def __init__(self):
        from pynput.keyboard import Controller, Key

        self.kb, self.Key = Controller(), Key

    def _k(self, name):
        # pynput.keyboard.Key no tiene semicolon/dot/slash (son chars vía KeyCode, que su Controller
        # normaliza) ni pageup/pagedown (se llaman page_up/page_down) — alias para el set de press (D6)
        alias = {"ctrl": "ctrl", "shift": "shift", "alt": "alt", "super": "cmd", "insert": "insert",
                 "enter": "enter", "semicolon": ";", "dot": ".", "slash": "/",
                 "pageup": "page_up", "pagedown": "page_down"}
        n = alias.get(name, name)
        return getattr(self.Key, n) if len(n) > 1 else n

    def combo(self, combo):
        keys = [self._k(k) for k in _parse_combo(combo)]
        for k in keys:
            self.kb.press(k)
        for k in reversed(keys):
            self.kb.release(k)

    def type(self, text):
        self.kb.type(text)


def pick_clipboard() -> Clipboard | None:
    if IS_WINDOWS:
        return WindowsClipboard()
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
        return WaylandClipboard()
    if os.environ.get("DISPLAY") and (shutil.which("xclip") or shutil.which("xsel")):
        return XClipboard()
    return None


def pick_keys():
    if IS_WINDOWS:
        return PynputKeys()
    errors = []
    try:
        return UInputKeys()
    except Exception as e:  # noqa: BLE001
        errors.append(f"uinput: {e}")
    if shutil.which("ydotool"):
        return YdotoolKeys()
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wtype"):
        return WtypeKeys()
    if os.environ.get("DISPLAY") and shutil.which("xdotool"):
        return XdotoolKeys()
    log("[output] sin forma de simular teclas:", "; ".join(errors), level="warn")
    return None


# ------------------------------------------------------------------ salida
class Output:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.clip = pick_clipboard()
        self.keys = pick_keys() if cfg["method"] != "clipboard" else None
        log(f"[output] portapapeles={type(self.clip).__name__ if self.clip else '—'} "
            f"teclas={type(self.keys).__name__ if self.keys else '—'}", level="debug")

    def finalize(self, text: str, send: bool = False) -> str:
        if self.cfg["strip_final_period"] and text.endswith(".") and not text.endswith(".."):
            text = text[:-1]
        # Sin espacio final si vamos a enviar o si ya acaba en salto de línea.
        if self.cfg["trailing_space"] and text and not send and not text.endswith("\n"):
            text += " "
        return text

    SENTINEL = b"\x00nyx-seleccion\x00"

    def selection(self, mode: str = "copy") -> str:
        """Texto seleccionado.

        copy (por defecto): pulsa "copiar" por ti (Ctrl+Insert en Linux: copia en navegadores,
          editores y terminales sin el Ctrl+C que mataría el proceso de una terminal; Ctrl+C en
          Windows), lee el portapapeles y lo deja como estaba. Si nada se copia, usa la selección
          primaria. Robusto: hay apps que no actualizan la primaria al seleccionar.
        primary: solo la selección primaria (sin pulsar nada).
        """
        if self.clip is None:
            return ""
        primary = (lambda: self.clip.get(primary=True)) if self.clip.has_primary else (lambda: None)
        if mode == "primary" or self.keys is None:
            data = primary() or (None if self.clip.has_primary else self.clip.get())
            return (data or b"").decode(errors="replace")
        old = self.clip.get()
        self.clip.set(self.SENTINEL)
        time.sleep(0.25)  # que sueltes la tecla del atajo antes de "copiar"
        self.keys.combo("ctrl+c" if IS_WINDOWS else "ctrl+insert")
        data = None
        for _ in range(12):  # hasta ~0.6 s a que la app copie
            time.sleep(0.05)
            cur = self.clip.get()
            if cur and cur != self.SENTINEL:
                data = cur
                break
        if old:
            threading.Thread(target=lambda: (time.sleep(0.3), self.clip.set(old)), daemon=True).start()
        if data is None:  # la app no copió (nada seleccionado o no admite Ctrl+Insert)
            data = primary()
        return (data or b"").decode(errors="replace")

    def press_enter(self):
        if self.keys is None:
            return
        time.sleep(0.15)  # dar tiempo a que la app procese el pegado
        self.keys.combo("enter")

    def press(self, seq: list[str]) -> None:
        """Secuencia de tokens de teclas (un token = una pulsación; "ctrl+r" es un combo).
        Una acción propia: no pega texto ni toca el portapapeles. Sin capa de teclas
        (method="clipboard" o sin uinput), o con una capa parcial (ydotool/wtype/xdotool,
        que no cubren el set): no-op con log (D6). Si un token falla, se logea y SE SIGUE."""
        if self.keys is None:
            log("[output] press sin capa de teclas, secuencia ignorada:", " ".join(seq), level="warn")
            return
        if not getattr(self.keys, "PRESS_CAPABLE", False):
            log(f"[output] press: {type(self.keys).__name__} no cubre el set de teclas, "
                f"secuencia ignorada: {' '.join(seq)}", level="warn")
            return
        log("[output] press:", " ".join(seq), level="debug")
        for i, token in enumerate(seq):
            if i:
                time.sleep(0.01)  # misma cadencia que combo()
            try:
                self.keys.combo(token)
            except Exception as e:  # noqa: BLE001  (una capa rota no tira la secuencia)
                log(f"[output] press: falló {token!r}: {e!r}", level="warn")

    def emit(self, text: str):
        if not text:
            return
        method = self.cfg["method"]
        if method == "type" and self.keys:
            self.keys.type(text)
            return
        if self.clip is None:
            raise RuntimeError("no hay herramienta de portapapeles (instala wl-clipboard o xclip)")
        restore = method == "paste" and self.cfg["restore_clipboard"]
        old = self.clip.get() if restore else None
        old_p = self.clip.get(primary=True) if restore and self.clip.has_primary else None
        data = text.encode()
        # Clipboard + primary: así shift+insert funciona tanto en apps como en terminales.
        self.clip.set(data)
        if self.clip.has_primary:
            self.clip.set(data, primary=True)
        if method == "clipboard" or self.keys is None:
            return
        time.sleep(0.05)
        self.keys.combo(self.cfg["paste_keys"])
        if restore:
            def later():
                time.sleep(0.6)
                if old:
                    self.clip.set(old)
                if old_p:
                    self.clip.set(old_p, primary=True)

            threading.Thread(target=later, daemon=True).start()
