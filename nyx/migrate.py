"""Migración de las rutas de jerga a las de nyx (spec 003, D2): una sola vez, una sola copia viva.

Al primer arranque renombra los directorios viejos a los nuevos (Windows espejo con
%APPDATA%/%LOCALAPPDATA%):

    ~/.config/jerga        → ~/.config/nyx
    ~/.local/state/jerga   → ~/.local/state/nyx
    ~/Documentos/jerga     → ~/Documentos/nyx

Del config.toml se deja copia de seguridad (config.toml.pre-nyx) porque se reescriben
valores conocidos; dentro del estado se renombran trinity-sessions→nyx-sessions,
trinity-pi.log→nyx-pi.log y jerga.log→nyx.log. Idempotente: sin ruta vieja no hace
nada; si vieja y nueva conviven (el usuario ya probó nyx), gana la nueva y la vieja
no se toca (se avisa). Un directorio viejo vacío se migra igual: es barato y uniforme.

Después (spec 010, M5) fija `[orders] enabled = true` en una config PREEXISTENTE sin la clave:
«sin clave» pasa a significar dictar, y quien ya usaba las órdenes no debe perderlas al
actualizar. Las configs que crea esta versión (ensure_config deja el marcador
.orders-enabled-migrated) no se tocan; una vez evaluada una config, tampoco.
"""
from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

from . import config

try:
    import tomllib
except ImportError:  # Python < 3.11
    import tomli as tomllib

# Lo que se renombra DENTRO del directorio de estado una vez movido.
_STATE_RENAMES = (("trinity-sessions", "nyx-sessions"), ("trinity-pi.log", "nyx-pi.log"),
                   ("nyx-sessions", "nyx-agent-sessions"), ("nyx-pi.log", "nyx-agent-pi.log"),
                  ("jerga.log", "nyx.log"))


def run(home: Path | None = None) -> list[str]:
    """Migra las rutas viejas y devuelve un mensaje por cada cosa hecha (para log y doctor).

    `home` inyecta la base de TODAS las rutas (los tests lo hacen con tmp_path):
    con él no se mira el entorno. Sin él, las rutas reales del usuario (XDG_* /
    APPDATA, igual que config.py).
    """
    msgs: list[str] = []
    pares = _pairs(home)
    for label, old, new in pares:
        msgs += _migrate(label, old, new)
    # renombres internos también cuando el directorio ya estaba migrado (upgrade nyx→nyx-agent)
    estado = next((new for label, _old, new in pares if label == "estado"), None)
    if estado is not None and estado.is_dir():
        for src, dst in _STATE_RENAMES:
            s, d = estado / src, estado / dst
            if s.exists() and not d.exists():
                try:
                    s.rename(d)
                    msgs.append(f"estado: {s.name} → {d.name}")
                except OSError:
                    pass
    # [orders] enabled: una config PREEXISTENTE sin la clave conserva las órdenes (spec 010, M5)
    cfg_dir = next((new for label, _old, new in pares if label == "config"), None)
    if cfg_dir is not None:
        msgs += _orders_enabled(cfg_dir)
    return msgs


def _pairs(home: Path | None) -> list[tuple[str, Path, Path]]:
    h = home if home is not None else Path.home()
    if config.IS_WINDOWS:
        cfg = _root("APPDATA", h / "AppData" / "Roaming", home)
        state = _root("LOCALAPPDATA", h / "AppData" / "Local", home)
    else:
        cfg = _root("XDG_CONFIG_HOME", h / ".config", home)
        state = _root("XDG_STATE_HOME", h / ".local" / "state", home)
    docs = h / "Documents" if home is not None else config.docs_root()
    return [("config", cfg / "jerga", cfg / "nyx"),
            ("estado", state / "jerga", state / "nyx"),
            ("notas", docs / "jerga", docs / "nyx")]


def _root(env: str, fallback: Path, home: Path | None) -> Path:
    if home is not None:  # home inyectado: aislado del entorno del runner
        return fallback
    v = os.environ.get(env)
    return Path(v) if v else fallback


def _migrate(label: str, old: Path, new: Path) -> list[str]:
    if not old.exists():
        return []
    if new.exists():  # el usuario ya probó nyx antes de migrar: gana la nueva
        return [f"{label}: conviven {old} y {new}; se usa la nueva y la vieja no se toca"]
    backup = ""
    if label == "config" and (old / "config.toml").exists():
        shutil.copy2(old / "config.toml", old / "config.toml.pre-nyx")
        backup = " (backup: config.toml.pre-nyx)"
    try:
        shutil.move(str(old), str(new))  # rename en el mismo disco; copia si cambia
    except OSError as e:
        return [f"{label}: no pude mover {old} → {new} ({e}); nada se ha perdido"]
    if label == "config":
        try:
            rewritten = _rewrite_config(new / "config.toml")
        except (OSError, UnicodeError) as e:  # nunca romper el arranque por esto
            return [f"{label}: {old} → {new}{backup}",
                    f"config.toml: no pude reescribirlo ({e}); está intacto con los valores viejos"]
        if rewritten:
            return [f"{label}: {old} → {new}{backup}",
                    "config.toml: wake/agent trinity→nyx, rutas con jerga→nyx"]
    if label == "estado":
        for src, dst in _STATE_RENAMES:
            s, d = new / src, new / dst
            if s.exists() and not d.exists():
                try:
                    s.rename(d)
                except OSError:
                    pass  # queda con el nombre viejo: se recreará vacío, sin perder datos
    return [f"{label}: {old} → {new}{backup}"]


# ------------------------------------------------------------------ [orders] enabled
def _orders_enabled(cfg_dir: Path) -> list[str]:
    """Hasta ahora «sin clave» valía true; con la spec 010 pasa a significar dictar, así que
    quien ya usaba las órdenes y no tiene la clave la recibe escrita (con el escritor que
    conserva comentarios y formato). Si ya está, no se toca."""
    path = cfg_dir / "config.toml"
    if not path.exists() or (cfg_dir / config.ORDERS_MIGRATED_MARKER).exists():
        return []  # sin config la creará esta versión (y se marca); con marcador, ya evaluada
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
        if isinstance(data.get("orders"), dict) and "enabled" in data["orders"]:
            config.mark_orders_migrated(cfg_dir)
            return []
        config.set_orders_enabled(True, path=path)
    except (OSError, ValueError) as e:  # TOMLDecodeError y UnicodeError son ValueError; nunca romper el arranque
        return [f"config.toml: no pude fijar [orders] enabled = true ({e}); nada se ha perdido"]
    config.mark_orders_migrated(cfg_dir)  # sin marcador ante fallo: se reintenta en el próximo arranque
    return ["config.toml: [orders] enabled = true (config anterior sin la clave: conservas las órdenes)"]


# ------------------------------------------------------------------ config.toml
def _rewrite_config(path: Path) -> bool:
    """Reescribe valores conocidos del config.toml migrado. Devuelve si cambió algo."""
    if not path.exists():
        return False
    text = path.read_text(encoding="utf-8")
    new = _rewrite_toml(text)
    if new == text:
        return False
    path.write_text(new, encoding="utf-8")
    return True


def _rewrite_toml(text: str) -> str:
    """Toque quirúrgico línea a línea (conserva comentarios y formato del usuario).

    Solo [orders] wake_words (trinity|trini → nyx) y agent (→ nyx-agent; el resto
    sobrevive; tener «trinity» y «trini» a la vez dejaría "nyx" repetida, que es
    inofensiva) y las claves de rutas [record] dir / [notes] dirs (jerga → nyx).
    """
    out: list[str] = []
    section = key = ""
    depth = 0  # arrays a várias líneas: las líneas de dentro heredan la clave abierta
    for line in text.splitlines(keepends=True):
        if depth <= 0:
            head = re.match(r"\s*\[([^\]]+)\]", line)
            kv = re.match(r"\s*([A-Za-z0-9_-]+)\s*=", line)
            if head and not kv:
                section, key = head.group(1).strip(), ""
            elif kv:
                key = kv.group(1)
        line = _rewrite_line(section, key, line) if key else line
        depth = max(0, depth + line.count("[") - line.count("]"))
        out.append(line)
    return "".join(out)


def _rewrite_line(section: str, key: str, line: str) -> str:
    if section == "orders" and key == "wake_words":
        return re.sub(r"""(?i)(["'])(trinity|trini)\1""", r"\1nyx\1", line)
    if section == "orders" and key == "agent":
        return re.sub(r"""(?i)(["'])(trinity|trini)\1""", r"\1nyx-agent\1", line)
    if (section, key) in (("record", "dir"), ("notes", "dirs")):
        return re.sub(r"""(["'])([^"']*)\1""",
                      lambda m: f"{m[1]}{m[2].replace('jerga', 'nyx')}{m[1]}", line)
    return line
