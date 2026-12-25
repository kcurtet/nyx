"""Modo dictar|ordenes (spec 010, #15): dictar por defecto, `nyx mode` y el «mode» del status.

El servicio (app.run) arranca con TODO falso —stt, grabación, salida, ui, tecla global,
canal de control y orquestadora— y la config en un directorio temporal: nunca GPU,
teclado, socket real, procesos ni la config del runner."""
from __future__ import annotations

import json
import sys
import threading
import time
import types
from functools import partial
from pathlib import Path

import pytest

import nyx.app
import nyx.audio
import nyx.hotkey
import nyx.migrate
import nyx.output
import nyx.platform_env
import nyx.stt
import nyx.ui
from nyx import config
from nyx import orders as o
from nyx.config import tomllib

# Sin la clave: así se queda una instalación nueva (y cualquier config que nunca la tuvo).
CFG_SIN_CLAVE = '''# mi nyx
[stt]
model = "small"

[orders]
wake_words = ["nyx"]
backend = "efimero"

[tts]
enabled = false

[notes]
enabled = false

[tray]
enabled = false
'''


def _ordenes(toml: str = CFG_SIN_CLAVE) -> str:
    return toml.replace("[orders]\n", "[orders]\nenabled = true\n")


# ------------------------------------------------------------------ fakes del servicio
class _Caja:
    """Lo que ha hecho el servicio: eventos («emit», «orden», «supervisor», «ui»…) y
    las orquestadoras construidas."""

    def __init__(self):
        self.eventos: list[tuple] = []
        self.orquestadores: list[_Orquestador] = []
        self.rota = False  # la siguiente orquestadora no se puede construir (fallo de backend)


class _Orquestador:
    """Orquestadora falsa: que se construya ya dice que el servicio entró en modo órdenes.
    `supervisor` dice si su ciclo sigue vivo (start_supervisor ↔ standby, el cambio a dictar)."""

    def __init__(self, caja: _Caja, cfg, on_say=None):
        self.caja, self.cfg, self.on_say = caja, cfg, on_say
        if caja.rota:
            raise RuntimeError("orquestadora rota")
        self.n = len(caja.orquestadores) + 1  # la n.ª que construye el servicio
        self.kind, self.reason = "efimero", ""
        self.supervisor = False
        caja.orquestadores.append(self)

    def status(self, max_age=0.0):
        self.caja.eventos.append(("status", self.n))
        return "idle"

    def send(self, order):
        self.caja.eventos.append(("orden", order))
        return True, ""

    def launch(self):
        return True, "listo"

    def new_session(self):
        return ""

    def stop(self):
        pass

    def standby(self):
        self.supervisor = False
        self.caja.eventos.append(("standby", self.n))

    def start_supervisor(self, every=20.0):
        self.supervisor = True
        self.caja.eventos.append(("supervisor", self.n))


class _Stt:
    """Whisper falso: ya cargado; transcribe devuelve el dictado que fije el test."""

    def __init__(self, caja: _Caja, texto: str):
        self.caja, self.texto = caja, texto
        self.model, self.device = object(), "cpu"
        self.ready = threading.Event()
        self.ready.set()
        self.lock = threading.Lock()
        self.on_loaded = None

    def load(self):
        pass

    def load_async(self):
        pass

    def transcribe(self, audio):
        self.caja.eventos.append(("stt", self.texto))
        return self.texto

    def unload(self):
        self.model = None


class _Recorder:
    """Micrófono falso: la grabación «ya dura» más que hotkey.min_seconds."""

    def __init__(self, caja: _Caja):
        self.caja = caja
        self.level = 0.0
        self.started_at = 0.0

    def start(self):
        self.started_at = time.monotonic() - 1.0

    def stop(self):
        return b"audio"


class _Output:
    """Salida falsa: «emit» = lo que se pegaría en la ventana con foco."""

    def __init__(self, caja: _Caja):
        self.caja = caja

    def emit(self, text):
        self.caja.eventos.append(("emit", text))

    def finalize(self, text, send):
        return text

    def press(self, keys):
        self.caja.eventos.append(("teclas", tuple(keys)))

    def press_enter(self):
        self.caja.eventos.append(("enter",))

    def selection(self, mode="copy"):
        return ""


class _UI:
    """Widget falso: sin ventana ni hilo de UI; ui.call ejecuta en el acto."""

    def __init__(self, caja: _Caja):
        self.caja = caja

    def call(self, fn, *args):
        fn(*args)

    def recording(self, level):
        pass

    def speaking(self, level, shown):
        pass

    def busy(self, msg):
        self.caja.eventos.append(("ui", "busy", msg))

    def hide(self):
        self.caja.eventos.append(("ui", "hide"))

    def error(self, msg):
        self.caja.eventos.append(("ui", "error", msg))

    def done(self, msg):
        self.caja.eventos.append(("ui", "done", msg))

    def run(self, on_ready):
        on_ready()


def _servicio(monkeypatch, tmp_path: Path, toml: str, dictado: str = "") -> tuple[dict, _Caja]:
    """Arranca el servicio con `toml` como config (dir temporal) y todo falso."""
    _config_en(tmp_path, monkeypatch, toml)
    return _arrancar(monkeypatch, tmp_path, dictado)


def _arrancar(monkeypatch, tmp_path: Path, dictado: str = "") -> tuple[dict, _Caja]:
    """Arranca el servicio sobre la config que ya está en tmp_path/nyx (la escribe _config_en)
    con todo falso. Devuelve los handlers del canal de control (start, stop, status…) y la
    caja con lo que haya pasado."""
    cfg_dir = tmp_path / "nyx"
    for attr, val in (("CONFIG_DIR", cfg_dir), ("CONFIG_PATH", cfg_dir / "config.toml"),
                      ("LEGACY_CONFIG", tmp_path / "no-hay" / "legacy.toml")):
        monkeypatch.setattr(config, attr, val)
    caja = _Caja()
    handlers: dict = {}

    class Control:
        def __init__(self, h):
            handlers.update(h)

        def start(self):
            pass

    monkeypatch.setattr(nyx.hotkey, "is_running", lambda: False)
    monkeypatch.setattr(nyx.hotkey, "ControlServer", Control)
    monkeypatch.setattr(nyx.hotkey, "make_listener", lambda *a: types.SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(nyx.audio, "Recorder", lambda sr, device=None: _Recorder(caja))
    monkeypatch.setattr(nyx.stt, "Transcriber", lambda cfg: _Stt(caja, dictado))
    monkeypatch.setattr(nyx.output, "Output", lambda cfg: _Output(caja))
    monkeypatch.setattr(nyx.ui, "create", lambda backend: _UI(caja))
    monkeypatch.setattr(o, "Orchestrator", partial(_Orquestador, caja))
    monkeypatch.setattr(nyx.app, "signal", types.SimpleNamespace(signal=lambda *a: None, SIGINT=2, SIG_DFL=0))
    nyx.app.run()
    return handlers, caja


def _dictar(h: dict, caja: _Caja) -> None:
    """Pulsar y soltar la tecla: espera a que el dictado se haya pegado, enviado o fallado."""
    h["start"]()
    h["stop"]()
    fin = time.time() + 5
    while time.time() < fin:
        if any(e[0] in ("emit", "orden") or e[:2] == ("ui", "error") for e in caja.eventos):
            return
        time.sleep(0.02)
    raise AssertionError(f"el dictado no se procesó: {caja.eventos}")


# ------------------------------------------------- criterios 1 y 2: el default y el status
def test_sin_clave_arranca_en_dictar(monkeypatch, tmp_path):
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE)
    assert json.loads(h["status"]())["mode"] == "dictar"
    assert caja.orquestadores == []  # sin orquestadora…
    assert not [e for e in caja.eventos if e[0] == "supervisor"]  # …ni supervisor: el servicio no lanza ningún proceso


def test_enabled_true_arranca_en_ordenes_como_hoy(monkeypatch, tmp_path):
    h, caja = _servicio(monkeypatch, tmp_path, _ordenes())
    st = json.loads(h["status"]())
    assert st["mode"] == "ordenes" and st["nyx"]["backend"] == "efimero"
    assert len(caja.orquestadores) == 1 and ("supervisor", 1) in caja.eventos  # enrutado y supervisor
    assert json.loads(h["status"]())["mode"] == "ordenes"  # estable entre consultas


# ------------------------------------------------- criterios 3 y 4: enrutado por palabra de activación (R4)
@pytest.mark.parametrize("dictado, pegado", [
    ("Nyx, abre el repo nyx", "Nyx, abre el repo nyx"),
    ("Nyx, abre el repo nyx interrogante", "¿Nyx, abre el repo nyx?"),  # los comandos de voz habituales siguen
])
def test_en_dictar_nyx_se_pega_como_texto(monkeypatch, tmp_path, dictado, pegado):
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE, dictado=dictado)  # wake_words = ["nyx"]
    _dictar(h, caja)
    assert ("emit", pegado) in caja.eventos
    assert not [e for e in caja.eventos if e[0] == "orden"]  # no sale ninguna orden
    assert caja.orquestadores == []


def test_en_ordenes_nyx_va_a_la_orquestadora_y_no_se_pega(monkeypatch, tmp_path):
    h, caja = _servicio(monkeypatch, tmp_path, _ordenes(), dictado="Nyx, abre el repo nyx")
    _dictar(h, caja)
    assert ("orden", "Abre el repo nyx") in caja.eventos  # la orden sin la palabra de activación, como hoy
    assert not [e for e in caja.eventos if e[0] == "emit"]


# ------------------------------------------------------------------ `nyx mode` (R3)
def _config_en(tmp_path: Path, monkeypatch, toml: str) -> Path:
    """config.toml temporal que nyx lee y escribe (mismo patrón que test_config)."""
    p = tmp_path / "nyx" / "config.toml"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(toml.encode("utf-8"))
    monkeypatch.setattr(config, "CONFIG_PATH", p)
    monkeypatch.setattr(config, "CONFIG_DIR", p.parent)
    return p


def _parado(cmd, payload="", timeout=5):
    raise OSError("[Errno 111] Connection refused")  # el canal de control no acepta: sin servicio


def _ocupado(cmd, payload="", timeout=5):
    raise TimeoutError("timed out")  # el canal aceptó la conexión pero nyx no contesta: vivo y ocupado


def _cli(monkeypatch, *args: str, servicio: dict | None = None, ocupado: bool = False) -> None:
    """`nyx <args>` con el canal de control falso: `servicio=None` → parado (conexión rechazada);
    si no, los handlers del servicio arrancado con _servicio atienden los comandos (`ocupado`:
    el servicio está vivo pero no responde). Nunca migrate.run() real: podría tocar
    ~/.config/jerga del runner."""
    monkeypatch.setattr(nyx.migrate, "run", lambda home=None: [])
    # cinturón: un subcomando desconocido cae hasta prepare(), que re-ejecuta el proceso (¡pytest!)
    monkeypatch.setattr(nyx.platform_env, "prepare", lambda: None)
    if servicio is None:
        monkeypatch.setattr(nyx.hotkey, "is_running", lambda: False)
        monkeypatch.setattr(nyx.hotkey, "send_command", _parado)
    elif ocupado:
        monkeypatch.setattr(nyx.hotkey, "is_running", lambda: False)  # el ping confunde «ocupado» con «parado»
        monkeypatch.setattr(nyx.hotkey, "send_command", _ocupado)
    else:
        monkeypatch.setattr(nyx.hotkey, "is_running", lambda: True)
        monkeypatch.setattr(nyx.hotkey, "send_command", lambda cmd, payload="", timeout=5: servicio[cmd](payload))
    monkeypatch.setattr(sys, "argv", ["nyx", *args])
    nyx.app.main()


@pytest.mark.parametrize("toml, esperado", [
    ("[orders]\nenabled = false   # lo puse yo\n", "dictar"),
    ("[orders]\nenabled = true\n", "ordenes"),
    ('[orders]\nwake_words = ["nyx"]\n', "dictar"),  # sin la clave ⇒ dictar (D5)
])
def test_mode_sin_servicio_imprime_el_de_la_config(monkeypatch, capsys, tmp_path, toml, esperado):
    _config_en(tmp_path, monkeypatch, toml)
    _cli(monkeypatch, "mode")
    assert capsys.readouterr().out.strip() == esperado

# ------------------------------------------------- criterio 6: persistir sin servicio
def test_mode_ordenes_sin_servicio_persiste_y_avisa_del_proximo_arranque(monkeypatch, capsys, tmp_path):
    p = _config_en(tmp_path, monkeypatch, CFG_SIN_CLAVE)
    _cli(monkeypatch, "mode", "ordenes")
    out = capsys.readouterr().out
    assert "ordenes" in out and "próximo arranque" in out
    assert p.read_bytes() == _ordenes(CFG_SIN_CLAVE).encode("utf-8")  # solo la línea nueva bajo [orders]
    assert tomllib.loads(p.read_text(encoding="utf-8"))["orders"] == {"wake_words": ["nyx"], "backend": "efimero", "enabled": True}
    # al arrancar el servicio, el status expone ordenes (y ya hay orquestadora y supervisor)
    h, caja = _arrancar(monkeypatch, tmp_path)
    assert json.loads(h["status"]())["mode"] == "ordenes"
    assert len(caja.orquestadores) == 1 and ("supervisor", 1) in caja.eventos


# ------------------------------------------------- criterio 1 de #16: con el servicio en marcha, en caliente
def test_mode_ordenes_con_servicio_aplica_en_caliente_sin_reiniciar(monkeypatch, capsys, tmp_path):
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE)  # en marcha, en dictar
    p = config.CONFIG_PATH
    capsys.readouterr()  # el log de arranque del servicio: fuera; aquí solo cuenta la salida del CLI
    _cli(monkeypatch, "mode", "ordenes", servicio=h)
    out = capsys.readouterr().out
    assert "ordenes" in out and "en caliente" in out
    assert "reiniciar" not in out and "próximo arranque" not in out  # hay servicio: nada que reiniciar
    assert p.read_bytes() == _ordenes(CFG_SIN_CLAVE).encode("utf-8")  # solo cambia esa línea
    assert json.loads(h["status"]())["mode"] == "ordenes" and len(caja.orquestadores) == 1  # sin reinicio
    assert "[modo] dictar → ordenes (origen: CLI)" in _log()  # la línea R10 la deja el servicio
    _cli(monkeypatch, "mode", servicio=h)
    assert capsys.readouterr().out.strip() == "ordenes"


def test_mode_dictar_con_servicio_aplica_en_caliente(monkeypatch, capsys, tmp_path):
    h, caja = _servicio(monkeypatch, tmp_path, _ordenes(CFG_SIN_CLAVE))
    capsys.readouterr()
    _cli(monkeypatch, "mode", "dictar", servicio=h)
    out = capsys.readouterr().out
    assert "dictar" in out and "en caliente" in out and "reiniciar" not in out and "próximo arranque" not in out
    assert json.loads(h["status"]())["mode"] == "dictar" and ("standby", 1) in caja.eventos
    assert "[modo] ordenes → dictar (origen: CLI)" in _log()


def test_mode_con_servicio_vivo_pero_ocupado_no_lo_da_por_parado(monkeypatch, capsys, tmp_path):
    """Diferido de #15: un timeout es «nyx vivo pero ocupado», no «sin servicio». El CLI persiste
    (idempotente: si el servicio ya lo hizo, no reescribe ni duplica la línea) y dice la verdad:
    no ha podido confirmar el cambio en caliente."""
    p = _config_en(tmp_path, monkeypatch, CFG_SIN_CLAVE)
    _cli(monkeypatch, "mode", "ordenes", servicio={"status": lambda payload="": "{}"}, ocupado=True)
    out = capsys.readouterr().out
    assert "ordenes" in out and "no responde" in out and "en caliente" in out
    assert "próximo arranque" not in out and "reiniciar" not in out
    assert p.read_bytes() == _ordenes(CFG_SIN_CLAVE).encode("utf-8")  # persistido
    assert "[modo] dictar → ordenes (origen: CLI)" in _log()  # y con su línea R10


def test_mode_sin_servicio_deja_tambien_la_linea_del_log(monkeypatch, capsys, tmp_path):
    """Diferido de #15 (R10): sin servicio, el CLI escribe la línea con sentido y origen."""
    _config_en(tmp_path, monkeypatch, CFG_SIN_CLAVE)
    _cli(monkeypatch, "mode", "ordenes")
    assert "[modo] dictar → ordenes (origen: CLI)" in capsys.readouterr().out and "[modo] dictar → ordenes" in _log()
    _cli(monkeypatch, "mode", "dictar")
    assert "[modo] ordenes → dictar (origen: CLI)" in capsys.readouterr().out
    _cli(monkeypatch, "mode", "dictar")  # ya estaba en dictar: no es un cambio
    assert "[modo]" not in capsys.readouterr().out and _log().count("[modo]") == 2


# ------------------------------------------------- criterios 8 y 9: errores de `nyx mode <modo>`
@pytest.mark.parametrize("arg", ["órdenes", "Order", "off"])
def test_mode_con_argumento_invalido_sale_con_error_explica_el_uso_y_no_toca_la_config(monkeypatch, tmp_path, arg):
    p = _config_en(tmp_path, monkeypatch, CFG_SIN_CLAVE)
    with pytest.raises(SystemExit) as e:
        _cli(monkeypatch, "mode", arg)
    err = e.value.code  # sys.exit(texto): el intérprete lo escribe en stderr con rc 1
    assert isinstance(err, str) and arg in err and "dictar" in err and "ordenes" in err  # explica el uso
    assert p.read_bytes() == CFG_SIN_CLAVE.encode("utf-8")  # no se toca


def test_mode_con_config_que_no_es_toml_no_escribe_nada_y_devuelve_el_error_de_parseo(monkeypatch, tmp_path):
    roto = "[orders]\nenabled = maybe\n"
    p = _config_en(tmp_path, monkeypatch, roto)
    with pytest.raises(config.tomllib.TOMLDecodeError) as esperado:
        config.tomllib.loads(roto)  # el motivo del parser, que es lo que debe salir
    with pytest.raises(SystemExit) as e:
        _cli(monkeypatch, "mode", "ordenes")
    assert isinstance(e.value.code, str) and str(esperado.value) in e.value.code  # la salida es el error de parseo
    assert p.read_bytes() == roto.encode("utf-8")  # no se escribe nada


def test_mode_con_config_rota_y_servicio_en_marcha_no_cambia_nada_en_caliente(monkeypatch, capsys, tmp_path):  # c9
    """El usuario edita la config con el servicio en marcha y la rompe: el comando de control
    tampoco puede persistir, así que el servicio sigue en dictar y la salida es el error de parseo."""
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE)
    roto = "[orders]\nenabled = maybe\n"
    config.CONFIG_PATH.write_bytes(roto.encode("utf-8"))
    capsys.readouterr()
    with pytest.raises(SystemExit) as e:
        _cli(monkeypatch, "mode", "ordenes", servicio=h)
    with pytest.raises(config.tomllib.TOMLDecodeError) as esperado:
        config.tomllib.loads(roto)
    assert isinstance(e.value.code, str) and str(esperado.value) in e.value.code
    assert config.CONFIG_PATH.read_bytes() == roto.encode("utf-8")  # no se escribe nada
    assert json.loads(h["status"]())["mode"] == "dictar" and caja.orquestadores == []  # ni cambia en caliente
    assert "[modo]" not in _log()


def test_el_canal_de_control_espera_la_respuesta_del_cambio_de_modo_y_le_pasa_el_payload():
    """Contrato para el tray (#19): «mode» es síncrono (la respuesta dice si se aplicó) y lleva datos."""
    from nyx.hotkey import SYNC_COMMANDS, WITH_PAYLOAD

    assert "mode" in SYNC_COMMANDS and "mode" in WITH_PAYLOAD


@pytest.mark.parametrize("servicio", [None, {"status": lambda payload="": json.dumps({"version": "0.4.0"})}],
                         ids=["parado", "servicio-viejo-sin-mode"])
def test_mode_consulta_con_config_que_no_es_toml_responde_sin_traceback(monkeypatch, tmp_path, servicio):
    """La consulta (sin argumento) responde igual de limpio que el cambio: sin servicio, o con uno
    anterior a esta versión que no publica «mode», el modo sale de la config — y si no se puede leer,
    error con el motivo del parser, nunca un traceback."""
    roto = "[orders]\nenabled = maybe\n"
    p = _config_en(tmp_path, monkeypatch, roto)
    with pytest.raises(config.tomllib.TOMLDecodeError) as esperado:
        config.tomllib.loads(roto)  # el motivo del parser, que es lo que debe salir
    with pytest.raises(SystemExit) as e:
        _cli(monkeypatch, "mode", servicio=servicio)
    assert isinstance(e.value.code, str) and "no se ha podido leer la configuración" in e.value.code
    assert str(esperado.value) in e.value.code
    assert p.read_bytes() == roto.encode("utf-8")  # la consulta no toca la config


# ------------------------------------------------- criterio 10: documentación (R9, D5)
RAIZ = Path(__file__).resolve().parents[1]


def test_el_ejemplo_documenta_enabled_con_dictar_por_defecto():
    ejemplo = (RAIZ / "nyx" / "config.example.toml").read_text(encoding="utf-8")
    assert tomllib.loads(ejemplo)["orders"]["enabled"] is False  # el ejemplo nunca activa las órdenes
    assert "nyx mode ordenes" in ejemplo  # …y dice cómo activarlas
    assert "actualiz" in ejemplo  # …y cuenta la otra mitad de M5: al actualizar se conservan


def test_el_readme_presenta_las_ordenes_como_opcionales_y_como_activarlas():
    readme = (RAIZ / "README.md").read_text(encoding="utf-8")
    seccion = readme[readme.index("## Nyx: órdenes por voz"):readme.index("## Comandos de voz")]
    assert "nyx mode ordenes" in seccion and "nyx mode dictar" in seccion
    assert "opcional" in seccion.lower() and "por defecto" in seccion
    assert "actualiz" in seccion  # M5: quien ya usaba nyx conserva las órdenes al actualizar
    uso = readme[readme.index("## Uso"):readme.index("## Leer en voz alta")]
    assert "nyx mode" in uso  # la tabla de uso lista el subcomando


def _entrada_de_la_ayuda(comando: str) -> str:
    """La línea de `comando` en la ayuda del CLI y sus continuaciones, hasta el siguiente comando."""
    lineas = nyx.app.__doc__.splitlines()
    i = next(n for n, linea in enumerate(lineas) if linea.startswith(f"  {comando}"))
    fin = next((n for n in range(i + 1, len(lineas)) if not lineas[n].strip() or lineas[n].startswith("  nyx")), len(lineas))
    return "\n".join(lineas[i:fin])


def test_la_ayuda_del_cli_no_da_las_ordenes_por_activadas():
    """R9: en dictar (por defecto) «Nyx, …» se pega; lo que da órdenes cita cómo activar el modo."""
    assert "nyx mode" in nyx.app.__doc__  # lista el subcomando
    assert "igual que decir «Nyx" not in nyx.app.__doc__  # decir «Nyx, …» ya no es dar una orden
    for comando in ("nyx order", "nyx agent"):
        assert "nyx mode ordenes" in _entrada_de_la_ayuda(comando)


def test_el_instalador_no_da_las_ordenes_por_activadas_ni_manda_reiniciar():
    sh = (RAIZ / "install.sh").read_text(encoding="utf-8")
    assert "nyx mode ordenes" in sh and "Orquestadora por voz: nyx agent" not in sh
    pista = next(linea for linea in sh.splitlines() if "nyx mode ordenes" in linea)
    assert "reinicia" not in pista  # #16: con el servicio en marcha el cambio es en caliente


def test_la_doc_no_manda_reiniciar_para_cambiar_de_modo():
    """#16: el cambio de modo es en caliente. Ni la ayuda ni el README siguen diciendo «reinicia»."""
    for comando in ("nyx mode", "nyx order", "nyx agent"):
        assert "y reiniciar" not in _entrada_de_la_ayuda(comando), comando  # la frase vieja
    assert "al instante" in _entrada_de_la_ayuda("nyx mode")
    readme = (RAIZ / "README.md").read_text(encoding="utf-8")
    seccion = readme[readme.index("## Nyx: órdenes por voz"):readme.index("## Comandos de voz")]
    assert "al instante" in seccion and "reinicia el servicio" not in seccion
    assert "systemctl --user restart" not in seccion
    bullet = next(linea for linea in readme.splitlines() if linea.startswith("- **`[orders] enabled`**"))
    assert "y reinicia el servicio" not in bullet and "caliente" in bullet


# ------------------------------------------------- cambio en caliente por el canal de control (#16, R1/R10)
def _cambiar(h: dict, modo: str, origen: str = "CLI") -> dict:
    """El comando de control «mode» (lo mandan el CLI y el tray): JSON con el modo y el origen."""
    return json.loads(h["mode"](json.dumps({"mode": modo, "source": origen})))


def _log() -> str:
    return config.LOG_PATH.read_text(encoding="utf-8") if config.LOG_PATH.exists() else ""


def test_comando_mode_a_ordenes_persiste_el_status_lo_expone_y_el_log_deja_sentido_y_origen(monkeypatch, tmp_path):  # c1
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE)  # en marcha, en dictar
    assert _cambiar(h, "ordenes") == {"ok": True, "mode": "ordenes"}
    assert config.CONFIG_PATH.read_bytes() == _ordenes(CFG_SIN_CLAVE).encode("utf-8")  # solo esa línea
    st = json.loads(h["status"]())  # sin reinicio
    assert st["mode"] == "ordenes" and st["orders"] == "nyx-agent" and st["nyx"]["backend"] == "efimero"
    assert "[modo] dictar → ordenes (origen: CLI)" in _log()  # R10


@pytest.mark.parametrize("autostart", [True, False], ids=["autostart", "sin-autostart"])
def test_a_ordenes_se_construye_la_orquestadora_como_en_el_arranque_y_el_supervisor_la_arranca(monkeypatch, tmp_path, autostart):  # c2
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE.replace("[orders]\n", f"[orders]\nautostart = {str(autostart).lower()}\n"))
    como_en_el_arranque = config.load()["orders"]  # la [orders] del servicio (leída al arrancar)
    _cambiar(h, "ordenes")
    (o,) = caja.orquestadores  # una sola, construida…
    assert o.cfg == como_en_el_arranque and callable(o.on_say)  # …igual que en el arranque: misma config y la voz del servicio
    assert caja.eventos.count(("supervisor", 1)) == (1 if autostart else 0)  # …y su supervisor la arranca como en el arranque


def test_tras_pasar_a_ordenes_en_caliente_nyx_va_a_la_orquestadora_y_no_se_pega(monkeypatch, tmp_path):  # c3
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE, dictado="Nyx, abre el repo nyx")
    _cambiar(h, "ordenes")
    _dictar(h, caja)
    assert ("orden", "Abre el repo nyx") in caja.eventos
    assert not [e for e in caja.eventos if e[0] == "emit"]


def test_comando_mode_a_dictar_persiste_el_status_lo_expone_log_y_el_siguiente_dictado_se_pega(monkeypatch, tmp_path):  # c4
    h, caja = _servicio(monkeypatch, tmp_path, _ordenes(CFG_SIN_CLAVE), dictado="Nyx, abre el repo nyx")
    assert _cambiar(h, "dictar") == {"ok": True, "mode": "dictar"}
    assert config.CONFIG_PATH.read_bytes() == CFG_SIN_CLAVE.replace("[orders]\n", "[orders]\nenabled = false\n").encode("utf-8")
    st = json.loads(h["status"]())  # sin reinicio
    assert st["mode"] == "dictar" and st["orders"] is None and st["nyx"] is None
    assert "[modo] ordenes → dictar (origen: CLI)" in _log()  # R10
    assert caja.eventos.count(("standby", 1)) == 1  # supervisor parado: su ciclo no relanza nada después
    _dictar(h, caja)
    assert ("emit", "Nyx, abre el repo nyx") in caja.eventos  # el enrutado quedó inactivo: se pega
    assert not [e for e in caja.eventos if e[0] == "orden"]


def test_dos_cambios_seguidos_dejan_una_sola_orquestadora_y_un_solo_supervisor_vivos(monkeypatch, tmp_path):  # c8
    h, caja = _servicio(monkeypatch, tmp_path, _ordenes(CFG_SIN_CLAVE))
    _cambiar(h, "dictar")
    _cambiar(h, "ordenes")
    assert tomllib.loads(config.CONFIG_PATH.read_text(encoding="utf-8"))["orders"]["enabled"] is True
    assert json.loads(h["status"]())["mode"] == "ordenes"
    primera, segunda = caja.orquestadores  # una por entrada en órdenes; la primera quedó retirada
    assert primera.supervisor is False and segunda.supervisor is True  # un solo supervisor vivo
    caja.eventos.clear()
    json.loads(h["status"]())
    assert ("status", 2) in caja.eventos and ("status", 1) not in caja.eventos  # el servicio solo habla con la viva


@pytest.mark.parametrize("payload", ['{"mode": "ordenes"}', '{"source": "CLI"}', '{"mode": "napes", "source": "CLI"}',
                                     "nada de JSON", ""], ids=["sin-origen", "sin-modo", "modo-invalido", "no-json", "vacío"])
def test_comando_mode_rechaza_un_payload_invalido_sin_tocar_nada(monkeypatch, tmp_path, payload):
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE)
    res = json.loads(h["mode"](payload))
    assert res["ok"] is False and res["error"]
    assert config.CONFIG_PATH.read_bytes() == CFG_SIN_CLAVE.encode("utf-8")
    assert json.loads(h["status"]())["mode"] == "dictar" and caja.orquestadores == [] and "[modo]" not in _log()


def test_comando_mode_con_el_modo_actual_no_cambia_nada_ni_deja_linea(monkeypatch, tmp_path):
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE)
    assert _cambiar(h, "dictar") == {"ok": True, "mode": "dictar"}
    assert config.CONFIG_PATH.read_bytes() == CFG_SIN_CLAVE.replace("[orders]\n", "[orders]\nenabled = false\n").encode("utf-8")
    assert caja.orquestadores == [] and "[modo]" not in _log()  # sin cambio no hay línea R10


def test_comando_mode_deja_en_el_log_el_origen_del_tray(monkeypatch, tmp_path):
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE)
    assert _cambiar(h, "ordenes", origen="tray")["ok"]
    assert "[modo] dictar → ordenes (origen: tray)" in _log()


def test_comando_mode_si_la_orquestadora_no_se_puede_construir_lo_dice_y_no_miente(monkeypatch, tmp_path):
    """En el arranque este fallo tumba el servicio; en caliente se informa: la config ya dice
    ordenes (se persistió antes de construir), pero el servicio sigue en dictar."""
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE)
    caja.rota = True
    res = _cambiar(h, "ordenes")
    assert res["ok"] is False and "guardado en la config" in res["error"] and "orquestadora rota" in res["error"]
    assert tomllib.loads(config.CONFIG_PATH.read_text(encoding="utf-8"))["orders"]["enabled"] is True
    assert json.loads(h["status"]())["mode"] == "dictar" and "[modo]" not in _log()  # no cambió, no hay línea
