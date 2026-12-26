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

    monkeypatch.setattr(cfg, "STATE_DIR", tmp_path / "state")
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
def _plataforma_linux(monkeypatch):
    """La suite corre como en Linux por defecto; el test del stub win32 se pone a win32 él mismo
    (corre después, así que su setattr gana). Sin diccionario de nombres de módulo: pytest importa
    test_launch sin el prefijo tests. y el lookup fallaba silenciosamente en Windows."""
    for mod in _MODULOS_PLATAFORMA:
        monkeypatch.setattr(mod.sys, "platform", "linux")
