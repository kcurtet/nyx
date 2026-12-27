import pytest

import nyx.launch
import nyx.remind
import nyx.vol

# Módulos cuya main() corta por sys.platform == "win32" antes de nada.
# sys es un singleton: parchearlo por cualquiera de ellos lo parchea para todos.
_MODULOS_PLATAFORMA = (nyx.launch, nyx.remind, nyx.vol)


class _Sumidero:
    """Handle de log que descarta. log() solo abre LOG_PATH cuando _log_file es None: con esto
    puesto en su lugar, una escritura tardía no abre ningún fichero (#23)."""

    def write(self, *_):
        pass


_SUMIDERO = _Sumidero()


@pytest.fixture(autouse=True)
def _log_aislado(tmp_path, monkeypatch):
    """Los tests no escriben en el log real de nyx (~/.local/state/nyx/nyx.log).

    Cinturón (#23): un hilo del test que llegue tarde a log() tras el teardown (el lector de un
    pi one-shot llega a say() → log() cuando este fixture ya devolvió LOG_PATH la de verdad)
    encontraba _log_file None y abría el log real. El teardown cierra el handle del test y deja
    un sumidero en su lugar; y al deshacer, monkeypatch repone ese mismo sumidero (es el valor
    anterior con el que entra _log_file), antes de devolver LOG_PATH la real. Fuera de un test
    _log_file nunca es None: log() no abre el fichero real."""
    import nyx.config as cfg
    from nyx import orders

    monkeypatch.setattr(cfg, "STATE_DIR", tmp_path / "state")
    # orders.py importa STATE_DIR por valor (`from .config import STATE_DIR`): sin esto, el test que
    # arranca el server de herdr escribe herdr-server.log en el ~/.local/state/nyx real del runner
    monkeypatch.setattr(orders, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(cfg, "LOG_PATH", tmp_path / "state" / "nyx.log")
    monkeypatch.setattr(cfg, "LOG_LEVEL", "info")  # el defecto: un load() de otro test no filtra este
    monkeypatch.setattr(cfg, "LOG_TRANSCRIPTS", False)  # ídem: una config migrada de otro test no lo activa
    monkeypatch.setattr(cfg, "LOG_ROTATE", False)  # solo el test que finge ser el servicio rota
    cfg._log_file = _SUMIDERO
    monkeypatch.setattr(cfg, "_log_file", None)
    yield
    handle, cfg._log_file = cfg._log_file, _SUMIDERO
    if handle is not None and handle is not _SUMIDERO:
        handle.close()


@pytest.fixture(autouse=True)
def _config_aislada(tmp_path, monkeypatch):
    """Ningún test toca la config real del runner (~/.config/nyx), ni en este proceso ni en un hijo.

    Incidente de #35: test_log arrancaba el servicio sobre el EJEMPLO ([tray] enabled = true) y
    start_tray() lanzaba `python -m nyx tray` DE VERDAD; su main() corre migrate.run() con el entorno
    del runner y escribió [log] transcripts = true en el ~/.config/nyx de quien corría la suite
    (antes era un no-op por el marcador de orders). Dos cinturones: los nombres que config.py calcula
    al importar van a tmp_path (quien los parchee él mismo gana: su setattr corre después) y también
    el ENTORNO, que es lo que un hijo hereda (clean_child_env copia os.environ): un `nyx …` arrancado
    desde un test resuelve hogar, config y estado bajo tmp_path, como su padre. Mismo juego de
    variables que test_cli_ligero._entorno."""
    import nyx.config as cfg

    for attr, val in (("CONFIG_DIR", tmp_path / ".config" / "nyx"),
                      ("CONFIG_PATH", tmp_path / ".config" / "nyx" / "config.toml"),
                      ("LEGACY_CONFIG", tmp_path / ".config" / "voice-agent" / "config.toml")):
        monkeypatch.setattr(cfg, attr, val)
    for var, val in (("HOME", tmp_path), ("USERPROFILE", tmp_path),  # Path.home(): HOME en Linux, USERPROFILE en Windows
                     ("XDG_CONFIG_HOME", tmp_path / ".config"), ("XDG_STATE_HOME", tmp_path / ".local" / "state"),
                     ("APPDATA", tmp_path / "AppData" / "Roaming"), ("LOCALAPPDATA", tmp_path / "AppData" / "Local")):
        monkeypatch.setenv(var, str(val))


@pytest.fixture(autouse=True)
def _sin_portaudio(monkeypatch):
    """Ningún test carga PortAudio de verdad: el CI no tiene servidor de audio.

    `import sounddevice` inicializa PortAudio: en un runner de Linux sin PulseAudio ni ALSA lanza
    `PortAudioError: Error initializing PortAudio`, y en Windows, sin la librería, `OSError: PortAudio
    library not found` (#51). #48 trajo los primeros tests que crean un
    Recorder real (solo con su callback, sin stream) y el CI se puso rojo en ambos. Con un
    módulo vacío en sys.modules el Recorder se construye sin tocar el audio; quien necesita un
    sounddevice con cara (InputStream, query_devices) instala el suyo con monkeypatch.setitem y gana,
    porque corre después."""
    import sys
    import types

    monkeypatch.setitem(sys.modules, "sounddevice", types.ModuleType("sounddevice"))


@pytest.fixture(autouse=True)
def _plataforma_linux(monkeypatch):
    """La suite corre como en Linux por defecto; el test del stub win32 se pone a win32 él mismo
    (corre después, así que su setattr gana). Sin diccionario de nombres de módulo: pytest importa
    test_launch sin el prefijo tests. y el lookup fallaba silenciosamente en Windows.

    numpy mira sys.platform al importarse (bajo «linux» llama a os.uname(), que en Windows no
    existe): que se importe con la plataforma de verdad, antes de parchear.
    """
    import numpy  # noqa: F401

    for mod in _MODULOS_PLATAFORMA:
        monkeypatch.setattr(mod.sys, "platform", "linux")


@pytest.fixture(autouse=True)
def _hilos_de_dictado_parados():
    """Ningún hilo de dictado en vivo (`nyx-dictado`, spec #41, #48) sobrevive a un test. La parada del
    hilo es evento + centinela: al cancelar, una transcripción en curso acaba y su resultado se descarta,
    sin publicar nada; aquí se le ESPERA (join con plazo) y, si sigue vivo —un dictado que el test dejó
    grabando—, el test sale mal con el motivo y se le cancela para que no envenene a los siguientes."""
    import threading

    de_dictado = lambda: {t for t in threading.enumerate() if t.name == "nyx-dictado"}  # noqa: E731
    anteriores = de_dictado()  # los que vengan de un test anterior roto se limpian, pero no se imputan a este
    yield
    propios = de_dictado() - anteriores
    for t in propios:
        t.join(2)
    colgados = [t for t in propios if t.is_alive()]
    for t in de_dictado():
        t.cancel()  # que un test roto no envenene a los siguientes; su fallo se señala igual
    assert not colgados, "el dictado seguía grabando al acabar el test (hilo nyx-dictado vivo): falta stop() o cancel()"
