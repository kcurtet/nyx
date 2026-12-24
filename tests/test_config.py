"""Escritor de `[orders] enabled` (spec 010, M3): reescribe SOLO esa clave y deja el resto del
fichero byte a byte. Todo bajo rutas temporales inyectadas: nunca la config real del runner."""
from __future__ import annotations

from pathlib import Path

import pytest

from nyx import config
from nyx.config import tomllib

ORIGINAL = '''# mi config de prueba
[stt]
model = "small"

[orders]
# Órdenes por voz: «Nyx, …» no se pega.
wake_words = ["nyx"]
enabled = true   # conmutador de modo
backend = "pi"

[llm]
enabled = false
model = "qwen2.5:3b"
'''


def _config_en(tmp_path: Path, monkeypatch, text: str = ORIGINAL) -> Path:
    """Escribe `text` como config.toml de un dir temporal y hace que nyx lo lea y escriba ahí."""
    p = tmp_path / "nyx" / "config.toml"
    p.parent.mkdir(parents=True)
    p.write_bytes(text.encode("utf-8"))
    monkeypatch.setattr(config, "CONFIG_PATH", p)
    monkeypatch.setattr(config, "CONFIG_DIR", p.parent)
    return p


def test_cambia_la_clave_y_deja_el_resto_byte_a_byte(tmp_path, monkeypatch):
    p = _config_en(tmp_path, monkeypatch)

    config.set_orders_enabled(False)

    assert p.read_bytes() == ORIGINAL.replace(
        "enabled = true   # conmutador de modo", "enabled = false   # conmutador de modo").encode("utf-8")
    orders = config.load()["orders"]
    assert orders["enabled"] is False
    assert orders["wake_words"] == ["nyx"] and orders["backend"] == "pi"
    assert tomllib.loads(p.read_text(encoding="utf-8"))["llm"]["enabled"] is False  # la otra «enabled», intacta


SIN_CLAVE = '''[stt]
model = "small"

[orders]   # sección de órdenes
# Órdenes por voz: «Nyx, …» no se pega.
wake_words = ["nyx"]
backend = "pi"

[orders.sub]
enabled = true   # la de la subtabla: no es la nuestra

[llm]
enabled = false
'''


def test_crea_la_clave_bajo_orders_existente(tmp_path):
    p = tmp_path / "config.toml"
    p.write_bytes(SIN_CLAVE.encode("utf-8"))

    config.set_orders_enabled(False, path=p)

    cabecera = "[orders]   # sección de órdenes\n"
    assert p.read_bytes() == SIN_CLAVE.replace(cabecera, cabecera + "enabled = false\n").encode("utf-8")
    orders = tomllib.loads(p.read_text(encoding="utf-8"))["orders"]
    assert orders["enabled"] is False
    assert orders["sub"]["enabled"] is True  # la de [orders.sub], intacta
    assert orders["wake_words"] == ["nyx"] and orders["backend"] == "pi"  # ni movidas ni duplicadas


SIN_SECCION = '''# sin órdenes
[stt]
model = "small"

[llm]
enabled = false
'''


@pytest.mark.parametrize("original, esperado", [
    # termina en salto de línea → sección nueva separada por una línea en blanco
    (SIN_SECCION, SIN_SECCION + "\n[orders]\nenabled = true\n"),
    # sin salto final → se cierra la última línea; el original sigue siendo prefijo exacto
    ('[stt]\nmodel = "small"', '[stt]\nmodel = "small"\n\n[orders]\nenabled = false\n'),
    # CRLF: las líneas nuevas respetan el salto del fichero
    ("[stt]\r\nmodel = \"small\"\r\n", "[stt]\r\nmodel = \"small\"\r\n\r\n[orders]\r\nenabled = false\r\n"),
])
def test_crea_la_seccion_si_falta(tmp_path, original, esperado):
    p = tmp_path / "config.toml"
    p.write_bytes(original.encode("utf-8"))

    config.set_orders_enabled(esperado.endswith("enabled = true\n"), path=p)

    assert p.read_bytes() == esperado.encode("utf-8")
    assert p.read_bytes().startswith(original.encode("utf-8"))  # el resto, byte a byte idéntico
    data = tomllib.loads(p.read_text(encoding="utf-8"))
    assert data["orders"] == {"enabled": esperado.endswith("enabled = true\n")}
    assert data["stt"] == {"model": "small"} and data.get("llm", {}).get("enabled", False) is False


def test_toml_invalido_no_escribe_nada_y_devuelve_el_error_del_parser(tmp_path):
    p = tmp_path / "config.toml"
    p.write_bytes(b"[orders]\nenabled = maybe\n")
    with pytest.raises(tomllib.TOMLDecodeError) as esperado:
        tomllib.loads("[orders]\nenabled = maybe\n")

    with pytest.raises(tomllib.TOMLDecodeError) as obtenido:
        config.set_orders_enabled(False, path=p)

    assert str(obtenido.value) == str(esperado.value)  # el motivo del parser, no un error genérico
    assert p.read_bytes() == b"[orders]\nenabled = maybe\n"  # byte a byte idéntico


def test_escribe_a_traves_del_symlink_y_el_enlace_sigue_siendo_enlace(tmp_path):
    destino = tmp_path / "real.toml"
    destino.write_bytes(ORIGINAL.encode("utf-8"))
    enlace = tmp_path / "config.toml"
    try:
        enlace.symlink_to(destino)
    except (OSError, NotImplementedError):
        pytest.skip("este runner no puede crear symlinks")

    config.set_orders_enabled(False, path=enlace)

    assert enlace.is_symlink() and enlace.resolve() == destino.resolve()
    assert destino.read_bytes() == ORIGINAL.replace(
        "enabled = true   # conmutador de modo", "enabled = false   # conmutador de modo").encode("utf-8")
