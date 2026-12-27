"""El log de nyx (spec 031, M3/M4 — #32): línea con fecha y nivel, filtro por `[log] level` y
rotación a 1 MiB. Todo bajo el LOG_PATH temporal de conftest y con LOG_MAX_BYTES pequeño: nunca
el log real del runner."""
from __future__ import annotations

import ast
import inspect
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from nyx import config

RAIZ = Path(__file__).resolve().parent.parent

FORMATO = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (DEBUG|INFO|WARN|ERROR) (.*)$")
NIVELES = ("debug", "info", "warn", "error")


def _al_fichero(monkeypatch) -> None:
    """log() abre el LOG_PATH temporal del test en lugar del sumidero de conftest."""
    monkeypatch.setattr(config, "_log_file", None)


def _salida(capsys) -> list[str]:
    return capsys.readouterr().out.splitlines()


def _fichero() -> list[str]:
    return config.LOG_PATH.read_text(encoding="utf-8").splitlines() if config.LOG_PATH.exists() else []


def _nivel_y_mensaje(lineas: list[str]) -> list[str]:
    """`NIVEL mensaje` de cada línea, exigiendo el formato completo y la fecha de hoy."""
    out = []
    for linea in lineas:
        m = FORMATO.match(linea)
        assert m, f"formato de línea: {linea!r}"
        assert m[1][:10] == time.strftime("%Y-%m-%d")
        out.append(f"{m[2]} {m[3]}")
    return out


# --- criterios 1 y 3: `AAAA-MM-DD HH:MM:SS NIVEL mensaje`, con el nivel filtrando -----------------
def test_una_linea_lleva_fecha_nivel_y_mensaje_en_la_salida_y_en_el_fichero(capsys, monkeypatch):
    """Escrita antes de load() (las migraciones del arranque): sin config cargada rige info y el
    formato nuevo, sin error."""
    _al_fichero(monkeypatch)
    config.log("hola", 42, "[stt 0.42s]")
    [salida] = _salida(capsys)
    assert _nivel_y_mensaje([salida]) == ["INFO hola 42 [stt 0.42s]"]
    assert _fichero() == [salida]  # el fichero recibe la misma línea que la salida


@pytest.mark.parametrize("configurado, visibles", [
    ("info", ["INFO línea info", "WARN línea warn", "ERROR línea error"]),  # criterio 1 (defecto): debug no aparece
    ("debug", ["DEBUG línea debug", "INFO línea info", "WARN línea warn", "ERROR línea error"]),
    ("warn", ["WARN línea warn", "ERROR línea error"]),
    ("error", ["ERROR línea error"]),
], ids=["info", "debug", "warn", "error"])
def test_el_nivel_configurado_filtra_lo_mismo_la_salida_y_el_fichero(capsys, monkeypatch, configurado, visibles):
    _al_fichero(monkeypatch)
    monkeypatch.setattr(config, "LOG_LEVEL", configurado)
    for nivel in NIVELES:
        config.log(f"línea {nivel}", level=nivel)
    assert _nivel_y_mensaje(_salida(capsys)) == visibles
    assert _nivel_y_mensaje(_fichero()) == visibles


def test_sin_nivel_la_llamada_es_info_las_llamadas_existentes_siguen_validas(capsys, monkeypatch):
    _al_fichero(monkeypatch)
    config.log("[modo] dictar → ordenes (origen: CLI)")  # las 69 llamadas existentes no pasan level
    assert _nivel_y_mensaje(_salida(capsys)) == ["INFO [modo] dictar → ordenes (origen: CLI)"]


def test_level_es_solo_por_clave():
    """API fijada: `log(*parts, level="info")`; nada posicional después de las partes del mensaje."""
    parametros = inspect.signature(config.log).parameters
    assert list(parametros) == ["parts", "level"]
    assert parametros["level"].kind is inspect.Parameter.KEYWORD_ONLY and parametros["level"].default == "info"


# --- criterio 2: `[log] level` de la config fija LOG_LEVEL --------------------------------------------
def _config_en(tmp_path, monkeypatch, texto: str) -> None:
    """`texto` como config.toml de un dir temporal: nyx la lee ahí (nunca la real del runner)."""
    p = tmp_path / "nyx" / "config.toml"
    p.parent.mkdir(parents=True)
    p.write_text(texto, encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", p)
    monkeypatch.setattr(config, "CONFIG_DIR", p.parent)
    monkeypatch.setattr(config, "LEGACY_CONFIG", tmp_path / "no-hay" / "legacy.toml")


@pytest.mark.parametrize("nivel", NIVELES)
def test_load_fija_el_nivel_desde_la_config(tmp_path, monkeypatch, nivel):
    _config_en(tmp_path, monkeypatch, f'[log]\nlevel = "{nivel}"\n')
    monkeypatch.setattr(config, "LOG_LEVEL", "debug")  # venga de donde venga: manda la config
    cfg = config.load()
    assert config.LOG_LEVEL == nivel and cfg["log"]["level"] == nivel


def test_sin_log_level_en_la_config_rige_info(tmp_path, monkeypatch):
    _config_en(tmp_path, monkeypatch, '[stt]\nmodel = "small"\n')
    monkeypatch.setattr(config, "LOG_LEVEL", "debug")
    assert config.load()["log"]["level"] == "info" and config.LOG_LEVEL == "info"


def test_el_defecto_del_nivel_es_info():
    assert config.DEFAULTS["log"] == {"level": "info"}


@pytest.mark.parametrize("valor, leido", [('"verbose"', "'verbose'"), ('"warning"', "'warning'"), ("3", "3"), ("true", "True")],
                         ids=["palabra", "nombre-de-python", "numero", "bool"])
def test_nivel_invalido_deja_info_y_avisa(tmp_path, monkeypatch, capsys, valor, leido):
    """Ojo: no hay caída silenciosa — el usuario ve por qué no tiene el nivel que pidió."""
    _config_en(tmp_path, monkeypatch, f"[log]\nlevel = {valor}\n")
    cfg = config.load()
    assert config.LOG_LEVEL == "info" and cfg["log"]["level"] == "info"
    [aviso] = capsys.readouterr().out.splitlines()
    assert _nivel_y_mensaje([aviso]) == [f"WARN [log] level = {leido} no vale (debug | info | warn | error); rige info"]


def test_nivel_valido_no_avisa(tmp_path, monkeypatch, capsys):
    _config_en(tmp_path, monkeypatch, '[log]\nlevel = "debug"\n')
    config.load()
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("escrito", ["DEBUG", "Warn "], ids=["mayusculas", "mayusculas-y-espacios"])
def test_el_nivel_de_la_config_no_distingue_mayusculas(tmp_path, monkeypatch, capsys, escrito):
    """Ruling: `DEBUG` es lo que el usuario quiso decir; no hay motivo para caer a info con aviso."""
    _config_en(tmp_path, monkeypatch, f'[log]\nlevel = "{escrito}"\n')
    cfg = config.load()
    assert config.LOG_LEVEL == escrito.strip().lower() and cfg["log"]["level"] == config.LOG_LEVEL
    assert capsys.readouterr().out == ""


# --- criterio 4: rotación a LOG_MAX_BYTES; solo el proceso del servicio rota ------------------------
def _rotado():
    return config.LOG_PATH.with_name(config.LOG_PATH.name + ".1")


def _servicio(monkeypatch, umbral: int = 200) -> None:
    """Este proceso finge ser el de `nyx run`: el único que rota, con el umbral pequeño."""
    monkeypatch.setattr(config, "LOG_ROTATE", True)
    monkeypatch.setattr(config, "LOG_MAX_BYTES", umbral)
    _al_fichero(monkeypatch)
    config.STATE_DIR.mkdir(parents=True, exist_ok=True)


def test_el_servicio_rota_al_superar_el_umbral_y_sigue_escribiendo_en_el_nuevo(capsys, monkeypatch):
    _servicio(monkeypatch, umbral=200)
    viejo = "línea vieja\n" * 20  # 260 bytes: más que el umbral
    config.LOG_PATH.write_text(viejo, encoding="utf-8")
    _rotado().write_text("el .1 de la rotación anterior\n", encoding="utf-8")
    config.log("la que rota")
    assert _rotado().read_text(encoding="utf-8") == viejo  # el contenido previo pasa a .1, reemplazando al .1 anterior
    assert _nivel_y_mensaje(_fichero()) == ["INFO la que rota"]  # y la línea va a un nyx.log nuevo
    config.log("y sigue aquí")
    assert _nivel_y_mensaje(_fichero()) == ["INFO la que rota", "INFO y sigue aquí"]  # sigue en el nuevo
    assert _rotado().read_text(encoding="utf-8") == viejo  # sin rotar otra vez: el nuevo no llega al umbral
    assert len(_salida(capsys)) == 2  # por la salida pasaron igual


def test_por_debajo_del_umbral_no_rota(monkeypatch):
    _servicio(monkeypatch, umbral=10_000)
    for i in range(5):
        config.log(f"línea {i}")
    assert not _rotado().exists() and len(_fichero()) == 5


def test_quien_no_es_el_servicio_no_rota_nunca_aunque_pase_del_umbral(monkeypatch):
    monkeypatch.setattr(config, "LOG_MAX_BYTES", 50)  # LOG_ROTATE sigue False: un CLI, el tray…
    _al_fichero(monkeypatch)
    for i in range(5):
        config.log(f"línea {i} más larga que el umbral")
    assert not _rotado().exists() and len(_fichero()) == 5


def test_el_umbral_es_un_mebi():
    assert config.LOG_MAX_BYTES == 1024 * 1024


def test_solo_el_proceso_del_servicio_marca_que_rota(monkeypatch, tmp_path):
    """`nyx run` (app.run()) es el proceso que rota; ningún otro lo hace."""
    import test_modo as arnes

    # con una config propia ([tray] enabled = false), como el resto de test_modo: sobre el EJEMPLO
    # el servicio lanzaba `nyx tray` de verdad y su main() tocaba el HOME del runner (incidente de #35)
    arnes._config_en(tmp_path, monkeypatch, arnes.CFG_SIN_CLAVE)

    def _hijo_de_verdad(cmd, *_a, **_k):
        raise AssertionError(f"el servicio lanzó un proceso de verdad ({cmd}): la config del test no lo pide")

    monkeypatch.setattr(subprocess, "Popen", _hijo_de_verdad)  # segundo cinturón: sin tray no hay hijo
    arnes._arrancar(monkeypatch, tmp_path)  # arranca el servicio con todo falso, como en test_modo
    assert config.LOG_ROTATE is True


# --- criterio 5: nadie que no sea el servicio escribe en el viejo tras una rotación ------------------
def _handles_hacia(path: Path) -> list[str]:
    """Los fd de este proceso abiertos hacia `path` ([] donde no hay /proc, como en Windows)."""
    if not Path("/proc/self/fd").is_dir():
        return []
    suyo = os.stat(path)
    abiertos = []
    for fd in os.listdir("/proc/self/fd"):
        try:
            mio = os.stat(f"/proc/self/fd/{fd}")
        except OSError:
            continue
        if (mio.st_dev, mio.st_ino) == (suyo.st_dev, suyo.st_ino):
            abiertos.append(fd)
    return abiertos


def test_quien_no_es_el_servicio_no_deja_el_fichero_abierto(monkeypatch):
    """Ruling del orquestador (Windows): un CLI o el tray no guarda handle — cada línea abre LOG_PATH
    en append, escribe y cierra. Así nunca escribe en el viejo tras una rotación (cada escritura abre
    el camino actual) ni impide la del servicio: en Windows un fichero abierto no se puede renombrar,
    y un handle persistente en el tray bloqueaba la rotación toda la sesión."""
    monkeypatch.setattr(config, "LOG_ROTATE", False)
    _al_fichero(monkeypatch)
    config.log("primera")
    config.log("segunda")
    assert _nivel_y_mensaje(_fichero()) == ["INFO primera", "INFO segunda"]
    assert config._log_file is None  # sin handle persistente
    assert _handles_hacia(config.LOG_PATH) == []  # ni abierto por otro sitio (Linux: /proc/self/fd)


HIJO = """
import sys
from pathlib import Path
from nyx import config
config.LOG_PATH = Path(sys.argv[1])
config.STATE_DIR = config.LOG_PATH.parent  # nunca el estado real del runner
config.log("del hijo antes")  # no es el servicio (LOG_ROTATE es False): abre, escribe y cierra
print("listo", flush=True)
sys.stdin.readline()  # mientras tanto el servicio rota
config.log("del hijo después")
"""


def test_otro_proceso_que_escribio_antes_pasa_al_actual_cuando_el_servicio_rota(tmp_path, monkeypatch, capsys):
    """De verdad en dos procesos: el hijo (no es el servicio) escribe antes, el servicio rota, y la
    línea siguiente del hijo va al nyx.log actual, no al .1. También en Windows: el hijo no tiene el
    fichero abierto mientras espera (abre, escribe y cierra), así que el reemplazo del servicio sale."""
    log = tmp_path / "estado" / "nyx.log"
    log.parent.mkdir(parents=True)
    # la fecha de hoy: _nivel_y_mensaje la exige, y una fecha fija dejaba la suite roja al cambiar de día
    log.write_text(f"{time.strftime('%Y-%m-%d')} 01:00:00 INFO de hace tiempo\n", encoding="utf-8")
    entorno = {**os.environ, "HOME": str(tmp_path / "home"), "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
               "XDG_STATE_HOME": str(tmp_path / "estado"), "APPDATA": str(tmp_path / "roaming"),
               "LOCALAPPDATA": str(tmp_path / "local"), "PYTHONPATH": str(RAIZ)}  # nunca el hogar real
    hijo = subprocess.Popen([sys.executable, "-c", HIJO, str(log)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True, env=entorno)
    try:
        for linea in hijo.stdout:  # espera a que haya escrito con el log abierto
            if linea.strip() == "listo":  # strip: en Windows la línea llega con \r\n
                break
        else:
            raise AssertionError("el hijo no llegó a abrir el log")
        monkeypatch.setattr(config, "LOG_PATH", log)  # este proceso es el servicio
        _servicio(monkeypatch, umbral=1)
        config.log("del servicio, que rota")
        assert _nivel_y_mensaje(_rotado().read_text(encoding="utf-8").splitlines()) == [
            "INFO de hace tiempo", "INFO del hijo antes"]
        assert _nivel_y_mensaje(_fichero()) == ["INFO del servicio, que rota"]
        hijo.stdin.write("\n")
        hijo.stdin.flush()
        assert hijo.wait(timeout=20) == 0
    finally:
        if hijo.poll() is None:
            hijo.kill()
            hijo.wait(timeout=5)
        hijo.stdin.close(), hijo.stdout.close()
    assert _nivel_y_mensaje(_fichero()) == ["INFO del servicio, que rota", "INFO del hijo después"]  # el actual
    assert "después" not in _rotado().read_text(encoding="utf-8")  # no al .1
    assert len(_salida(capsys)) == 1  # lo del hijo salió por su propia salida estándar


def test_si_no_puede_reemplazar_sigue_escribiendo_sin_rotar_y_no_pierde_la_linea(monkeypatch, capsys):
    """Windows: el .1 (o el log) abierto por otro proceso de nyx → OSError al reemplazar. La línea
    se escribe igual, el servicio sigue y la rotación se reintenta en la línea siguiente."""
    _servicio(monkeypatch, umbral=10)
    config.log("primera")

    def ocupado(*_):
        raise PermissionError(32, "el fichero lo tiene abierto otro proceso")

    with monkeypatch.context() as m:
        m.setattr(config.os, "replace", ocupado)
        config.log("mientras está ocupado")
    assert _nivel_y_mensaje(_fichero()) == ["INFO primera", "INFO mientras está ocupado"]
    assert not _rotado().exists() and len(_salida(capsys)) == 2
    config.log("cuando ya no lo está")
    assert _nivel_y_mensaje(_rotado().read_text(encoding="utf-8").splitlines()) == ["INFO primera", "INFO mientras está ocupado"]
    assert _nivel_y_mensaje(_fichero()) == ["INFO cuando ya no lo está"]


def test_varios_hilos_del_servicio_rotando_y_escribiendo_no_se_pierde_ninguna_linea(monkeypatch):
    """Guarda (no vino de un rojo: la carrera es de hilos): el candado de log() hace que rotar y
    escribir desde varios hilos a la vez deje todas las líneas enteras, sin excepciones. Los hilos
    terminan antes de que acabe el test (ninguno escribe en ningún log después)."""
    _servicio(monkeypatch, umbral=1500)  # 40 líneas × ~55 bytes: rota exactamente una vez
    hilos, fallos = [], []

    def escribir(n: int) -> None:
        try:
            for i in range(10):
                config.log(f"hilo {n} línea {i} {'x' * 20}")
        except Exception as e:  # noqa: BLE001  (loguear no puede tumbar un hilo del servicio)
            fallos.append(e)

    listo = threading.Barrier(4)

    def correr(n: int) -> None:
        listo.wait(timeout=5)
        escribir(n)

    for n in range(4):
        hilos.append(threading.Thread(target=correr, args=(n,), daemon=True))
        hilos[-1].start()
    for h in hilos:
        h.join(timeout=10)
        assert not h.is_alive()
    assert fallos == []
    todo = _fichero() + (_rotado().read_text(encoding="utf-8").splitlines() if _rotado().exists() else [])
    assert sorted(_nivel_y_mensaje(todo)) == sorted(f"INFO hilo {n} línea {i} {'x' * 20}" for n in range(4) for i in range(10))
    assert _rotado().exists() and 0 < len(_fichero()) < 40  # rotó: hay líneas en cada uno


# --- criterio 7: fallo del que nyx se recupera sola = warn; fallo sin recuperación = error -------------
def test_llm_caido_con_llm_activado_es_warn_y_se_usa_el_texto_sin_corregir(monkeypatch, capsys):
    import httpx

    from nyx.postprocess import PostProcessor

    def caido(*_a, **_k):
        raise httpx.ConnectError("ollama no responde")

    monkeypatch.setattr(httpx, "post", caido)
    post = PostProcessor({}, {"enabled": True, "url": "http://localhost:11434", "model": "m", "timeout": 1.0}, [], {})
    _al_fichero(monkeypatch)
    assert post.apply_llm("guit pus") == "guit pus"  # nyx sigue con lo dictado
    assert _nivel_y_mensaje(_salida(capsys)) == ["WARN [llm] fallo, uso texto sin corregir: ollama no responde"]
    assert _nivel_y_mensaje(_fichero()) == ["WARN [llm] fallo, uso texto sin corregir: ollama no responde"]


def test_cuda_que_cae_a_cpu_es_warn(monkeypatch, capsys):
    from nyx import stt

    monkeypatch.setattr(stt, "cuda_available", lambda: True)
    t = stt.Transcriber(dict(config.DEFAULTS["stt"]))

    def cargar(device: str) -> None:
        if device == "cuda":
            raise RuntimeError("libcublas.so.12: no existe")
        t.model, t.device = object(), device

    monkeypatch.setattr(t, "_load", cargar)
    _al_fichero(monkeypatch)
    t.load()
    assert t.device == "cpu"
    assert _nivel_y_mensaje(_salida(capsys)) == [
        "WARN [stt] CUDA falló (libcublas.so.12: no existe); uso CPU. Instala el extra [cuda] para usar la GPU."]


def test_toda_llamada_de_log_lleva_un_nivel_de_la_lista_o_ninguno():
    """Guarda: log() no lanza nunca, así que una errata en un nivel (level="warning") no fallaría
    en ningún sitio — se escribiría tal cual, contando como info. Aquí sí falla."""
    llamadas = 0
    for fichero in sorted((RAIZ / "nyx").rglob("*.py")):
        for nodo in ast.walk(ast.parse(fichero.read_text(encoding="utf-8"), str(fichero))):
            if isinstance(nodo, ast.Call) and isinstance(nodo.func, ast.Name) and nodo.func.id == "log":
                llamadas += 1
                nivel = next((k.value for k in nodo.keywords if k.arg == "level"), None)
                valores = [nivel] if isinstance(nivel, ast.Constant) else (
                    [nivel.body, nivel.orelse] if isinstance(nivel, ast.IfExp) else [])  # «✘» → error, si no info
                assert nivel is None or all(isinstance(v, ast.Constant) and v.value in NIVELES for v in valores), \
                    f"{fichero.relative_to(RAIZ)}:{nodo.lineno}: level={ast.dump(nivel) if nivel is not None else None}"
    assert llamadas >= 69


# --- criterio 8: documentación; el doctor sigue imprimiendo la ruta del log -------------------------
def test_el_ejemplo_documenta_log_level():
    texto = (RAIZ / "nyx" / "config.example.toml").read_text(encoding="utf-8")
    assert config.tomllib.loads(texto)["log"] == {"level": "info"}  # válido, y lo que rige por defecto
    bloque = texto[texto.index("[log]"):]
    assert all(nivel in bloque for nivel in NIVELES)  # el comentario nombra los cuatro
    assert texto.count("[log]") == 1


def test_el_readme_explica_los_niveles_la_rotacion_y_el_journal():
    readme = (RAIZ / "README.md").read_text(encoding="utf-8")
    seccion = readme[readme.index("## Configuración"):readme.index("## Compatibilidad")]
    assert "`[log] level`" in seccion and all(nivel in seccion for nivel in NIVELES)
    assert "1 MiB" in seccion and "nyx.log.1" in seccion  # la rotación
    assert "journalctl" in seccion and "mismo formato" in seccion  # la salida del servicio, igual


# --- ronda de arreglo (I1/M1): `[log]` que no es una tabla; el `[log]` devuelto es un dict nuevo --------
@pytest.mark.parametrize("texto", ['log = "debug"\n', "[[log]]\nlevel = \"debug\"\n"], ids=["log-clave", "log-array-de-tablas"])
def test_log_que_no_es_una_tabla_no_tira_load_deja_info_y_avisa(tmp_path, monkeypatch, capsys, texto):
    """`log = "debug"` en vez de `[log]` + `level`: error natural con una clave nueva. Antes del
    arreglo load() lanzaba TypeError y caía todo comando que carga la config (systemd reinicia en
    bucle). Rige info y UNA línea warn que dice que lo malo era la sección, no el nivel."""
    _config_en(tmp_path, monkeypatch, texto)
    monkeypatch.setattr(config, "LOG_LEVEL", "debug")
    cfg = config.load()
    assert config.LOG_LEVEL == "info" and cfg["log"]["level"] == "info"
    [aviso] = capsys.readouterr().out.splitlines()
    assert _nivel_y_mensaje([aviso]) == [
        "WARN [log] no es una tabla de la config (¿`log = …` o `[[log]]` en vez de `[log]`?); rige info"]


@pytest.mark.parametrize("texto", ["", '[stt]\nmodel = "small"\n', '[log]\nlevel = "debug"\n'],
                         ids=["vacia", "sin-log", "con-log"])
def test_la_seccion_log_que_devuelve_load_es_un_dict_nuevo_y_no_toca_el_defecto(tmp_path, monkeypatch, texto):
    """_merge copia superficialmente: sin [log], cfg["log"] era EL dict de DEFAULTS y load() escribía
    en él; cualquier caller que toque su cfg["log"] cambiaba el defecto para todos."""
    _config_en(tmp_path, monkeypatch, texto)
    cfg = config.load()
    assert cfg["log"] is not config.DEFAULTS["log"]
    cfg["log"]["level"] = "error"  # un caller que toque su cfg…
    assert config.DEFAULTS["log"] == {"level": "info"}  # …no cambia el defecto para nadie


# --- `[log] transcripts` (spec 031, M2, #35): el flag que decide si el log lleva texto dictado o generado ----
def test_el_defecto_es_no_guardar_transcripciones():
    assert config.LOG_TRANSCRIPTS is False  # antes de load(): el defecto de una instalación nueva
    assert "transcripts" not in config.DEFAULTS["log"]  # la clave no está en el defecto: rige el módulo


@pytest.mark.parametrize("valor", ["true", "false"])
def test_load_fija_transcripts_desde_la_config(tmp_path, monkeypatch, valor):
    _config_en(tmp_path, monkeypatch, f"[log]\ntranscripts = {valor}\n")
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", valor != "true")  # venga de donde venga: manda la config
    cfg = config.load()
    assert config.LOG_TRANSCRIPTS is (valor == "true") and cfg["log"]["transcripts"] is (valor == "true")


@pytest.mark.parametrize("texto", ["", '[stt]\nmodel = "small"\n', '[log]\nlevel = "debug"\n', 'log = "debug"\n'],
                         ids=["vacia", "sin-log", "con-log-sin-clave", "log-clave"])
def test_sin_transcripts_en_la_config_rige_false_y_no_avisa(tmp_path, monkeypatch, capsys, texto):
    """Una instalación nueva no tiene la clave (el ejemplo la trae comentada): rige false EN
    SILENCIO — un aviso en cada arranque de cada instalación nueva sería ruido."""
    _config_en(tmp_path, monkeypatch, texto)
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", True)
    cfg = config.load()
    assert config.LOG_TRANSCRIPTS is False and cfg["log"]["transcripts"] is False
    assert "[log] transcripts" not in capsys.readouterr().out  # (con log = "debug" sí avisa lo de la sección)


@pytest.mark.parametrize("valor, leido", [('"yes"', "'yes'"), ("1", "1"), ("0", "0"), ('"true"', "'true'")],
                         ids=["cadena", "uno", "cero", "true-entre-comillas"])
def test_transcripts_invalido_deja_false_y_avisa(tmp_path, monkeypatch, capsys, valor, leido):
    """Ojo: no hay caída silenciosa — quien pide `transcripts = "true"` cree que lo tiene."""
    _config_en(tmp_path, monkeypatch, f"[log]\ntranscripts = {valor}\n")
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", True)
    cfg = config.load()
    assert config.LOG_TRANSCRIPTS is False and cfg["log"]["transcripts"] is False
    [aviso] = capsys.readouterr().out.splitlines()
    assert _nivel_y_mensaje([aviso]) == [f"WARN [log] transcripts = {leido} no vale (true | false); rige false"]


def test_transcripts_valido_no_avisa(tmp_path, monkeypatch, capsys):
    _config_en(tmp_path, monkeypatch, "[log]\ntranscripts = false\n")
    config.load()
    assert capsys.readouterr().out == ""
