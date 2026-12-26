"""Migración de rutas jerga→nyx (spec 003, D2) y de [orders] enabled (spec 010, M5).

Todo bajo un home temporal inyectado: la migración JAMÁS se prueba contra las
rutas reales del usuario.
"""
import os
from pathlib import Path

import pytest

from nyx import config, migrate

CONFIG_TOML = '''# configuración de jerga de prueba
[stt]
model = "small"  # valor que no se toca

[orders]
wake_words = ["trinity"]
agent = "trinity"
debug = false

[record]
dir = "/home/kx/Documentos/jerga"

[notes]
dirs = ["/home/kx/Documentos/jerga/notas"]
'''


def _home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    return h


@pytest.fixture(autouse=True)
def _layout_linux(monkeypatch):
    """Estos tests son de layout Linux: lo fijan de verdad también en un runner Windows
    (que sin esto miraría AppData). test_rutas_de_windows parchea True él mismo."""
    monkeypatch.setattr(migrate.config, "IS_WINDOWS", False)


def _plantar_jerga(h: Path) -> None:
    """Instalación vieja con datos dentro: config, estado y notas."""
    cfg = h / ".config" / "jerga"
    cfg.mkdir(parents=True)
    (cfg / "config.toml").write_text(CONFIG_TOML, encoding="utf-8")
    st = h / ".local" / "state" / "jerga"
    (st / "trinity-sessions").mkdir(parents=True)
    (st / "trinity-sessions" / "sesion-1.json").write_text("{}", encoding="utf-8")
    (st / "trinity-pi.log").write_text("pi", encoding="utf-8")
    (st / "jerga.log").write_text("log", encoding="utf-8")
    notas = h / "Documents" / "jerga" / "notas"
    notas.mkdir(parents=True)
    (notas / "nota.ogg").write_bytes(b"audio")


def test_migracion_completa(tmp_path):
    h = _home(tmp_path)
    _plantar_jerga(h)

    msgs = migrate.run(home=h)

    assert len(msgs) == 6  # config movida + config.toml reescrito + estado + notas + [orders] enabled + [log] transcripts
    assert msgs[1].startswith("config.toml")
    assert msgs[4].startswith("config.toml: [orders] enabled = true")
    assert msgs[5] == MSJ_TRANSCRIPTS  # (#35): también es anterior a la clave del log
    # config: renombrada, backup del original intacto y valores reescritos
    assert not (h / ".config" / "jerga").exists()
    new_cfg = h / ".config" / "nyx"
    assert (new_cfg / "config.toml.pre-nyx").read_text(encoding="utf-8") == CONFIG_TOML
    with open(new_cfg / "config.toml", "rb") as f:
        data = config.tomllib.load(f)
    assert data["orders"]["wake_words"] == ["nyx"]
    assert data["orders"]["agent"] == "nyx-agent"
    assert data["orders"]["enabled"] is True  # config anterior a la clave: conserva las órdenes (spec 010)
    assert data["record"]["dir"] == "/home/kx/Documentos/nyx"
    assert data["notes"]["dirs"] == ["/home/kx/Documentos/nyx/notas"]
    assert data["stt"]["model"] == "small"  # lo demás, intacto
    assert data["log"] == {"transcripts": True}  # (#35): sección creada al final, nada más
    # estado: renombrado, con las piezas de trinity/jerga dentro
    assert not (h / ".local" / "state" / "jerga").exists()
    st = h / ".local" / "state" / "nyx"
    assert (st / "nyx-agent-sessions" / "sesion-1.json").read_text(encoding="utf-8") == "{}"
    assert (st / "nyx-agent-pi.log").read_text(encoding="utf-8") == "pi"
    assert (st / "nyx.log").read_text(encoding="utf-8") == "log"
    # notas: renombradas con los datos dentro
    assert not (h / "Documents" / "jerga").exists()
    assert (h / "Documents" / "nyx" / "notas" / "nota.ogg").read_bytes() == b"audio"


def test_segunda_pasada_no_toca_nada(tmp_path):
    h = _home(tmp_path)
    _plantar_jerga(h)
    migrate.run(home=h)
    huella = sorted(str(p.relative_to(h)) for p in h.rglob("*"))

    assert migrate.run(home=h) == []
    assert sorted(str(p.relative_to(h)) for p in h.rglob("*")) == huella


def test_vieja_y_nueva_a_la_vez_gana_la_nueva(tmp_path):
    h = _home(tmp_path)
    _plantar_jerga(h)
    # el usuario ya probó nyx antes de migrar: config, estado y notas nuevos
    (h / ".config" / "nyx").mkdir(parents=True)
    (h / ".config" / "nyx" / "config.toml").write_text('[ui]\nbackend = "tk"\n', encoding="utf-8")
    (h / ".local" / "state" / "nyx").mkdir(parents=True)
    (h / "Documents" / "nyx").mkdir(parents=True)  # todo convive

    msgs = migrate.run(home=h)

    assert len(msgs) == 5
    assert msgs[0].startswith("config") and "no se toca" in msgs[0]
    assert msgs[1].startswith("estado") and msgs[2].startswith("notas")
    assert msgs[3].startswith("config.toml: [orders] enabled = true")  # la nueva es anterior a la clave
    assert msgs[4] == MSJ_TRANSCRIPTS  # (#35): y a la del log
    # la vieja sigue viva y la nueva manda: nada se borra; la nueva solo recibe la clave
    assert (h / ".config" / "jerga" / "config.toml").exists()
    assert (h / ".config" / "jerga" / "config.toml").read_text(encoding="utf-8") == CONFIG_TOML
    assert (h / ".config" / "nyx" / "config.toml").read_text(encoding="utf-8") == '[ui]\nbackend = "tk"\n\n[orders]\nenabled = true\n' + SECCION_LOG
    assert (h / ".local" / "state" / "jerga" / "jerga.log").exists()
    assert (h / "Documents" / "jerga" / "notas" / "nota.ogg").exists()


def test_sin_nada_que_migrar(tmp_path):
    assert migrate.run(home=_home(tmp_path)) == []


def test_wake_trini_y_otras_palabras(tmp_path):
    h = _home(tmp_path)
    cfg = h / ".config" / "jerga"
    cfg.mkdir(parents=True)
    (cfg / "config.toml").write_text(
        '[orders]\nwake_words = ["trini", "jefe"]\nagent = "trini"\n', encoding="utf-8")

    msgs = migrate.run(home=h)

    assert len(msgs) == 4  # el directorio, la reescritura del config.toml, [orders] enabled y [log] transcripts
    with open(h / ".config" / "nyx" / "config.toml", "rb") as f:
        data = config.tomllib.load(f)
    assert data["orders"]["wake_words"] == ["nyx", "jefe"]  # las otras palabras sobreviven
    assert data["orders"]["agent"] == "nyx-agent"
    assert data["orders"]["enabled"] is True


def test_config_vacia_se_migra_igual(tmp_path):
    """Caso límite de la spec: dir viejo sin config.toml — migrar es barato y uniforme."""
    h = _home(tmp_path)
    (h / ".config" / "jerga").mkdir(parents=True)

    msgs = migrate.run(home=h)

    assert len(msgs) == 1
    assert (h / ".config" / "nyx").is_dir()
    assert not (h / ".config" / "nyx" / "config.toml").exists()
    assert not (h / ".config" / "nyx" / "config.toml.pre-nyx").exists()  # sin backup de nada


def test_solo_hay_notas(tmp_path):
    h = _home(tmp_path)
    (h / "Documents" / "jerga").mkdir(parents=True)

    msgs = migrate.run(home=h)

    assert len(msgs) == 1 and msgs[0].startswith("notas")
    assert (h / "Documents" / "nyx").is_dir()


def test_rutas_de_windows(monkeypatch, tmp_path):
    monkeypatch.setattr(migrate.config, "IS_WINDOWS", True)
    h = _home(tmp_path)
    (h / "AppData" / "Roaming" / "jerga").mkdir(parents=True)
    (h / "AppData" / "Roaming" / "jerga" / "config.toml").write_text(
        '[orders]\nwake_words = ["trinity"]\n', encoding="utf-8")
    (h / "AppData" / "Local" / "jerga").mkdir(parents=True)
    (h / "AppData" / "Local" / "jerga" / "trinity-pi.log").write_text("pi", encoding="utf-8")

    msgs = migrate.run(home=h)

    assert len(msgs) == 5  # config movida + config.toml reescrito + estado + [orders] enabled + [log] transcripts
    with open(h / "AppData" / "Roaming" / "nyx" / "config.toml", "rb") as f:
        assert config.tomllib.load(f)["orders"] == {"wake_words": ["nyx"], "enabled": True}
    assert (h / "AppData" / "Local" / "nyx" / "nyx-agent-pi.log").exists()


def test_error_de_movimiento_avisa_sin_perder_nada(monkeypatch, tmp_path):
    h = _home(tmp_path)
    _plantar_jerga(h)

    def denegado(src, dst):
        raise OSError("permiso denegado")

    monkeypatch.setattr(migrate.shutil, "move", denegado)
    msgs = migrate.run(home=h)

    assert len(msgs) == 3 and all("no pude" in m for m in msgs)
    assert (h / ".config" / "jerga" / "config.toml").exists()  # nada perdido
    assert (h / ".local" / "state" / "jerga" / "jerga.log").exists()
    assert (h / "Documents" / "jerga" / "notas" / "nota.ogg").exists()


def test_fallo_al_reescribir_config_no_rompe_nada(monkeypatch, tmp_path):
    h = _home(tmp_path)
    _plantar_jerga(h)

    def boom(path):
        raise OSError("solo lectura")

    monkeypatch.setattr(migrate, "_rewrite_config", boom)
    msgs = migrate.run(home=h)

    assert any("no pude reescribirlo" in m for m in msgs)
    # valores viejos intactos; solo se le añaden las dos claves (migraciones independientes)
    assert (h / ".config" / "nyx" / "config.toml").read_text(encoding="utf-8") == CONFIG_TOML.replace(
        "[orders]\n", "[orders]\nenabled = true\n") + SECCION_LOG
    assert (h / ".config" / "nyx" / "config.toml.pre-nyx").exists()  # backup a pesar de todo


def test_la_migracion_real_nunca_toca_el_home_del_runner():
    """Sin home inyectado, los pares apuntan a ~/.config|state y Documentos, no a tmp."""
    for label, old, new in migrate._pairs(None):
        assert label in ("config", "estado", "notas")
        assert "jerga" in old.name and new.name == "nyx"
        assert old.parent == new.parent


def test_renombres_internos_tambien_con_estado_ya_migrado(tmp_path):
    """Upgrade de nyx→nyx-agent: el estado ya está en la ruta nueva pero con nombres internos viejos."""
    h = _home(tmp_path)
    st = h / ".local" / "state" / "nyx"
    (st / "nyx-sessions").mkdir(parents=True)
    (st / "nyx-sessions" / "ses.json").write_text("{}", encoding="utf-8")
    (st / "nyx-pi.log").write_text("pi", encoding="utf-8")

    msgs = migrate.run(home=h)

    assert (st / "nyx-agent-sessions" / "ses.json").exists()
    assert (st / "nyx-agent-pi.log").exists()
    assert not (st / "nyx-sessions").exists()
    assert any("nyx-agent-sessions" in m for m in msgs)


# ------------------------------------------------- [orders] enabled (spec 010, M5)
# (#35) La migración de [log] transcripts corre tras la de órdenes en migrate.run(): toda config
# preexistente sin [log] recibe la sección al final y un mensaje más.
SECCION_LOG = "\n[log]\ntranscripts = true\n"
MSJ_TRANSCRIPTS = ("config.toml: [log] transcripts = true (config anterior sin la clave: "
                   "sigues guardando el texto en el log; ponlo a false para no guardarlo)")
CONFIG_SIN_CLAVE = '''# mi nyx de antes
[stt]
model = "small"

[orders]
wake_words = ["nyx"]

[llm]
enabled = false
'''


def _plantar_nyx(h: Path, text: str) -> Path:
    """En bytes: estos fixtures se comprueban con read_bytes() y write_text guardaría \r\n en Windows."""
    cfg = h / ".config" / "nyx"
    cfg.mkdir(parents=True)
    p = cfg / "config.toml"
    p.write_bytes(text.encode("utf-8"))
    return p


def test_config_preexistente_sin_clave_recibe_enabled_true_y_log(tmp_path):
    h = _home(tmp_path)
    p = _plantar_nyx(h, CONFIG_SIN_CLAVE)

    msgs = migrate.run(home=h)

    assert msgs == ["config.toml: [orders] enabled = true (config anterior sin la clave: conservas las órdenes)",
                    MSJ_TRANSCRIPTS]  # (#35): también es anterior a la clave del log
    assert p.read_text(encoding="utf-8") == CONFIG_SIN_CLAVE.replace("[orders]\n", "[orders]\nenabled = true\n") + SECCION_LOG
    with open(p, "rb") as f:
        assert config.tomllib.load(f)["orders"] == {"wake_words": ["nyx"], "enabled": True}


def test_config_preexistente_sin_seccion_orders_la_recibe_con_la_clave(tmp_path):
    h = _home(tmp_path)
    p = _plantar_nyx(h, '[stt]\nmodel = "small"\n')

    msgs = migrate.run(home=h)

    assert len(msgs) == 2 and "enabled = true" in msgs[0] and msgs[1] == MSJ_TRANSCRIPTS  # (#35): sin [log] tampoco
    assert p.read_text(encoding="utf-8") == '[stt]\nmodel = "small"\n\n[orders]\nenabled = true\n' + SECCION_LOG


@pytest.mark.parametrize("fallo", [OSError("solo lectura"), config.tomllib.TOMLDecodeError("Invalid value (at line 2, column 11)"),
                                   ValueError("no pude fijar [orders] enabled = true sin estropear el fichero; no se ha escrito nada")])
def test_fallo_al_fijar_enabled_avisa_sin_romper_el_arranque(monkeypatch, tmp_path, fallo):
    h = _home(tmp_path)
    p = _plantar_nyx(h, CONFIG_SIN_CLAVE)

    def boom(enabled, path=None):
        raise fallo

    monkeypatch.setattr(migrate.config, "set_orders_enabled", boom)

    # (#35): la del log es independiente y sí sale; [orders] queda intacto y sin marcador
    assert migrate.run(home=h) == [f"config.toml: no pude fijar [orders] enabled = true ({fallo}); nada se ha perdido",
                                   MSJ_TRANSCRIPTS]
    assert p.read_text(encoding="utf-8") == CONFIG_SIN_CLAVE + SECCION_LOG
    assert not (p.parent / migrate.config.ORDERS_MIGRATED_MARKER).exists()  # sin marcador: se reintenta


def test_config_preexistente_con_enabled_false_no_se_toca(tmp_path):
    h = _home(tmp_path)
    texto = CONFIG_SIN_CLAVE.replace('wake_words = ["nyx"]\n', 'wake_words = ["nyx"]\nenabled = false   # lo puse yo a false\n')
    p = _plantar_nyx(h, texto)

    assert migrate.run(home=h) == [MSJ_TRANSCRIPTS]  # (#35): [orders] no se toca; el [log] sí se crea
    assert p.read_bytes() == (texto + SECCION_LOG).encode("utf-8")


def test_instalacion_nueva_no_recibe_la_clave(tmp_path, monkeypatch):
    """La config la crea la nueva versión copiando el EJEMPLO: no cuenta como
    preexistente, así que la migración no le escribe la clave (empezará en dictar,
    D5), pero sí deja el marcador."""
    h = _home(tmp_path)
    ejemplo = tmp_path / "ejemplo.toml"
    ejemplo.write_bytes(CONFIG_SIN_CLAVE.encode("utf-8"))  # el ejemplo de esta versión, aún sin «enabled»
    sin_legacy = tmp_path / "no-hay" / "voice-agent.toml"
    p = h / ".config" / "nyx" / "config.toml"

    assert _arranque(h, monkeypatch, sin_legacy, ejemplo) == []  # primer arranque: la crea esta versión
    assert p.read_bytes() == CONFIG_SIN_CLAVE.encode("utf-8")  # sin la clave
    assert (p.parent / migrate.config.ORDERS_MIGRATED_MARKER).exists()
    viejo = (1_700_000_000,) * 2
    os.utime(p, viejo)
    assert _arranque(h, monkeypatch, sin_legacy, ejemplo) == [] and p.stat().st_mtime == viejo[0]  # 2.º: nada


def test_ya_migrada_no_se_reescribe_ni_aunque_el_usuario_la_cambie(tmp_path):
    h = _home(tmp_path)
    p = _plantar_nyx(h, CONFIG_SIN_CLAVE)
    migrate.run(home=h)
    viejo = (1_700_000_000, 1_700_000_000)
    os.utime(p, viejo)

    assert migrate.run(home=h) == [] and migrate.run(home=h) == []  # segunda y tercera pasada
    assert p.stat().st_mtime == viejo[0]  # no se reescribe en absoluto

    en_dictar = CONFIG_SIN_CLAVE.replace("[orders]\n", "[orders]\nenabled = false\n")
    p.write_text(en_dictar, encoding="utf-8")  # el usuario pasó a dictar entre medias
    os.utime(p, viejo)
    assert migrate.run(home=h) == []
    assert p.read_text(encoding="utf-8") == en_dictar and p.stat().st_mtime == viejo[0]


# ---------------------------------------------------- LEGACY_CONFIG (review #14, F2)
LEGACY_SIN_ORDERS = '''[stt]
model = "small"
language = "es"

[output]
method = "paste"
'''
MSJ_ENABLED = "[migración] config.toml: [orders] enabled = true (config anterior sin la clave: conservas las órdenes)"


def _arranque(h: Path, monkeypatch, legacy: Path, ejemplo: Path, clave: str = "[orders]") -> list[str]:
    """Orden real de app.main(): migrate.run() primero; luego config.load() → ensure_config().
    Devuelve las líneas [migración] sobre [orders] (o la sección que diga `clave`) que han llegado al log."""
    cfg_dir = h / ".config" / "nyx"
    for attr, val in (("CONFIG_DIR", cfg_dir), ("CONFIG_PATH", cfg_dir / "config.toml"),
                      ("LEGACY_CONFIG", legacy), ("EXAMPLE_PATH", ejemplo)):
        monkeypatch.setattr(migrate.config, attr, val)
    lineas: list[str] = []
    monkeypatch.setattr(migrate.config, "log", lambda *parts: lineas.append(" ".join(str(p) for p in parts)))
    lineas += [f"[migración] {m}" for m in migrate.run(home=h)]  # main() loguea así los de run()
    migrate.config.load()
    return [linea for linea in lineas if linea.startswith(f"[migración] config.toml: {clave}")]


def _legacy_y_ejemplo(tmp_path: Path, texto_legacy: str) -> tuple[Path, Path]:
    legacy = tmp_path / "voice-agent" / "config.toml"
    legacy.parent.mkdir()
    legacy.write_bytes(texto_legacy.encode("utf-8"))  # en bytes: el test lo compara con read_bytes()
    ejemplo = tmp_path / "ejemplo.toml"
    ejemplo.write_text('[ui]\nbackend = "tk"\n', encoding="utf-8")
    return legacy, ejemplo


def test_legacy_sin_orders_recibe_enabled_true_en_el_primer_arranque(tmp_path, monkeypatch):
    """La config copiada de ~/.config/voice-agent es de un usuario ANTERIOR a esta
    versión (las órdenes nacen con el rename a jerga): cuenta como preexistente y se
    evalúa en ese mismo paso."""
    h = _home(tmp_path)
    legacy, ejemplo = _legacy_y_ejemplo(tmp_path, LEGACY_SIN_ORDERS)
    p = h / ".config" / "nyx" / "config.toml"

    assert _arranque(h, monkeypatch, legacy, ejemplo) == [MSJ_ENABLED]
    assert p.read_text(encoding="utf-8") == LEGACY_SIN_ORDERS + "\n[orders]\nenabled = true\n" + SECCION_LOG  # (#35)
    assert (p.parent / migrate.config.ORDERS_MIGRATED_MARKER).exists()
    viejo = (1_700_000_000,) * 2
    os.utime(p, viejo)
    assert _arranque(h, monkeypatch, legacy, ejemplo) == [] and p.stat().st_mtime == viejo[0]  # 2.º: nada


def test_legacy_con_enabled_false_no_se_toca_pero_se_marca(tmp_path, monkeypatch):
    h = _home(tmp_path)
    texto = LEGACY_SIN_ORDERS + '\n[orders]\nenabled = false\n'
    legacy, ejemplo = _legacy_y_ejemplo(tmp_path, texto)
    p = h / ".config" / "nyx" / "config.toml"

    assert _arranque(h, monkeypatch, legacy, ejemplo) == []
    assert p.read_bytes() == (texto + SECCION_LOG).encode("utf-8")  # (#35): [orders] intacto; [log] creado
    assert (p.parent / migrate.config.ORDERS_MIGRATED_MARKER).exists()


# ------------------------------------------------- [log] transcripts (spec 031, M2, #35)
# Hasta ahora el log guardaba todo lo dictado; con #35 es opt-in. Una config PREEXISTENTE sin la
# clave recibe «transcripts = true» una sola vez (quien minaba el log no pierde el flujo); la que
# crea esta versión empieza sin la clave (efectivo false). [orders] enabled ya está en todas estas
# configs: solo la migración de [log] tiene algo que decir.
CONFIG_PREVIA = '''# mi nyx de antes
[stt]
model = "small"

[orders]
enabled = true   # la de la migración de órdenes

[llm]
enabled = false
'''
CONFIG_PREVIA_CON_LOG = CONFIG_PREVIA + '''
[log]
# el nivel que me gusta
level = "debug"   # detallado
'''
def _sin_marcadores(h: Path) -> Path:
    """El dir de config con una config preexistente y sin ningún marcador de migración."""
    p = _plantar_nyx(h, CONFIG_PREVIA)
    for marcador in (config.ORDERS_MIGRATED_MARKER, config.LOG_MIGRATED_MARKER):
        (p.parent / marcador).unlink(missing_ok=True)
    return p


def test_config_preexistente_sin_seccion_log_la_recibe_con_transcripts_true_y_lo_dice(tmp_path):
    h = _home(tmp_path)
    p = _sin_marcadores(h)
    (p.parent / config.ORDERS_MIGRATED_MARKER).touch()  # la de órdenes, ya evaluada: aquí solo habla [log]

    assert migrate.run(home=h) == [MSJ_TRANSCRIPTS]
    assert p.read_bytes() == (CONFIG_PREVIA + "\n[log]\ntranscripts = true\n").encode("utf-8")
    with open(p, "rb") as f:
        assert config.tomllib.load(f)["log"] == {"transcripts": True}
    assert (p.parent / config.LOG_MIGRATED_MARKER).exists()


def test_config_preexistente_con_log_del_usuario_sin_la_clave_recibe_true_conservando_comentarios(tmp_path):
    h = _home(tmp_path)
    p = _plantar_nyx(h, CONFIG_PREVIA_CON_LOG)
    (p.parent / config.ORDERS_MIGRATED_MARKER).touch()

    assert migrate.run(home=h) == [MSJ_TRANSCRIPTS]
    assert p.read_bytes() == CONFIG_PREVIA_CON_LOG.replace("[log]\n", "[log]\ntranscripts = true\n").encode("utf-8")
    with open(p, "rb") as f:
        assert config.tomllib.load(f)["log"] == {"transcripts": True, "level": "debug"}  # lo del usuario, intacto


def test_ya_migrada_transcripts_no_se_reescribe_ni_aunque_el_usuario_la_cambie(tmp_path):
    h = _home(tmp_path)
    p = _sin_marcadores(h)
    migrate.run(home=h)
    assert (p.parent / config.LOG_MIGRATED_MARKER).exists()
    viejo = (1_700_000_000, 1_700_000_000)
    os.utime(p, viejo)

    assert migrate.run(home=h) == [] and migrate.run(home=h) == []  # segunda y tercera pasada
    assert p.stat().st_mtime == viejo[0]  # no se reescribe en absoluto

    en_privado = CONFIG_PREVIA_CON_LOG.replace("[log]\n", "[log]\ntranscripts = false   # lo puse yo\n")
    p.write_text(en_privado, encoding="utf-8")  # el usuario pasó a false entre medias
    os.utime(p, viejo)
    assert migrate.run(home=h) == []
    assert p.read_text(encoding="utf-8") == en_privado and p.stat().st_mtime == viejo[0]


@pytest.mark.parametrize("valor", ["false", "true"])
def test_config_preexistente_con_transcripts_puesto_no_se_toca_pero_se_marca(tmp_path, valor):
    h = _home(tmp_path)
    texto = CONFIG_PREVIA_CON_LOG.replace("level = \"debug\"   # detallado\n",
                                          f"level = \"debug\"   # detallado\ntranscripts = {valor}   # lo puse yo\n")
    p = _plantar_nyx(h, texto)
    (p.parent / config.ORDERS_MIGRATED_MARKER).touch()

    assert migrate.run(home=h) == []  # nada que decir: no se ha escrito nada
    assert p.read_bytes() == texto.encode("utf-8")
    assert (p.parent / config.LOG_MIGRATED_MARKER).exists()  # evaluada: no se vuelve a mirar


def test_instalacion_nueva_no_recibe_la_clave_y_rige_false(tmp_path, monkeypatch):
    """La config la crea la nueva versión copiando el EJEMPLO (con la línea comentada): no es
    preexistente, así que no recibe la clave y rige false; sí queda el marcador."""
    h = _home(tmp_path)
    ejemplo = tmp_path / "ejemplo.toml"
    ejemplo.write_bytes(b'[orders]\nenabled = false\n\n[log]\nlevel = "info"\n# transcripts = false\n')
    sin_legacy = tmp_path / "no-hay" / "voice-agent.toml"
    p = h / ".config" / "nyx" / "config.toml"

    assert _arranque(h, monkeypatch, sin_legacy, ejemplo) == []  # primer arranque: la crea esta versión
    assert p.read_bytes() == ejemplo.read_bytes()  # sin la clave (criterio 3 literal)
    assert (p.parent / migrate.config.LOG_MIGRATED_MARKER).exists()
    assert migrate.config.LOG_TRANSCRIPTS is False and migrate.config.load()["log"]["transcripts"] is False
    viejo = (1_700_000_000,) * 2
    os.utime(p, viejo)
    assert _arranque(h, monkeypatch, sin_legacy, ejemplo) == [] and p.stat().st_mtime == viejo[0]  # 2.º: nada


def test_legacy_sin_log_recibe_transcripts_true_en_el_primer_arranque_y_el_log_lo_dice(tmp_path, monkeypatch):
    """La config copiada de ~/.config/voice-agent es de un usuario ANTERIOR a esta versión: cuenta
    como preexistente y recibe true en ese mismo paso, con su línea [migración] en el log."""
    h = _home(tmp_path)
    legacy, ejemplo = _legacy_y_ejemplo(tmp_path, LEGACY_SIN_ORDERS + '\n[orders]\nenabled = false\n')
    p = h / ".config" / "nyx" / "config.toml"

    assert _arranque(h, monkeypatch, legacy, ejemplo, clave="[log]") == [f"[migración] {MSJ_TRANSCRIPTS}"]
    assert p.read_bytes() == (LEGACY_SIN_ORDERS + '\n[orders]\nenabled = false\n' + "\n[log]\ntranscripts = true\n").encode("utf-8")
    assert (p.parent / migrate.config.LOG_MIGRATED_MARKER).exists()
    assert migrate.config.LOG_TRANSCRIPTS is True  # lo que rige tras cargarla
    viejo = (1_700_000_000,) * 2
    os.utime(p, viejo)
    assert _arranque(h, monkeypatch, legacy, ejemplo, clave="[log]") == [] and p.stat().st_mtime == viejo[0]  # 2.º: nada


@pytest.mark.parametrize("fallo", [OSError("solo lectura"), config.tomllib.TOMLDecodeError("Invalid value (at line 2, column 11)"),
                                   config.tomllib.TOMLDecodeError("el resultado no sería TOML válido (Cannot declare (log) twice); no se ha escrito nada"),
                                   ValueError("no pude fijar [log] transcripts = true sin estropear el fichero; no se ha escrito nada")],
                         ids=["oserror", "toml-roto", "inline", "otra-cosa-cambiada"])
def test_fallo_al_fijar_transcripts_avisa_sin_romper_el_arranque(monkeypatch, tmp_path, fallo):
    h = _home(tmp_path)
    p = _sin_marcadores(h)

    def boom(section, key, value, path=None):
        assert (section, key, value) == ("log", "transcripts", True) and path == p
        raise fallo

    monkeypatch.setattr(migrate.config, "set_bool_key", boom)

    assert migrate.run(home=h) == [f"config.toml: no pude fijar [log] transcripts = true ({fallo}); nada se ha perdido"]
    assert p.read_text(encoding="utf-8") == CONFIG_PREVIA
    assert not (p.parent / migrate.config.LOG_MIGRATED_MARKER).exists()  # sin marcador: se reintenta


def test_log_como_tabla_inline_sin_la_clave_falla_a_salvo(tmp_path):
    """El escritor no tiene cabecera bajo la que poner la clave y declarar [log] al final sería
    inválido: nada se escribe, se avisa y se reintenta en el próximo arranque."""
    h = _home(tmp_path)
    p = _plantar_nyx(h, 'log = { level = "debug" }\n\n[orders]\nenabled = false\n')
    (p.parent / config.ORDERS_MIGRATED_MARKER).touch()

    msgs = migrate.run(home=h)

    assert len(msgs) == 1 and msgs[0].startswith("config.toml: no pude fijar [log] transcripts = true (")
    assert "Cannot declare" in msgs[0]
    assert p.read_text(encoding="utf-8") == 'log = { level = "debug" }\n\n[orders]\nenabled = false\n'
    assert not (p.parent / config.LOG_MIGRATED_MARKER).exists()
