"""Doctor: issues #8 y #9 — el check de voz mentía (✔ con el TTS caído: solo hacía
`import ptts`) y el check de servicio veía «no está en marcha» justo tras un restart
(systemd da la unidad por activa antes de que el socket acepte pings)."""
import json
import re
import sys
import types
from pathlib import Path

import pytest

import nyx.doctor as doc
import nyx.hotkey as hotkey

VOZ = {"tts": {"enabled": True, "voice": "Nerea", "key": "ctrl+0"}}


@pytest.fixture()
def _sin_audio(monkeypatch):
    """El check de salida de audio toca hardware: fuera de los tests de voz."""
    monkeypatch.setattr(doc, "_doctor_salida_audio", lambda r: None)


class _R:  # Report sin pintar: registra líneas (y secciones) para asertar
    def __init__(self):
        self.lineas = []
        self.secciones = []

    def section(self, title):
        self.secciones.append(title)

    def ok(self, what, detail=""):
        self.lineas.append(("ok", what, detail))

    def warn(self, what, detail=""):
        self.lineas.append(("warn", what, detail))

    def bad(self, what, detail=""):
        self.lineas.append(("bad", what, detail))


def _reloj_falso(monkeypatch):
    """Monotonic+sleep coordinados: los reintentos de arranque avanzan sin esperar."""
    ahora = [0.0]
    monkeypatch.setattr(doc.time, "monotonic", lambda: ahora[0])
    monkeypatch.setattr(doc.time, "sleep", lambda s: ahora.__setitem__(0, ahora[0] + s))


# --- #9: esperar a que el socket acepte pings tras el restart -------------------------
def test_status_espera_el_arranque_del_socket(monkeypatch):
    _reloj_falso(monkeypatch)
    respuestas = [False, False]  # restart: la unidad activa, el socket aún no
    monkeypatch.setattr(hotkey, "is_running", lambda: respuestas.pop(0) if respuestas else True)
    monkeypatch.setattr(hotkey, "send_command", lambda cmd: '{"version": "9.9"}')
    st = doc._status_con_arranque(_R())
    assert st == {"version": "9.9"}


def test_status_declara_caida_solo_tras_la_espera(monkeypatch):
    _reloj_falso(monkeypatch)
    monkeypatch.setattr(hotkey, "is_running", lambda: False)
    r = _R()
    assert doc._status_con_arranque(r, settle=2.0) is None
    assert ("warn", "no está en marcha", "systemctl --user start nyx  (o ejecuta `nyx`)") in r.lineas


def test_status_viva_sin_status_no_miente(monkeypatch):
    _reloj_falso(monkeypatch)
    monkeypatch.setattr(hotkey, "is_running", lambda: True)
    monkeypatch.setattr(hotkey, "send_command", lambda cmd: (_ for _ in ()).throw(ValueError("feo")))
    r = _R()
    assert doc._status_con_arranque(r) == {}  # viva: dict vacío, no None
    assert ("ok", "en marcha", "") in r.lineas


# --- #8: el veredicto de la voz lo da quien intentó cargarla --------------------------
@pytest.mark.usefixtures("_sin_audio")
def test_voz_ok_con_tts_ready_del_servicio():
    r = _R()
    doc._doctor_voz(r, VOZ, {"tts_ready": True})
    assert r.lineas == [("ok", "voz phonon · Nerea · tecla ctrl+0 (o «léeme esto»)", "")]


@pytest.mark.usefixtures("_sin_audio")
def test_voz_caida_reporta_el_error_real_del_log(monkeypatch, tmp_path):
    log = tmp_path / "nyx.log"
    log.write_text("2026-12-26 01:00:00 INFO [tts] phonon listo · voz Nerea\n"
                   "2026-12-26 01:01:00 ERROR [tts] no disponible: cannot fetch config.json (GatedRepo)\n", encoding="utf-8")
    monkeypatch.setattr(doc.config, "LOG_PATH", log)
    r = _R()
    doc._doctor_voz(r, VOZ, {"tts_ready": False})
    what, detail = r.lineas[0][1], r.lineas[0][2]
    assert r.lineas[0][0] == "bad" and what == "la voz no carga"
    assert "GatedRepo" in detail and str(log) in detail


@pytest.mark.usefixtures("_sin_audio")
def test_voz_sin_servicio_no_da_veredicto_falso():
    r = _R()
    doc._doctor_voz(r, VOZ, None)
    assert r.lineas[0][0] == "warn" and "no comprobado" in r.lineas[0][2]


@pytest.mark.usefixtures("_sin_audio")
def test_voz_cargando_no_es_fallo_ni_log_viejo(monkeypatch, tmp_path):
    # cargar tarda ~8 s: un doctor lanzado en ese hueco no debe decir «no carga»
    # con una línea vieja del log como detalle
    log = tmp_path / "nyx.log"
    log.write_text("2026-12-26 01:51:00 ERROR [tts] no disponible: GatedRepo (línea vieja)\n", encoding="utf-8")
    monkeypatch.setattr(doc.config, "LOG_PATH", log)
    r = _R()
    doc._doctor_voz(r, VOZ, {"tts_ready": False, "tts_loading": True})
    estado, detalle = r.lineas[0][0], r.lineas[0][2]
    assert estado == "warn" and "cargando" in detalle
    assert "GatedRepo" not in detalle


@pytest.mark.usefixtures("_sin_audio")
@pytest.mark.parametrize("st", [{"tts_state": "no_pedida", "gpu_free": True},
                                {"tts_ready": False, "gpu_free": True, "tts_loading": True}],  # servicio anterior a #18
                         ids=["tts_state", "campos-viejos"])
def test_voz_en_gpu_libre_es_carga_bajo_demanda_no_caida(st):
    # el modo GPU libre baja la voz a propósito (y en la versión anterior ready quedaba a False):
    # no es fallo, y «Usar GPU» ya no la recarga — vuelve al pedirla (spec 010, D8)
    r = _R()
    doc._doctor_voz(r, VOZ, st)
    assert r.lineas[0][0] == "ok" and "bajo demanda" in r.lineas[0][2]
    assert "Usar GPU" not in r.lineas[0][2]


# --- #18 (R8): la voz figura como carga bajo demanda; el doctor lee tts_state -----------------
@pytest.mark.usefixtures("_sin_audio")
def test_voz_no_pedida_es_carga_bajo_demanda_y_no_cargando():
    """El estado normal tras el arranque. Con solo tts_loading (True en «no pedida») el doctor
    decía «todavía cargando» para siempre: regresión visible de una función que existe."""
    r = _R()
    doc._doctor_voz(r, VOZ, {"tts_state": "no_pedida", "tts_ready": False, "tts_loading": True})
    assert r.lineas[0][0] == "ok" and "bajo demanda" in r.lineas[0][2]
    assert "cargando" not in r.lineas[0][2]


@pytest.mark.usefixtures("_sin_audio")
def test_voz_cargando_avisa_como_hoy():
    r = _R()
    doc._doctor_voz(r, VOZ, {"tts_state": "cargando", "tts_ready": False, "tts_loading": True})
    assert r.lineas[0][0] == "warn" and "cargando" in r.lineas[0][2]


@pytest.mark.usefixtures("_sin_audio")
def test_voz_lista_por_tts_state_aunque_el_campo_viejo_diga_lo_contrario():
    r = _R()
    doc._doctor_voz(r, VOZ, {"tts_state": "lista", "tts_ready": False, "tts_loading": False})
    assert r.lineas == [("ok", "voz phonon · Nerea · tecla ctrl+0 (o «léeme esto»)", "")]


@pytest.mark.usefixtures("_sin_audio")
def test_voz_fallida_reporta_el_error_del_log(monkeypatch, tmp_path):
    log = tmp_path / "nyx.log"
    log.write_text("2026-12-26 01:00:00 ERROR [tts] no disponible: cannot fetch config.json (GatedRepo)\n", encoding="utf-8")
    monkeypatch.setattr(doc.config, "LOG_PATH", log)
    r = _R()
    doc._doctor_voz(r, VOZ, {"tts_state": "fallida", "tts_ready": False, "tts_loading": False})
    assert r.lineas[0][0] == "bad" and r.lineas[0][1] == "la voz no carga"
    assert "GatedRepo" in r.lineas[0][2]


@pytest.mark.usefixtures("_sin_audio")
def test_voz_fallida_por_vencimiento_del_plazo_reporta_ese_motivo(monkeypatch, tmp_path):  # G2
    # tras el tope de carga la línea del log no es «no disponible»: el doctor también la encuentra
    log = tmp_path / "nyx.log"
    log.write_text("2026-12-26 01:00:00 ERROR [tts] la voz no ha terminado de cargar en 30 s; lo dejo (un reintento abrirá otro intento)\n",
                   encoding="utf-8")
    monkeypatch.setattr(doc.config, "LOG_PATH", log)
    r = _R()
    doc._doctor_voz(r, VOZ, {"tts_state": "fallida"})
    assert r.lineas[0][:2] == ("bad", "la voz no carga")
    assert "no ha terminado de cargar en 30 s" in r.lineas[0][2]


@pytest.mark.usefixtures("_sin_audio")
def test_voz_desactivada_segun_el_servicio():
    r = _R()
    doc._doctor_voz(r, VOZ, {"tts_state": "desactivada", "tts_ready": False, "tts_loading": False})
    assert r.lineas[0][:2] == ("warn", "desactivada en el servicio")


@pytest.mark.usefixtures("_sin_audio")
def test_voz_fallida_tambien_encuentra_un_fallo_del_log_anterior_al_formato_nuevo(monkeypatch, tmp_path):
    """#32: el nyx.log de antes de la fecha y el nivel (HH:MM:SS mensaje) sigue en la máquina del
    usuario hasta que la rotación lo empuje a .1: un fallo del TTS escrito ahí se explica igual."""
    log = tmp_path / "nyx.log"
    log.write_text("23:58:01 [tts] no disponible: GatedRepo (formato de antes del #32)\n"
                   "2026-12-26 00:00:02 INFO [stt] modelo large-v3-turbo listo en cuda (float16)\n", encoding="utf-8")
    monkeypatch.setattr(doc.config, "LOG_PATH", log)
    r = _R()
    doc._doctor_voz(r, VOZ, {"tts_state": "fallida"})
    assert r.lineas[0][:2] == ("bad", "la voz no carga") and "GatedRepo" in r.lineas[0][2]


@pytest.mark.parametrize("st, esperado", [
    ({"tts_state": "no_pedida"}, "bajo demanda (se carga al pedirla)"),
    ({"tts_state": "cargando"}, "cargando"),
    ({"tts_state": "lista"}, "lista"),
    ({"tts_state": "fallida"}, "no disponible"),
    ({"tts_state": "desactivada"}, "desactivada"),
    ({"tts_ready": True}, "lista"),  # servicio de la versión anterior: sin tts_state
    ({"tts_ready": False, "tts_loading": True}, "cargando"),
    ({"tts_ready": False, "gpu_free": True, "tts_loading": True}, "bajo demanda (se carga al pedirla)"),
    ({"tts_ready": False, "tts_loading": False}, "no disponible"),
], ids=["no_pedida", "cargando", "lista", "fallida", "desactivada", "vieja-lista", "vieja-cargando", "vieja-gpu-libre", "vieja-caida"])
def test_la_linea_del_servicio_resume_el_estado_de_la_voz(st, esperado):
    assert doc._resumen_voz(st) == esperado


def test_el_readme_del_doctor_dice_que_la_voz_es_carga_bajo_demanda():  # R9
    from pathlib import Path
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    comprobar = readme[readme.index("### Comprobar"):readme.index("## Uso")]
    assert "bajo demanda" in comprobar and "no es un fallo" in comprobar


@pytest.mark.usefixtures("_sin_audio")
def test_voz_ptts_no_instalado(monkeypatch):
    monkeypatch.setitem(sys.modules, "ptts", None)  # import ptts → ImportError
    r = _R()
    doc._doctor_voz(r, VOZ, {"tts_ready": True})
    assert r.lineas[0][:2] == ("bad", "ptts no instalado")


def test_voz_desactivada_en_config():
    r = _R()
    doc._doctor_voz(r, {"tts": {"enabled": False}}, {"tts_ready": True})
    assert r.lineas[0][:2] == ("warn", "desactivado")


# --- salida de audio (el resto de la sección, sin tocar hardware) ---------------------
def test_salida_audio_ok(monkeypatch):
    fake = types.ModuleType("sounddevice")
    fake.query_devices = lambda kind: {"name": "default"}
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    r = _R()
    doc._doctor_salida_audio(r)
    assert r.lineas == [("ok", "salida de audio: default", "")]


def test_salida_audio_no_disponible(monkeypatch):
    monkeypatch.setitem(sys.modules, "sounddevice", None)  # import → ImportError
    r = _R()
    doc._doctor_salida_audio(r)
    assert r.lineas[0][:2] == ("warn", "sin salida de audio")


# --- #20 (R8): el doctor comprueba según el modo; en dictar no evalúa nada de órdenes ----------
def _cfg(enabled: bool, backend: str = "auto", agent: str = "nyx-agent") -> dict:
    """La parte de la config que el doctor lee para el modo y las órdenes."""
    return {"orders": {"enabled": enabled, "backend": backend, "agent": agent, "pi_herdr": "/falso/pi-herdr"}}


@pytest.mark.parametrize("st, cfg, esperado", [
    # el status manda: es el modo del servicio, que cambia en caliente sin tocar el fichero
    ({"mode": "ordenes"}, _cfg(False), "ordenes"),
    ({"mode": "dictar"}, _cfg(True), "dictar"),
    # sin servicio, viva sin status, o servicio anterior a #16 (sin «mode»): el flag de la config (D2)
    (None, _cfg(True), "ordenes"),
    (None, _cfg(False), "dictar"),
    ({}, _cfg(True), "ordenes"),
    ({"stt_ready": True}, _cfg(False), "dictar"),
    # un «mode» que no es un modo no se inventa: config
    ({"mode": "unknown"}, _cfg(True), "ordenes"),
], ids=["status-ordenes", "status-dictar", "parado-ordenes", "parado-dictar", "viva-sin-status",
            "servicio-viejo", "mode-basura"])
def test_el_modo_es_el_del_status_y_sin_el_el_de_la_config(st, cfg, esperado):
    assert doc._modo_activo(st, cfg) == esperado


@pytest.mark.usefixtures("_sin_audio")
def test_en_dictar_figura_el_modo_y_no_hay_lineas_de_ordenes():
    r = _R()
    doc._doctor_modo(r, _cfg(False, backend="herdr"), {"mode": "dictar"})
    assert r.secciones == ["Modo"]
    assert r.lineas == [("ok", "dictar",
                         "solo dictado: las órdenes por voz están desactivadas (`nyx mode ordenes` las activa)")]
    texto = " ".join(r.secciones) + " ".join(f"{w} {d}" for _, w, d in r.lineas)
    assert not re.search(r"\bpi\b|herdr|nyx-agent", texto)  # ni backend, ni pi-herdr, ni el agente


@pytest.mark.usefixtures("_sin_audio")
@pytest.mark.parametrize("st", [None, {}], ids=["parado", "viva-sin-status"])
def test_en_dictar_con_el_servicio_parado_figura_el_modo_y_tampoco_lineas_de_ordenes(st):
    r = _R()
    doc._doctor_modo(r, _cfg(False), st)
    assert r.secciones == ["Modo"]
    assert r.lineas == [("ok", "dictar",
                         "solo dictado: las órdenes por voz están desactivadas (`nyx mode ordenes` las activa)")]


class _OrdenesFalsas:
    """Lo que `_doctor_orders` consulta, sin proceso ninguno: la elección de backend (que con
    herdr/auto puede ARRANCAR un herdr server), el server, pi-herdr y el estado del agente.
    Registra cada consulta: en dictar la lista tiene que quedar vacía (criterio 3)."""

    def __init__(self, backend="herdr", server_de_nyx=False, pi_herdr=True, agente=None):
        self.llamadas = []
        self.backend, self.server_de_nyx, self.pi_herdr, self.agente = backend, server_de_nyx, pi_herdr, agente

    def instalar(self, monkeypatch):
        import shutil
        import subprocess

        import nyx.orders as orders

        self.llamadas.clear()
        monkeypatch.setattr(orders, "choose_backend", self.choose_backend)
        monkeypatch.setattr(orders, "_ensure_herdr_server", self.ensure_herdr_server)
        monkeypatch.setattr(orders, "_SERVER_STARTED_BY_NYX", self.server_de_nyx)
        monkeypatch.setattr(orders, "_ext_file", lambda p: p if self.pi_herdr else None)
        monkeypatch.setattr(orders, "Orchestrator", self.orchestrator)
        real_which = shutil.which

        def which(name, *a, **k):  # las demás búsquedas (ffmpeg, wl-copy…) son inocuas: pasan
            if name in ("pi", "herdr"):
                self.llamadas.append(f"which({name})")
            return real_which(name, *a, **k)

        monkeypatch.setattr(shutil, "which", which)
        monkeypatch.setattr(subprocess, "Popen", self.popen)
        return self

    def choose_backend(self, oc):
        self.llamadas.append("choose_backend")
        return self.backend, ""

    def ensure_herdr_server(self, timeout=8.0):
        self.llamadas.append("_ensure_herdr_server")
        return True, ""

    def orchestrator(self, oc):
        self.llamadas.append("Orchestrator")
        return types.SimpleNamespace(status=lambda: self.agente)

    def popen(self, *a, **k):
        self.llamadas.append("Popen")
        raise AssertionError(f"doctor lanzó un proceso: {a}")


@pytest.mark.usefixtures("_sin_audio")
@pytest.mark.parametrize("st", [{"mode": "dictar"}, None], ids=["servicio", "parado"])
@pytest.mark.parametrize("backend", ["herdr", "auto"])
def test_en_dictar_no_se_evalua_ningun_backend(monkeypatch, st, backend):
    # con herdr/auto, choose_backend arranca un herdr server como efecto colateral: en dictar no
    # debe llegarse a ese código. Los fakes fallan si alguien los llama.
    f = _OrdenesFalsas(backend=backend).instalar(monkeypatch)
    r = _R()
    doc._doctor_modo(r, _cfg(False, backend=backend), st)
    assert r.lineas == [("ok", "dictar",
                         "solo dictado: las órdenes por voz están desactivadas (`nyx mode ordenes` las activa)")]
    assert f.llamadas == []


@pytest.mark.usefixtures("_sin_audio")
@pytest.mark.parametrize("falso, esperadas", [
    (_OrdenesFalsas(backend="herdr", server_de_nyx=True, agente="en su workspace"), [
        ("ok", "herdr + pi", "en su propio workspace; vigila a tus agentes con pi-herdr"),
        ("ok", "herdr server arrancado por nyx", "estará en marcha aunque cierres todas las terminales"),
        ("ok", f"pi-herdr: {Path('/falso/pi-herdr')}", ""),  # el doctor imprime un Path: barras nativas (CI de Windows)
        ("ok", "nyx-agent en marcha (en su workspace)", "dile «Nyx-agent, …»"),
    ]),
    (_OrdenesFalsas(backend="herdr", pi_herdr=False), [
        ("ok", "herdr + pi", "en su propio workspace; vigila a tus agentes con pi-herdr"),
        ("warn", "pi-herdr no encontrado: sin avisos de agentes", "pi install github:kcurtet/pi-herdr"),
        ("warn", "nyx-agent no está en marcha", "el servicio la arranca solo; o: nyx agent"),
    ]),
    (_OrdenesFalsas(backend="efimero"), [("ok", "pi efímero", "arranca con cada orden; memoria en el fichero de sesión")]),
    (_OrdenesFalsas(backend="pi"), [
        ("ok", "pi en segundo plano (sin herdr)", "funciona igual, pero sin paneles ni avisos de tus agentes de herdr"),
    ]),
], ids=["herdr-completa", "herdr-avisos", "efimero", "pi"])
def test_en_ordenes_la_seccion_de_ordenes_es_la_de_hoy_y_figura_el_modo(monkeypatch, falso, esperadas):
    f = falso.instalar(monkeypatch)
    r = _R()
    doc._doctor_modo(r, _cfg(True, backend=falso.backend), {"mode": "ordenes"})
    assert r.secciones == ["Modo", "Nyx-agent (órdenes por voz)"]
    assert r.lineas == [("ok", "ordenes",
                         "con órdenes por voz: lo que empiece por la palabra de activación va al agente "
                         "(`nyx mode dictar` vuelve a solo dictado)")] + esperadas
    assert f.llamadas[0] == "choose_backend"  # aquí sí: la sección es la de hoy, evaluada como hoy


# --- `nyx doctor` entero, con el mundo fingido: el cableado del status y la config -----------
def _mundo_falso(monkeypatch, st, cfg):
    """Todo lo que `doctor()` toca fuera del status, fingido: config y migración (ni ~/.config ni
    ~/.local reales), GPU (ctranslate2), audio (sounddevice), teclado (evdev, xkb), red (httpx →
    Ollama) y reloj. `st`: el status que publica el servicio; None = parado."""
    import nyx.migrate
    import nyx.ui

    _reloj_falso(monkeypatch)
    monkeypatch.setattr(nyx.migrate, "run", lambda: [])
    monkeypatch.setattr(doc.config, "load", lambda: cfg)
    monkeypatch.setattr(doc.config, "ensure_config", lambda: "config.toml (falso)")
    monkeypatch.setattr(hotkey, "is_running", lambda: st is not None)
    monkeypatch.setattr(hotkey, "send_command", lambda cmd: json.dumps(st))
    monkeypatch.setattr(hotkey, "xkb_options", lambda: [])
    monkeypatch.setattr(nyx.ui, "available", lambda: ["none"])
    sin_red = lambda *a, **k: (_ for _ in ()).throw(OSError("sin red"))  # noqa: E731
    for nombre, modulo in {"ctranslate2": types.SimpleNamespace(get_cuda_device_count=lambda: 0),
                           "sounddevice": types.SimpleNamespace(query_devices=lambda kind: {"name": "falso"}),
                           "evdev": types.SimpleNamespace(list_devices=lambda: []),
                           "httpx": types.SimpleNamespace(get=sin_red)}.items():
        monkeypatch.setitem(sys.modules, nombre, modulo)


def _cfg_entera(enabled: bool) -> dict:
    return {"hotkey": {"key": "KEY_RIGHTCTRL"}, "tts": {"enabled": True, "voice": "Nerea", "key": "ctrl+0"},
            "notes": {"enabled": False}, "tray": {"enabled": False}, "llm": {"enabled": False},
            "vision": {"url": "http://127.0.0.1:11434", "model": "falso"}, "orders": _cfg(enabled)["orders"]}


@pytest.mark.usefixtures("_sin_audio")
@pytest.mark.parametrize("st, cfg, modo, en_marcha", [
    ({"mode": "dictar", "tts_state": "no_pedida"}, _cfg_entera(False), "dictar", True),
    (None, _cfg_entera(False), "dictar", False),  # parado: el modo sale del flag de la config
    ({"mode": "ordenes", "tts_state": "no_pedida"}, _cfg_entera(False), "ordenes", True),  # el status manda
], ids=["dictar-servicio", "dictar-parado", "ordenes-servicio"])
def test_doctor_entero_comprueba_segun_el_modo(monkeypatch, capsys, st, cfg, modo, en_marcha):
    f = _OrdenesFalsas(backend="herdr", server_de_nyx=True, agente="en su workspace").instalar(monkeypatch)
    _mundo_falso(monkeypatch, st, cfg)
    doc.doctor()
    out = capsys.readouterr().out
    assert ("! no está en marcha" in out) is not en_marcha
    assert f"\nModo\n  ✔ {modo} — " in out
    assert f"  log:    {doc.config.LOG_PATH}" in out  # #32: la ruta del log sigue ahí (journal y fichero)
    resto = out[out.index("\nModo\n"):]
    if modo == "dictar":
        assert not re.search(r"\bpi\b|herdr|nyx-agent", resto)  # ni una línea de órdenes hasta el final
        assert f.llamadas == []
    else:
        assert "✔ herdr + pi — en su propio workspace" in resto and "nyx-agent en marcha (en su workspace)" in resto
        assert f.llamadas[:2] == ["choose_backend", "Orchestrator"]



def test_el_readme_del_doctor_dice_que_comprueba_segun_el_modo():  # R8/R9
    from pathlib import Path
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    comprobar = readme[readme.index("### Comprobar"):readme.index("## Uso")]
    assert "modo" in comprobar and "dictar" in comprobar and "no comprueba" in comprobar


# --- la línea del log: ruta, tamaño, nivel y si guarda transcripciones (spec 031, M5, #35) -----------
@pytest.mark.usefixtures("_sin_audio")
@pytest.mark.parametrize("tamanho, dice, transcripts, guarda", [
    (3 * 1024 + 512, "3.5 KiB", False, "no"),
    (2 * 1024 * 1024 + 600 * 1024, "2.6 MiB", True, "sí"),
    (None, "0 KiB", False, "no"),  # sin fichero de log todavía
], ids=["kib", "mib", "sin-fichero"])
def test_la_linea_del_log_dice_ruta_tamano_nivel_y_transcripciones(monkeypatch, capsys, tmp_path, tamanho, dice, transcripts, guarda):
    """Lo que decide la clave efectiva ([log] transcripts), no lo que ponga el fichero: el doctor lo
    lee del global que fija load(). Sin servicio (parado) para no tocar el canal real."""
    log = tmp_path / "estado" / "nyx.log"
    if tamanho is not None:
        log.parent.mkdir(parents=True)
        log.write_bytes(b"x" * tamanho)
    monkeypatch.setattr(doc.config, "LOG_PATH", log)
    monkeypatch.setattr(doc.config, "LOG_LEVEL", "debug")
    monkeypatch.setattr(doc.config, "LOG_TRANSCRIPTS", transcripts)
    _OrdenesFalsas(backend="herdr", server_de_nyx=False, agente=None).instalar(monkeypatch)
    _mundo_falso(monkeypatch, None, _cfg_entera(False))

    doc.doctor()

    assert f"\n  log:    {log} · {dice} · nivel debug · transcripciones: {guarda}\n" in capsys.readouterr().out


def test_el_mebi_del_tamano_es_el_umbral_de_rotacion(monkeypatch, tmp_path):
    """M5 (ronda de arreglo): el doctor medía en MiB desde 1 << 20 a pelo; el umbral es
    config.LOG_MAX_BYTES, el mismo que rota el servicio."""
    log = tmp_path / "nyx.log"
    log.write_bytes(b"x" * (1536 * 1024))
    monkeypatch.setattr(doc.config, "LOG_PATH", log)
    assert doc._tamano_log() == "1.5 MiB"
    monkeypatch.setattr(doc.config, "LOG_MAX_BYTES", 2 * 1024 * 1024)
    assert doc._tamano_log() == "1536 KiB"
