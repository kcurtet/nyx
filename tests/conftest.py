import pytest

import nyx.launch
import nyx.remind
import nyx.vol

# Módulos cuya main() corta por sys.platform == "win32" antes de nada.
# sys es un singleton: parchearlo por cualquiera de ellos lo parchea para todos.
_MODULOS_PLATAFORMA = (nyx.launch, nyx.remind, nyx.vol)


@pytest.fixture(autouse=True)
def _log_aislado(tmp_path):
    """Los tests no escriben en el log real (~/.local/state/nyx/nyx.log): cada test tiene el suyo.

    `_log_file` NO va por monkeypatch a propósito: al restaurarlo a None, un hilo daemon que
    sobreviva al test y llame a log() (los de #17 con la orquestadora real, los de carga de la
    voz) reabriría el log REAL. Tras cada test el handle se cierra y se sustituye por un sumidero
    (/dev/null): lo que llegue tarde se pierde, nunca al disco del usuario."""
    import os

    import nyx.config as cfg

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cfg, "STATE_DIR", tmp_path / "state")
        mp.setattr(cfg, "LOG_PATH", tmp_path / "state" / "nyx.log")  # PRIMERO la ruta del test…
        cfg._log_file = None  # …y LUEGO el handle: nunca `_log_file` None con la ruta real a la vista
        yield
    if cfg._log_file is not None and getattr(cfg._log_file, "name", "") != os.devnull:
        cfg._log_file.close()
    cfg._log_file = open(os.devnull, "a", encoding="utf-8")


@pytest.fixture(autouse=True)
def _plataforma_linux(monkeypatch):
    """La suite corre como en Linux por defecto; el test del stub win32 se pone a win32 él mismo
    (corre después, así que su setattr gana). Sin diccionario de nombres de módulo: pytest importa
    test_launch sin el prefijo tests. y el lookup fallaba silenciosamente en Windows."""
    for mod in _MODULOS_PLATAFORMA:
        monkeypatch.setattr(mod.sys, "platform", "linux")
