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


# -------------------------------------------------- casos límite del escritor (review #14, F1)
def test_cabecera_final_sin_salto_de_linea_la_clave_entra_en_su_propia_linea(tmp_path):
    p = tmp_path / "config.toml"
    p.write_bytes(b'[stt]\nmodel = "small"\n\n[orders]')

    config.set_orders_enabled(True, path=p)

    assert p.read_bytes() == b'[stt]\nmodel = "small"\n\n[orders]\nenabled = true\n'
    assert tomllib.loads(p.read_text(encoding="utf-8"))["orders"] == {"enabled": True}


def test_clave_punteada_en_la_raiz_se_reescribe_esa_linea_y_solo_esa(tmp_path):
    p = tmp_path / "config.toml"
    # la de [llm] es llm.orders.enabled: otra clave, no se toca
    original = ('orders.enabled = false   # en la raíz\n\n[llm]\norders.enabled = false\nmodel = "q"\n')
    p.write_bytes(original.encode("utf-8"))

    config.set_orders_enabled(True, path=p)

    assert p.read_bytes() == original.replace("orders.enabled = false   # en la raíz",
                                              "orders.enabled = true   # en la raíz").encode("utf-8")
    data = tomllib.loads(p.read_text(encoding="utf-8"))
    assert data["orders"] == {"enabled": True}
    assert data["llm"]["orders"] == {"enabled": False} and data["llm"]["model"] == "q"


@pytest.mark.parametrize("original, esperado", [
    # sin la clave: entra bajo la cabecera con comillas simples
    ("['orders']   # literal\nwake_words = ['nyx']\n", "['orders']   # literal\nenabled = false\nwake_words = ['nyx']\n"),
    # con la clave entre comillas simples: se sustituye ahí, nada duplicado
    ("['orders']\n'enabled' = true\n", "['orders']\n'enabled' = false\n"),
])
def test_cabecera_y_clave_con_comillas_simples_se_reconocen(tmp_path, original, esperado):
    p = tmp_path / "config.toml"
    p.write_bytes(original.encode("utf-8"))

    config.set_orders_enabled(False, path=p)

    assert p.read_bytes() == esperado.encode("utf-8")
    assert tomllib.loads(esperado)["orders"]["enabled"] is False


def test_falso_header_dentro_de_una_cadena_no_cuenta_como_seccion(tmp_path):
    """`[orders]` dentro de una cadena \"\"\"…\"\"\" no es una cabecera: la sección se crea al final."""
    p = tmp_path / "config.toml"
    original = '[llm]\nprompt = """\n[orders]\n"""\n'
    p.write_bytes(original.encode("utf-8"))

    config.set_orders_enabled(True, path=p)

    assert p.read_bytes() == (original + "\n[orders]\nenabled = true\n").encode("utf-8")
    data = tomllib.loads(p.read_text(encoding="utf-8"))
    assert data["orders"] == {"enabled": True} and data["llm"]["prompt"] == '[orders]\n'  # TOML recorta el salto tras la apertura


def test_red_de_seguridad_salida_invalida_no_se_escribe(tmp_path):
    """orders como tabla inline: no hay cabecera bajo la que poner la clave y declarar
    [orders] al final sería inválido. No se escribe nada y el error trae el motivo del parser."""
    p = tmp_path / "config.toml"
    original = b'orders = { wake_words = ["nyx"] }\n'
    p.write_bytes(original)

    with pytest.raises(tomllib.TOMLDecodeError) as e:
        config.set_orders_enabled(True, path=p)

    assert "Cannot declare" in str(e.value) and "no se ha escrito nada" in str(e.value)
    assert p.read_bytes() == original


@pytest.mark.parametrize("original", [
    # clave real + cadena del usuario con forma de clave: el escáner reescribe las dos
    b'[orders]\nenabled = false\nnote = """\nenabled = false\n"""\n',
    # lo mismo con la clave punteada en la raíz
    b'orders.enabled = false\nnote = """\norders.enabled = false\n"""\n',
    # la única «enabled» vive dentro de la cadena (no trivial: la cadena cambiaría)
    b'[orders]\nprompt = """\nenabled = true\n"""\n',
], ids=["clave-y-cadena", "punteada-y-cadena", "solo-en-cadena"])
def test_red_de_seguridad_el_resto_del_fichero_no_puede_cambiar(tmp_path, original):
    """El contrato es «idéntico byte a byte salvo la línea de esa clave»: si al reescribir cambia
    cualquier otra cosa (una línea con forma de clave dentro de otro valor), no se escribe nada."""
    p = tmp_path / "config.toml"
    p.write_bytes(original)

    with pytest.raises(ValueError) as e:
        config.set_orders_enabled(True, path=p)

    assert "dentro de otro valor" in str(e.value) and "no se ha escrito nada" in str(e.value)
    assert p.read_bytes() == original


# ------------------------------------------------- cambio de modo en caliente (spec 010, R10, #16)
@pytest.mark.parametrize("antes, esperado", [("enabled = true   # conmutador\n", True), ("enabled = false\n", False), ("", None)],
                         ids=["true", "false", "sin-clave"])
def test_set_orders_enabled_devuelve_el_valor_anterior(tmp_path, monkeypatch, antes, esperado):
    """El sentido del cambio (R10) sin servicio lo escribe el CLI: necesita saber de dónde venía."""
    _config_en(tmp_path, monkeypatch, ORIGINAL.replace("enabled = true   # conmutador de modo\n", antes))
    assert config.set_orders_enabled(False) == esperado  # sin clave → None (⇒ dictar, D2)
    assert config.mode_name(esperado) == ("ordenes" if esperado else "dictar")  # None cuenta como dictar (D2)


def test_log_mode_change_deja_el_sentido_y_el_origen(capsys, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STATE_DIR", tmp_path)
    monkeypatch.setattr(config, "LOG_PATH", tmp_path / "nyx.log")
    monkeypatch.setattr(config, "_log_file", None)
    config.log_mode_change(config.DICTAR, config.ORDENES, "CLI")
    assert "[modo] dictar → ordenes (origen: CLI)" in capsys.readouterr().out
    assert "[modo] dictar → ordenes (origen: CLI)" in config.LOG_PATH.read_text(encoding="utf-8")  # y en el log


# ------------------------------------------------- escritor genérico sección.clave (spec 031, M2, #35)
# set_bool_key es el escritor de [orders] enabled sin la validación pegada a esa sección: mismo
# contrato (los tests de arriba lo siguen probando a través de set_orders_enabled, que lo delega).
CON_LOG = '''# mi config de prueba
[stt]
model = "small"

[log]
# el nivel que me gusta
level = "debug"   # detallado
transcripts = true   # lo puse yo

[llm]
enabled = false
'''


def test_set_bool_key_cambia_la_clave_y_deja_el_resto_byte_a_byte(tmp_path, monkeypatch):
    p = _config_en(tmp_path, monkeypatch, CON_LOG)

    assert config.set_bool_key("log", "transcripts", False) is True  # el valor anterior

    assert p.read_bytes() == CON_LOG.replace("transcripts = true   # lo puse yo",
                                             "transcripts = false   # lo puse yo").encode("utf-8")
    log = config.load()["log"]
    assert log["transcripts"] is False and log["level"] == "debug"
    assert tomllib.loads(p.read_text(encoding="utf-8"))["llm"]["enabled"] is False  # la otra clave, intacta


def test_set_bool_key_crea_la_clave_bajo_la_seccion_existente_conservando_el_comentario_de_cabecera(tmp_path):
    p = tmp_path / "config.toml"
    p.write_bytes(b'[stt]\nmodel = "small"\n\n[log]   # mi log\nlevel = "debug"\n')

    assert config.set_bool_key("log", "transcripts", True, path=p) is None  # sin clave: None

    assert p.read_bytes() == b'[stt]\nmodel = "small"\n\n[log]   # mi log\ntranscripts = true\nlevel = "debug"\n'
    assert tomllib.loads(p.read_text(encoding="utf-8"))["log"] == {"transcripts": True, "level": "debug"}


@pytest.mark.parametrize("original, esperado", [
    ("[stt]\nmodel = \"small\"\n", "[stt]\nmodel = \"small\"\n\n[log]\ntranscripts = false\n"),
    ('[stt]\nmodel = "small"', '[stt]\nmodel = "small"\n\n[log]\ntranscripts = false\n'),
    ("[stt]\r\nmodel = \"small\"\r\n", "[stt]\r\nmodel = \"small\"\r\n\r\n[log]\r\ntranscripts = false\r\n"),
], ids=["con-salto-final", "sin-salto-final", "crlf"])
def test_set_bool_key_crea_la_seccion_si_falta(tmp_path, original, esperado):
    p = tmp_path / "config.toml"
    p.write_bytes(original.encode("utf-8"))

    config.set_bool_key("log", "transcripts", False, path=p)

    assert p.read_bytes() == esperado.encode("utf-8")
    assert p.read_bytes().startswith(original.encode("utf-8"))  # el original, prefijo exacto
    assert tomllib.loads(p.read_text(encoding="utf-8"))["log"] == {"transcripts": False}


def test_set_bool_key_con_toml_invalido_no_escribe_nada_y_devuelve_el_error_del_parser(tmp_path):
    p = tmp_path / "config.toml"
    p.write_bytes(b"[log]\nlevel = maybe\n")
    with pytest.raises(tomllib.TOMLDecodeError) as esperado:
        tomllib.loads("[log]\nlevel = maybe\n")

    with pytest.raises(tomllib.TOMLDecodeError) as obtenido:
        config.set_bool_key("log", "transcripts", True, path=p)

    assert str(obtenido.value) == str(esperado.value)
    assert p.read_bytes() == b"[log]\nlevel = maybe\n"


def test_set_bool_key_no_deja_cambiar_nada_mas_que_la_clave(tmp_path):
    """La red de seguridad del escritor de órdenes, ahora para cualquier sección: una línea con
    forma de la clave dentro de una cadena del usuario no puede colar."""
    p = tmp_path / "config.toml"
    original = b'[log]\nnote = """\ntranscripts = true\n"""\n'
    p.write_bytes(original)

    with pytest.raises(ValueError) as e:
        config.set_bool_key("log", "transcripts", True, path=p)

    assert "[log] transcripts = true" in str(e.value) and "no se ha escrito nada" in str(e.value)
    assert p.read_bytes() == original


def test_set_orders_enabled_delega_en_el_escritor_generico(tmp_path, monkeypatch):
    """set_orders_enabled sigue siendo la puerta de [orders] enabled (R10, la migración, el modo en
    caliente): ahora es una línea sobre set_bool_key, con el mismo contrato."""
    p = _config_en(tmp_path, monkeypatch, ORIGINAL)
    vistas = []
    real = config.set_bool_key
    monkeypatch.setattr(config, "set_bool_key", lambda s, k, v, path=None: vistas.append((s, k, v, path)) or real(s, k, v, path))

    assert config.set_orders_enabled(False) is True  # venía en true

    assert vistas == [("orders", "enabled", False, None)]  # path=None: set_bool_key resuelve CONFIG_PATH (p)
    assert p.read_bytes() == ORIGINAL.replace("enabled = true   # conmutador de modo",
                                              "enabled = false   # conmutador de modo").encode("utf-8")
