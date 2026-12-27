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

import numpy as np
import pytest

import nyx.app
import nyx.audio
import nyx.dictado
import nyx.hotkey
import nyx.migrate
import nyx.output
import nyx.platform_env
import nyx.stt
import nyx.tts
import nyx.ui
from nyx import config
from nyx import orders as o
from nyx.config import tomllib
from nyx.ui.base import PillModel

SR, BLOQUE, VENTANA = 16000, 480, 512  # muestras/segundo, bloque del Recorder (30 ms) y ventana del VAD (32 ms)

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


def _con_voz(toml: str = CFG_SIN_CLAVE) -> str:
    return toml.replace("[tts]\nenabled = false", "[tts]\nenabled = true")


# ------------------------------------------------------------------ fakes del servicio
class _Caja:
    """Lo que ha hecho el servicio: eventos («emit», «orden», «supervisor», «ui»…) y
    las orquestadoras construidas."""

    def __init__(self):
        self.eventos: list[tuple] = []
        self.orquestadores: list[_Orquestador] = []
        self.rota = False  # la siguiente orquestadora no se puede construir (fallo de backend)
        self.tarda = 0.0  # segundos que tarda en construirse (para forzar carreras con hilos reales)
        self.falla_standby = False  # standby() raise (la parada del residente falla)
        self.bloquea_standby = False  # standby() espera a suelta_standby (el cambio, a mitad)
        self.en_standby, self.suelta_standby = threading.Event(), threading.Event()


class _Orquestador:
    """Orquestadora falsa: que se construya ya dice que el servicio entró en modo órdenes.
    `supervisor` dice si su ciclo sigue vivo (start_supervisor ↔ standby, el cambio a dictar)."""

    def __init__(self, caja: _Caja, cfg, on_say=None):
        self.caja, self.cfg, self.on_say = caja, cfg, on_say
        if caja.rota:
            raise RuntimeError("orquestadora rota")
        if caja.tarda:
            time.sleep(caja.tarda)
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
        self.caja.eventos.append(("standby", self.n))
        if self.caja.falla_standby:
            raise RuntimeError("standby roto")
        if self.caja.bloquea_standby:
            self.caja.en_standby.set()
            self.caja.suelta_standby.wait(5)
        self.supervisor = False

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


class _Speaker:
    """Voz falsa: ya cargada (`state` = lista, el contrato de #18); «voz» = lo que nyx leería en
    voz alta (texto, breve)."""

    def __init__(self, caja: _Caja, cfg=None):
        self.caja = caja
        self.tts, self.level, self.speaking, self.state = object(), 0.0, False, "lista"

    def load_async(self):
        pass

    def say(self, text, brief=False, on_start=None, on_end=None):
        self.caja.eventos.append(("voz", text, brief))
        return True

    def stop(self):
        self.speaking = False


class _Recorder:
    """Micrófono falso: la grabación «ya dura» más que hotkey.min_seconds. Sin `empujar`, stop() devuelve
    b"audio" y el dictado en vivo no ve ningún bloque (el servicio va por el camino de hoy); con
    `empujar(*trozos)`, entrega bloques de 30 ms al sumidero que instala start() como el callback de
    sounddevice (#48): el nivel del vúmetro sale de cada bloque, como el Recorder real."""

    def __init__(self, caja: _Caja):
        self.caja = caja
        self.level = 0.0
        self.started_at = 0.0
        self.on_block = None

    def start(self):
        self.started_at = time.monotonic() - 1.0

    def stop(self):
        return b"audio"

    def empujar(self, *trozos):
        audio = np.concatenate(trozos)
        for i in range(0, audio.size // BLOQUE * BLOQUE, BLOQUE):
            bloque = audio[i:i + BLOQUE]
            self.level = min(1.0, float(np.sqrt(np.mean(bloque**2))) * 12)
            if self.on_block is not None:
                self.on_block(bloque)


class _VAD:
    """VAD falso con el contrato del real (spec #41, M14): una probabilidad por ventana de 512 muestras,
    según su contenido (voz: `prob_voz`, silencio: `prob_silencio` — para probar el umbral). `llamadas`
    guarda las ventanas recibidas en cada llamada."""

    def __init__(self, prob_voz: float = 0.9, prob_silencio: float = 0.1):
        self.prob_voz, self.prob_silencio, self.llamadas = prob_voz, prob_silencio, []

    def __call__(self, audio, num_samples=VENTANA):
        assert audio.ndim == 1 and audio.size > 0 and audio.size % num_samples == 0, "el VAD real exige múltiplos de 512"
        self.llamadas.append(audio.size // num_samples)
        return np.where(np.abs(audio.reshape(-1, num_samples)).max(axis=1) > 0.05, self.prob_voz, self.prob_silencio)


class _VADQueMuere(_VAD):
    """Un VAD que funciona hasta que vuelve la voz tras publicarse la primera frase: entonces lanza, como un
    onnxruntime que se cae a mitad del dictado (M10 d: el hilo muere con bloques ya procesados)."""

    def __init__(self, caja):
        super().__init__()
        self.caja, self.publicada = caja, False

    def __call__(self, audio, num_samples=VENTANA):
        probs = super().__call__(audio, num_samples)
        if self.publicada and probs[-1] == self.prob_voz:
            raise OSError("onnxruntime se cayó a mitad")
        self.publicada |= any(e[:2] == ("ui", "live") for e in self.caja.eventos)
        return probs


def _voz(s: float, amplitud: float = 0.5) -> np.ndarray:
    return np.full(int(s * SR), amplitud, dtype=np.float32)


def _silencio(s: float) -> np.ndarray:
    return np.zeros(int(s * SR), dtype=np.float32)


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
    """Widget falso: sin ventana ni hilo de UI; ui.call ejecuta en el acto. Lleva el PillModel de verdad
    (lo que la píldora pintaría: cronómetro, texto en vivo, punto) y deja en la caja lo que le llega."""

    def __init__(self, caja: _Caja):
        self.caja = caja
        self.m = PillModel()

    def call(self, fn, *args):
        fn(*args)

    def recording(self, level):
        self.m.recording(level)
        self.caja.eventos.append(("ui", "recording"))

    def live_text(self, texto):
        self.m.live_text(texto)
        self.caja.eventos.append(("ui", "live", texto))

    def speaking(self, level, shown):
        self.m.speaking(level, shown)

    def busy(self, msg):
        self.m.busy(msg)
        self.caja.eventos.append(("ui", "busy", msg))

    def hide(self):
        self.m.hide()
        self.caja.eventos.append(("ui", "hide"))

    def error(self, msg):
        self.m.error(msg)
        self.caja.eventos.append(("ui", "error", msg))

    def done(self, msg):
        self.m.done(msg)
        self.caja.eventos.append(("ui", "done", msg))

    def run(self, on_ready):
        on_ready()


def _servicio(monkeypatch, tmp_path: Path, toml: str, dictado: str = "", como_en_17: bool = False,
              real: bool = False, voz_real: bool = False) -> tuple[dict, _Caja]:
    """Arranca el servicio con `toml` como config (dir temporal) y todo falso. `como_en_17`:
    deja además una orquestadora viva en dictar, como hará #17 (M7: bajo demanda para
    `nyx order`) — se pone en la celda del closure del servicio, que no tiene otro acceso.
    `real`: la orquestadora es la de verdad (backends reales; el test finge los procesos).
    `voz_real`: el Speaker también es el de verdad (el test finge ptts y la salida de audio)."""
    _config_en(tmp_path, monkeypatch, toml)
    h, caja = _arrancar(monkeypatch, tmp_path, dictado, real=real, voz_real=voz_real)
    if como_en_17:
        celda = next(c for n, c in zip(h["mode"].__code__.co_freevars, h["mode"].__closure__, strict=True) if n == "orch")
        celda.cell_contents = _Orquestador(caja, config.load()["orders"])
    return h, caja


def _arrancar(monkeypatch, tmp_path: Path, dictado: str = "", real: bool = False,
              voz_real: bool = False) -> tuple[dict, _Caja]:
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
    monkeypatch.setattr(nyx.dictado, "_vad_real", _VAD)  # el hilo de dictado en vivo (#48) nunca carga el VAD real
    if not voz_real:
        monkeypatch.setattr(nyx.tts, "Speaker", partial(_Speaker, caja))
    monkeypatch.setattr(o, "Orchestrator", o.Orchestrator if real else partial(_Orquestador, caja))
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


def _esperar(cond, eventos, que="", deadline=5.0):
    """Espera a que `cond()` sea verdad (los backends reales leen a pi en un hilo aparte)."""
    fin = time.time() + deadline
    while time.time() < fin:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError(f"timeout esperando {que}: {eventos}")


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


def _desconocido(cmd, payload="", timeout=5):
    return "unknown"  # servicio de la versión anterior (0.4.0 sin reiniciar): no conoce «mode»


def _cli(monkeypatch, *args: str, servicio: dict | None = None, ocupado: bool = False,
         desconocido: bool = False) -> None:
    """`nyx <args>` con el canal de control falso: `servicio=None` → parado (conexión rechazada);
    si no, los handlers del servicio arrancado con _servicio atienden los comandos (`ocupado`:
    el servicio está vivo pero no responde). Nunca migrate.run() real: podría tocar
    ~/.config/jerga del runner."""
    monkeypatch.setattr(nyx.migrate, "run", lambda home=None: [])
    # cinturón: un subcomando desconocido cae hasta prepare(), que re-ejecuta el proceso (¡pytest!)
    monkeypatch.setattr(nyx.platform_env, "prepare", lambda: None)
    if desconocido:
        monkeypatch.setattr(nyx.hotkey, "is_running", lambda: True)
        monkeypatch.setattr(nyx.hotkey, "send_command", _desconocido)
    elif servicio is None:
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
    assert e.value.code.startswith("nyx mode: no se ha cambiado nada (")  # F2: aquí SÍ es verdad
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
    assert "reinicia" not in pista and "con el servicio en marcha" in pista  # en caliente, pero solo si arranca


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
    assert _cambiar(h, "ordenes") == {"ok": True, "mode": "ordenes", "changed": True}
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
    assert _cambiar(h, "dictar") == {"ok": True, "mode": "dictar", "changed": True}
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
    assert _cambiar(h, "dictar") == {"ok": True, "mode": "dictar", "changed": False}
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
    assert res == {"ok": False, "persisted": True, "error": "orquestadora rota"}  # el CLI compone el mensaje (F2)
    assert tomllib.loads(config.CONFIG_PATH.read_text(encoding="utf-8"))["orders"]["enabled"] is True
    assert json.loads(h["status"]())["mode"] == "dictar" and "[modo]" not in _log()  # no cambió, no hay línea


# ------------------------------------------------- ronda de arreglo de #16 (F1-F4 y menores)
def test_mode_con_servicio_que_no_conoce_el_comando_persiste_y_avisa_del_reiniciar(monkeypatch, capsys, tmp_path):  # F1
    """0.4.0 recién actualizado, servicio sin reiniciar: responde «unknown». Como en #15:
    persiste, deja la línea R10 y avisa de que aplica al reiniciar (no se pierde el cambio)."""
    p = _config_en(tmp_path, monkeypatch, CFG_SIN_CLAVE)
    _cli(monkeypatch, "mode", "ordenes", desconocido=True)
    out = capsys.readouterr().out
    assert "ordenes" in out and "reiniciar el servicio" in out and "en caliente" not in out
    assert p.read_bytes() == _ordenes(CFG_SIN_CLAVE).encode("utf-8")  # persistido
    assert "[modo] dictar → ordenes (origen: CLI)" in _log()


def test_mode_dice_la_verdad_cuando_el_servicio_persistio_pero_no_pudo_aplicar(monkeypatch, capsys, tmp_path):  # F2
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE)
    caja.rota = True
    capsys.readouterr()
    with pytest.raises(SystemExit) as e:
        _cli(monkeypatch, "mode", "ordenes", servicio=h)
    err = e.value.code
    assert "no se ha cambiado nada" not in err  # SÍ se ha cambiado: la config ya dice ordenes
    assert "guardado en la config, pero no se ha podido aplicar en caliente (orquestadora rota)" in err
    assert "reinicia el servicio" in err
    assert tomllib.loads(config.CONFIG_PATH.read_text(encoding="utf-8"))["orders"]["enabled"] is True
    assert json.loads(h["status"]())["mode"] == "dictar"


def test_en_dictar_nyx_se_pega_aunque_exista_una_orquestadora(monkeypatch, tmp_path):  # F3
    """#17 (M7) creará una orquestadora bajo demanda en dictar: el enrutado por el texto de un
    dictado sigue apagado (R4) — es el bug que motivó la spec."""
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE, dictado="Nyx, abre el repo nyx", como_en_17=True)
    assert len(caja.orquestadores) == 1 and json.loads(h["status"]())["mode"] == "dictar"
    _dictar(h, caja)
    assert ("emit", "Nyx, abre el repo nyx") in caja.eventos
    assert not [e for e in caja.eventos if e[0] == "orden"]  # no sale ninguna orden


def test_dos_cambios_de_modo_concurrentes_dejan_una_sola_orquestadora_y_un_solo_supervisor(monkeypatch, tmp_path):  # F4
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE)
    caja.tarda = 0.05  # la construcción tarda: sin candado, dos hilos construirían dos
    resultados = []
    hilos = [threading.Thread(target=lambda: resultados.append(_cambiar(h, "ordenes"))) for _ in range(2)]
    for t in hilos:
        t.start()
    for t in hilos:
        t.join(5)
    assert len(caja.orquestadores) == 1  # una sola: la otra quedaba huérfana, con su supervisor vivo
    assert caja.eventos.count(("supervisor", 1)) == 1  # un solo supervisor
    assert all(r["ok"] for r in resultados) and sorted(r["changed"] for r in resultados) == [False, True]
    assert json.loads(h["status"]())["mode"] == "ordenes"


def test_tras_pasar_a_dictar_un_dictado_que_entre_en_la_ventana_se_pega(monkeypatch, tmp_path):  # F4
    h, caja = _servicio(monkeypatch, tmp_path, _ordenes(CFG_SIN_CLAVE), dictado="Nyx, abre el repo nyx")
    caja.bloquea_standby = True  # el cambio se queda a mitad, parando al residente
    t = threading.Thread(target=lambda: _cambiar(h, "dictar"))
    t.start()
    assert caja.en_standby.wait(5)
    _dictar(h, caja)  # un dictado que entra en esa ventana…
    assert ("emit", "Nyx, abre el repo nyx") in caja.eventos  # …se pega
    assert not [e for e in caja.eventos if e[0] == "orden"]  # …y no llega a la orquestadora (relanzaría un pi)
    caja.suelta_standby.set()
    t.join(5)
    assert json.loads(h["status"]())["mode"] == "dictar"


def test_comando_mode_rechaza_un_origen_que_no_es_cli_ni_tray(monkeypatch, tmp_path):
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE)
    res = json.loads(h["mode"]('{"mode": "ordenes", "source": "Tray"}'))
    assert res["ok"] is False and "Tray" in res["error"] and "tray" in res["error"]
    assert config.CONFIG_PATH.read_bytes() == CFG_SIN_CLAVE.encode("utf-8") and caja.orquestadores == []


def test_mode_pedir_el_modo_actual_con_servicio_dice_que_ya_esta(monkeypatch, capsys, tmp_path):
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE)
    capsys.readouterr()
    _cli(monkeypatch, "mode", "dictar", servicio=h)
    out = capsys.readouterr().out
    assert "ya está en dictar" in out and "aplicado" not in out


def test_comando_mode_si_la_parada_del_residente_falla_el_modocambia_y_el_log_lo_dice(monkeypatch, tmp_path):
    """La línea R10 se escribe DESPUÉS de aplicar; si la parada falla, el modo ya cambió
    (el enrutado se apagó) y el log cuenta el fallo en la misma línea."""
    h, caja = _servicio(monkeypatch, tmp_path, _ordenes(CFG_SIN_CLAVE))
    caja.falla_standby = True
    res = _cambiar(h, "dictar")
    assert res["ok"] and json.loads(h["status"]())["mode"] == "dictar"
    assert "[modo] ordenes → dictar (origen: CLI)" in _log() and "standby roto" in _log()


# ------------------------------------------------- órdenes explícitas en dictar (#17, R5/M7)
def test_en_dictar_el_primer_order_construye_la_orquestadora_y_el_segundo_la_reutiliza(monkeypatch, tmp_path):  # c2
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE)  # dictar, recién arrancado
    assert json.loads(h["status"]())["nyx"] is None and caja.orquestadores == []  # sin orquestadora…
    assert not [e for e in caja.eventos if e[0] == "supervisor"]  # …ni supervisor
    h["order"]("¿qué hora es?")
    (unica,) = caja.orquestadores  # se construye AL PRIMER uso explícito…
    assert ("orden", "¿qué hora es?") in caja.eventos  # …y esa orden le llega
    assert json.loads(h["status"]())["nyx"]["backend"] == "efimero"  # el status la expone
    assert json.loads(h["status"]())["mode"] == "dictar"  # …pero el modo no cambia
    h["order"]("¿qué tiempo hace?")
    assert len(caja.orquestadores) == 1 and unica.cfg == config.load()["orders"] and callable(unica.on_say)
    assert ("orden", "¿qué tiempo hace?") in caja.eventos  # la segunda reutiliza la misma (con la voz del servicio)
    assert not [e for e in caja.eventos if e[0] == "supervisor"]  # en dictar no hay supervisor


def test_en_dictar_nyx_order_por_el_cli_llega_a_la_orquestadora_bajo_demanda(monkeypatch, capsys, tmp_path):  # c2
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE)
    capsys.readouterr()
    _cli(monkeypatch, "order", "¿qué", "hora", "es?", servicio=h)
    capsys.readouterr()
    assert len(caja.orquestadores) == 1 and ("orden", "¿qué hora es?") in caja.eventos


def test_en_dictar_la_orden_vacia_del_canal_dice_dime_como_hoy(monkeypatch, tmp_path):  # c3
    h, caja = _servicio(monkeypatch, tmp_path, _con_voz())
    h["order"]("   ")
    assert ("voz", "Dime.", False) in caja.eventos and ("ui", "done", "nyx-agent: ¿sí?") in caja.eventos
    assert not [e for e in caja.eventos if e[0] == "orden"]


class _PiOneShot:
    """Proceso pi falso: responde y muere en cuanto el lector le pregunta. Guarda argv y kwargs
    del lanzamiento para poder comprobar la sesión y el cwd.»"""

    def __init__(self, cmd, text, kw):
        self.cmd, self.text, self.kw, self.returncode = cmd, text, kw, None

    def communicate(self):
        self.returncode = 0
        return self.text, ""

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


def _procesos(monkeypatch, respuesta="Son las cinco"):
    """Todo proceso que nyx lance pasa por aquí (nunca spawn real): devuelve la lista de lanzamientos."""
    spawns = []
    monkeypatch.setattr(o.subprocess, "Popen", lambda cmd, **kw: spawns.append(_PiOneShot(cmd, respuesta, kw)) or spawns[-1])
    return spawns


def _hilos_de_ordenes(monkeypatch) -> list[threading.Thread]:
    """Los hilos que nyx.orders arranque durante el test, para esperar a que terminen (#23): el lector
    de un pi one-shot que llega tarde a say() → log() tras el teardown escribía en el log real.
    Solo el nombre `threading` de nyx.orders: el módulo es de todo el proceso (pytest incluido)."""
    hilos = []

    class _Hilo(threading.Thread):
        def start(self):
            hilos.append(self)
            super().start()

    class _Threading:
        Thread = _Hilo

        def __getattr__(self, name):
            return getattr(threading, name)

    monkeypatch.setattr(o, "threading", _Threading())
    return hilos


def test_en_dictar_con_backend_efimero_nyx_order_se_ejecuta_como_hoy(monkeypatch, tmp_path):  # c1
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/pi" if c == "pi" else None)
    monkeypatch.setattr(o, "STATE_DIR", tmp_path / "state")
    spawns = _procesos(monkeypatch)
    h, caja = _servicio(monkeypatch, tmp_path, _con_voz(), real=True)  # backend = "efimero"
    h["order"]("¿qué hora es?")
    _esperar(lambda: ("voz", "Son las cinco", True) in caja.eventos, caja.eventos, "la respuesta en voz alta")
    (pi,) = spawns  # UN pi one-shot…
    argv = pi.cmd
    assert "-p" in argv and argv[argv.index("--") + 1] == "¿qué hora es?"  # …con la orden tras «--»
    assert argv[argv.index("--session-dir") + 1] == str(o.STATE_DIR / "nyx-agent-sessions")  # la sesión de siempre
    assert pi.kw["cwd"] == Path.home()  # y el cwd de siempre
    _esperar(lambda: pi.poll() == 0, caja.eventos, "la muerte del pi")  # el proceso muere
    assert not [e for e in caja.eventos if e[0] == "supervisor"] and len(spawns) == 1


def test_en_dictar_sin_backend_nyx_order_responde_el_motivo_y_no_lanza_nada(monkeypatch, tmp_path):  # c7
    monkeypatch.setattr(o.shutil, "which", lambda c: None)  # ni pi ni herdr
    monkeypatch.setattr(o, "STATE_DIR", tmp_path / "state")
    spawns = _procesos(monkeypatch)
    h, caja = _servicio(monkeypatch, tmp_path, _con_voz(), real=True)
    h["order"]("¿qué hora es?")
    motivo = "Nyx no está disponible: falta pi. Instálalo para poder darme órdenes."
    assert ("voz", motivo, False) in caja.eventos and ("ui", "error", motivo) in caja.eventos  # el motivo actual
    assert spawns == []  # no lanza nada
    assert json.loads(h["status"]())["nyx"]["backend"] is None and json.loads(h["status"]())["nyx"]["reason"] == motivo


class _PiResidente:
    """pi en segundo plano falso: vivo hasta que el test lo mata; su stdin recibe las órdenes y su
    stdout se agota enseguida (el lector de eventos termina).»"""

    def __init__(self, cmd, kw):
        self.cmd, self.rc, self.terminates, self.escrito = cmd, None, 0, []
        self.stdin, self.stdout = self, iter(())

    def poll(self):
        return self.rc

    def terminate(self):
        self.terminates += 1
        self.rc = -15

    def wait(self, timeout=None):
        return self.rc

    def kill(self):
        self.rc = -9

    def write(self, s):
        self.escrito.append(s)

    def flush(self):
        pass


def _supervisores_vivos() -> int:
    return sum(1 for t in threading.enumerate() if t.name == "nyx-supervisor")


def _config_pi(autostart: bool = True) -> str:
    return _con_voz().replace('backend = "efimero"', f'backend = "pi"\nautostart = {str(autostart).lower()}')


def test_en_dictar_con_backend_pi_nyx_order_deja_un_pi_residente_vivo_y_sin_supervisor(monkeypatch, tmp_path):  # c4
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/pi" if c == "pi" else None)  # auto sin herdr
    monkeypatch.setattr(o, "STATE_DIR", tmp_path / "state")
    spawns = []
    monkeypatch.setattr(o.subprocess, "Popen", lambda cmd, **kw: spawns.append(_PiResidente(cmd, kw)) or spawns[-1])
    supervisores = _supervisores_vivos()
    h, caja = _servicio(monkeypatch, tmp_path, _config_pi(), real=True)
    assert json.loads(h["status"]())["nyx"] is None and spawns == []  # nada arrancado hasta que haga falta
    h["order"]("¿qué hora es?")
    (pi,) = spawns  # la orquestadora levanta el pi residente…
    assert "--mode" in pi.cmd and pi.cmd[pi.cmd.index("--mode") + 1] == "rpc" and pi.poll() is None  # …como hoy
    assert [json.loads(s) for s in pi.escrito] == [{"type": "prompt", "message": "¿qué hora es?"}]  # y la orden le llega
    assert not [e for e in caja.eventos if e[0] == "voz"]  # sin «repítemelo»: la primera orden entra
    st = json.loads(h["status"]())  # el status expone el backend y su estado
    assert st["mode"] == "dictar" and st["nyx"]["backend"] == "pi" and st["nyx"]["state"] in ("working", "idle")
    assert _supervisores_vivos() == supervisores  # no hay supervisor
    pi.rc = -15  # el proceso muere…
    time.sleep(0.05)  # …y nada lo relanza (el status del tray cachearía el estado 5 s: no es la prueba)
    assert len(spawns) == 1 and pi.terminates == 0 and _supervisores_vivos() == supervisores


def test_en_dictar_sin_autostart_la_primera_orden_arranca_pi_para_la_siguiente_como_hoy(monkeypatch, tmp_path):  # c4
    """Con autostart = false pasa lo mismo que hoy en órdenes: la orquestadora no arranca nada por
    su cuenta; un envío fallido responde «la estoy arrancando, repítemelo» y la deja lista para la próxima."""
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/pi" if c == "pi" else None)
    monkeypatch.setattr(o, "STATE_DIR", tmp_path / "state")
    spawns = []
    monkeypatch.setattr(o.subprocess, "Popen", lambda cmd, **kw: spawns.append(_PiResidente(cmd, kw)) or spawns[-1])
    h, caja = _servicio(monkeypatch, tmp_path, _config_pi(autostart=False), real=True)
    h["order"]("¿qué hora es?")
    assert ("voz", "Nyx-agent no está en marcha. La estoy arrancando, repítemelo en un momento.", False) in caja.eventos
    _esperar(lambda: len(spawns) == 1, caja.eventos, "el pi arrancado para la próxima")
    assert [json.loads(s)["message"] for s in spawns[0].escrito] == []  # la orden perdida no se cuela después
    h["order"]("¿qué tiempo hace?")
    assert [json.loads(s) for s in spawns[0].escrito] == [{"type": "prompt", "message": "¿qué tiempo hace?"}]


def test_en_dictar_con_auto_y_herdr_nyx_order_arranca_server_y_agente_y_no_se_cierra_nada(monkeypatch, tmp_path):  # c5
    llamadas, estado = [], {"agente": False}

    def herdr(*a, timeout=10):
        llamadas.append(a)
        if a[:2] == ("agent", "get"):
            return (0, {"result": {"agent": {"agent_status": "idle"}}}, "") if estado["agente"] else (1, None, "")
        if a[:2] == ("workspace", "create"):
            estado["agente"] = True
            return (0, {"result": {"root_pane": {"pane_id": "w1:p1"}}}, "")
        return (0, {"result": {}}, "")
    monkeypatch.setattr(o.shutil, "which", lambda c: f"/usr/bin/{c}")  # herdr instalado
    monkeypatch.setattr(o, "_ensure_herdr_server", lambda timeout=8.0: llamadas.append(("ensure-herdr-server",)) or (True, ""))
    monkeypatch.setattr(o, "_herdr", herdr)
    spawns = _procesos(monkeypatch)
    h, caja = _servicio(monkeypatch, tmp_path, _con_voz().replace('backend = "efimero"', 'backend = "auto"'), real=True)
    h["order"]("¿qué hora es?")
    assert ("ensure-herdr-server",) in llamadas  # puede arrancar el herdr server, como hoy
    assert ("workspace", "create", "--label", "nyx-agent") in [c[:4] for c in llamadas]  # …y el agente
    assert ("agent", "start", "nyx-agent", "--kind", "pi", "--pane", "w1:p1") in [c[:7] for c in llamadas]
    assert ("agent", "prompt", "nyx-agent", "¿qué hora es?") in [c[:4] for c in llamadas]  # la orden le llega
    assert spawns == [] and not [e for e in caja.eventos if e[0] == "voz"]  # sin pi en segundo plano, sin «repítemelo»
    st = json.loads(h["status"]())
    assert st["mode"] == "dictar" and st["nyx"]["backend"] == "herdr" and st["nyx"]["state"] == "idle"
    json.loads(h["status"]())
    assert not [c for c in llamadas if "close" in c]  # seguir en dictar no cierra ni el workspace ni su agente


def test_la_orquestadora_bajo_demanda_se_reutiliza_al_pasar_a_ordenes_y_se_detiene_al_volver_a_dictar(monkeypatch, tmp_path):  # c6
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE, dictado="Nyx, abre el repo nyx")
    h["order"]("¿qué hora es?")  # en dictar: bajo demanda, sin supervisor
    (bajo_demanda,) = caja.orquestadores
    assert bajo_demanda.supervisor is False
    assert _cambiar(h, "ordenes") == {"ok": True, "mode": "ordenes", "changed": True}
    assert len(caja.orquestadores) == 1  # se reutiliza: no se duplica
    assert bajo_demanda.supervisor is True and caja.eventos.count(("supervisor", 1)) == 1  # …con su supervisor
    st = json.loads(h["status"]())
    assert st["mode"] == "ordenes" and st["nyx"]["backend"] == "efimero"
    caja.eventos.clear()
    _dictar(h, caja)  # y ahora «Nyx, …» va a ella
    assert ("orden", "Abre el repo nyx") in caja.eventos and not [e for e in caja.eventos if e[0] == "emit"]
    assert _cambiar(h, "dictar")["ok"]  # volver a dictar: M1
    assert caja.eventos.count(("standby", 1)) == 1 and bajo_demanda.supervisor is False
    assert json.loads(h["status"]())["nyx"] is None  # retirada (supervisor parado, residente terminado)
    caja.eventos.clear()
    _dictar(h, caja)
    assert ("emit", "Nyx, abre el repo nyx") in caja.eventos and not [e for e in caja.eventos if e[0] == "orden"]
    h["order"]("otra")  # una orden explícita posterior construye una nueva (la vieja quedó en standby)
    assert len(caja.orquestadores) == 2 and ("orden", "otra") in caja.eventos and caja.orquestadores[0] is bajo_demanda


# ------------------------------------------------- nyx agent honra el modo (#17, D6/R6)
def _herdr_falso(monkeypatch, tmp_path, llamadas):
    """herdr «instalado y parado»: which lo encuentra, pero nada es real — ni los comandos (se
    registran), ni el arranque del server, ni el directorio de estado (como los tests de herdr
    de test_orders): una regresión no escribiría el herdr-server.log del runner.»"""
    monkeypatch.setattr(o.shutil, "which", lambda c: f"/usr/bin/{c}")
    monkeypatch.setattr(o, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(o, "_herdr", lambda *a, timeout=10: llamadas.append(a) or (1, None, ""))
    monkeypatch.setattr(o, "_ensure_herdr_server",
                        lambda timeout=8.0: llamadas.append(("ensure-herdr-server",)) or (True, ""))


@pytest.mark.parametrize("args", [("agent",), ("agent", "restart"), ("trinity",), ("trinity", "restart")],
                         ids=["agent", "restart", "alias", "alias-restart"])
def test_en_dictar_nyx_agent_sin_servicio_dice_que_estan_desactivadas_y_no_lanza_nada(monkeypatch, capsys, tmp_path, args):  # c8
    _config_en(tmp_path, monkeypatch, CFG_SIN_CLAVE.replace('backend = "efimero"', 'backend = "auto"'))
    lanzados = _procesos(monkeypatch)
    monkeypatch.setattr(o.subprocess, "run", lambda cmd, **kw: lanzados.append(cmd))
    llamadas = []
    _herdr_falso(monkeypatch, tmp_path, llamadas)
    with pytest.raises(SystemExit) as e:
        _cli(monkeypatch, *args)  # servicio parado
    err = e.value.code
    out = capsys.readouterr()
    assert isinstance(err, str) and "desactivadas" in err and "nyx mode ordenes" in err and "Órdenes por voz" in err
    assert out.out == "" and "Traceback" not in out.err  # solo el aviso
    assert lanzados == [] and llamadas == []  # ni herdr server, ni pi, ni agente: el modo se mira ANTES del backend


@pytest.mark.parametrize("args", [("agent",), ("agent", "restart")], ids=["agent", "restart"])
def test_en_dictar_nyx_agent_con_servicio_el_servicio_responde_lo_mismo_y_no_lanza_nada(monkeypatch, capsys, tmp_path, args):  # c9
    lanzados = _procesos(monkeypatch)
    llamadas = []
    _herdr_falso(monkeypatch, tmp_path, llamadas)
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE.replace('backend = "efimero"', 'backend = "auto"'), real=True)
    capsys.readouterr()
    _cli(monkeypatch, *args, servicio=h)
    out = capsys.readouterr().out
    assert "desactivadas" in out and "nyx mode ordenes" in out and "Órdenes por voz" in out  # la respuesta del servicio
    assert caja.orquestadores == [] and lanzados == [] and llamadas == []  # no hay proceso nuevo


@pytest.mark.parametrize("comando", ["agent-start", "agent-restart", "session"])
def test_en_dictar_los_comandos_de_agente_y_sesion_del_canal_dicen_desactivadas_y_no_lanzan_nada(monkeypatch, tmp_path, comando):  # c10
    lanzados = _procesos(monkeypatch)
    llamadas = []
    _herdr_falso(monkeypatch, tmp_path, llamadas)
    h, caja = _servicio(monkeypatch, tmp_path, CFG_SIN_CLAVE.replace('backend = "efimero"', 'backend = "auto"'), real=True)
    assert "desactivadas" in h[comando]("") and "nyx mode ordenes" in h[comando]("")
    assert lanzados == [] and llamadas == []  # no construyen nada


def test_en_dictar_con_un_pi_residente_bajo_demanda_reiniciar_agente_o_sesion_nueva_no_lo_tocan(monkeypatch, tmp_path):  # F2 / c10
    """Hay una orquestadora viva en dictar (la de #17, con su pi residente): arrancar, «Reiniciar
    Nyx» y «Sesión nueva» por el canal dicen que están desactivadas SIN tocarla (ni relanzarla,
    ni pararla, ni rotar la sesión) — lo que el de la ronda anterior no llegaba a montar."""
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/pi" if c == "pi" else None)
    monkeypatch.setattr(o, "STATE_DIR", tmp_path / "state")
    spawns = []
    monkeypatch.setattr(o.subprocess, "Popen", lambda cmd, **kw: spawns.append(_PiResidente(cmd, kw)) or spawns[-1])
    h, caja = _servicio(monkeypatch, tmp_path, _config_pi(), real=True)
    h["order"]("¿qué hora es?")  # bajo demanda: un pi residente
    (pi,) = spawns
    respuestas = [h[c]("") for c in ("agent-start", "agent-restart", "session")]
    assert len(set(respuestas)) == 1 and "desactivadas" in respuestas[0] and "nyx mode ordenes" in respuestas[0]
    assert len(spawns) == 1 and pi.terminates == 0 and pi.poll() is None  # ni relanzado ni parado
    assert len(pi.escrito) == 1 and not [e for e in caja.eventos if e[0] == "voz" and e[1] == "Sesión nueva."]
    h["order"]("¿qué tiempo hace?")  # sigue viva y es la misma: la orden le llega a ella
    assert len(spawns) == 1 and [json.loads(s)["message"] for s in pi.escrito] == ["¿qué hora es?", "¿qué tiempo hace?"]


def test_en_dictar_con_un_efimero_bajo_demanda_sesion_nueva_no_rota_la_sesion(monkeypatch, tmp_path):  # F2 / c10
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/pi" if c == "pi" else None)
    monkeypatch.setattr(o, "STATE_DIR", tmp_path / "state")
    hilos = _hilos_de_ordenes(monkeypatch)
    spawns = _procesos(monkeypatch)
    h, caja = _servicio(monkeypatch, tmp_path, _con_voz(), real=True)  # backend = "efimero"
    h["order"]("primera")  # bajo demanda
    _esperar(lambda: ("voz", "Son las cinco", True) in caja.eventos, caja.eventos, "la respuesta en voz alta")
    assert "desactivadas" in h["session"]("") and "desactivadas" in h["agent-restart"]("")
    assert not [e for e in caja.eventos if e[0] == "voz" and e[1] == "Sesión nueva."]  # sin «Sesión nueva.» por voz
    h["order"]("segunda")
    _esperar(lambda: len(spawns) == 2, caja.eventos, "el segundo one-shot")
    assert "--continue" in spawns[1].cmd  # la sesión no se rotó: retoma la conversación
    _esperar(lambda: not any(t.is_alive() for t in hilos), caja.eventos, "los lectores de los one-shot")  # #23


# ------------------------------------------------- criterio 11: en órdenes como hoy; documentación (R9)
def test_en_ordenes_nyx_agent_nyx_order_y_el_canal_siguen_como_hoy(monkeypatch, capsys, tmp_path):  # c11
    h, caja = _servicio(monkeypatch, tmp_path, _ordenes())
    capsys.readouterr()
    _cli(monkeypatch, "agent", servicio=h)
    assert capsys.readouterr().out.strip() == "listo"  # la arranca…
    _cli(monkeypatch, "agent", "restart", servicio=h)
    assert capsys.readouterr().out.strip() == "listo"  # …y la reinicia
    _cli(monkeypatch, "order", "¿qué hora es?", servicio=h)
    capsys.readouterr()
    assert len(caja.orquestadores) == 1 and ("orden", "¿qué hora es?") in caja.eventos  # la del arranque, sin duplicar
    assert h["order"]("¿qué tiempo hace?") is None and ("orden", "¿qué tiempo hace?") in caja.eventos
    assert h["session"]("") == "" and ("supervisor", 1) in caja.eventos


def test_en_ordenes_nyx_agent_sin_servicio_sigue_yendo_al_backend(monkeypatch, capsys, tmp_path):  # c11
    _config_en(tmp_path, monkeypatch, _ordenes().replace('backend = "efimero"', 'backend = "pi"'))
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/pi" if c == "pi" else None)
    lanzados = _procesos(monkeypatch)
    with pytest.raises(SystemExit):
        _cli(monkeypatch, "agent")
    out = capsys.readouterr().out
    assert "desactivadas" not in out and "systemctl --user start nyx" in out  # como hoy: el backend pi pide el servicio
    assert lanzados == []


def test_la_ayuda_y_el_readme_dicen_la_verdad_sobre_order_y_agent_en_dictar():  # R9
    orden = _entrada_de_la_ayuda("nyx order")
    assert "solo en modo ordenes" not in orden and "dos modos" in orden and "nyx mode ordenes" in orden
    assert "al instante" in orden and "segundo plano" in orden  # F1: el canal responde ok ANTES de ejecutar la orden
    assert "«Nyx, …»" in orden and orden.count("«") == orden.count("»")  # F5: comillas equilibradas
    agente = _entrada_de_la_ayuda("nyx agent")
    assert "solo en modo ordenes" in agente and "desactivadas" in agente  # en dictar lo dice, sin lanzar nada
    readme = (RAIZ / "README.md").read_text(encoding="utf-8")
    seccion = readme[readme.index("## Nyx: órdenes por voz"):readme.index("## Comandos de voz")]
    assert "los dos modos" in seccion and "lo mismo, por texto" not in seccion  # `nyx order` ya no es «lo mismo» que «Nyx, …»
    assert "al instante" in seccion and "segundo plano" in seccion  # F1: `nyx order` devuelve ok; el servicio ejecuta en segundo plano
    assert "lo único que va en modo órdenes" not in seccion  # F5: `nyx agent` también es solo de órdenes
    assert "nyx agent" in seccion and "solo en modo órdenes" in seccion  # …y `nyx agent` sí es solo de órdenes


# ------------------------------------------------- ronda de arreglo de #17 (F1-F5)
def test_en_dictar_la_orden_vacia_no_construye_la_orquestadora_ni_arranca_nada(monkeypatch, tmp_path):  # F3
    """Una orden vacía no es un «uso explícito» (M7): solo dice «Dime.», sin levantar un pi residente."""
    monkeypatch.setattr(o.shutil, "which", lambda c: "/usr/bin/pi" if c == "pi" else None)
    monkeypatch.setattr(o, "STATE_DIR", tmp_path / "state")
    spawns = []
    monkeypatch.setattr(o.subprocess, "Popen", lambda cmd, **kw: spawns.append(_PiResidente(cmd, kw)) or spawns[-1])
    h, caja = _servicio(monkeypatch, tmp_path, _config_pi(), real=True)
    h["order"]("   ")
    assert ("voz", "Dime.", False) in caja.eventos and ("ui", "done", "nyx-agent: ¿sí?") in caja.eventos
    assert spawns == [] and json.loads(h["status"]())["nyx"] is None  # ni construcción ni proceso
