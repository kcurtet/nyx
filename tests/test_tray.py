"""«Parar nyx» del tray y el aviso cuando falla el canal de control: timeout (nyx vivo
pero ocupado) se distingue de conexión rechazada (no está en marcha).
Mockea which+Popen+notify: nunca ejecuta systemctl ni notify-send reales.

#19 (spec #10): el menú se consulta como lo pinta pystray — a través de dobles ligeros de
`Menu`/`MenuItem` con sus mismas propiedades dinámicas (texto, marcado, habilitado, visible,
acción) — porque pystray elige backend y abre el display AL IMPORTARSE: sin DISPLAY (el CI)
no se puede importar. Con el canal de control (status y «mode») y las notificaciones falsos."""
import inspect
import json
import socket
import sys
from pathlib import Path
from types import ModuleType

import pytest

import nyx.tray as tray
from nyx import config


def _avisos(monkeypatch):
    """Registra las notificaciones del tray (notify mockeado, nada por pantalla)."""
    hechos = []
    monkeypatch.setattr(tray, "notify", lambda title, body="": hechos.append((title, body)))
    return hechos


def _mock(monkeypatch, systemctl="/usr/bin/systemctl"):
    """Registra la secuencia de efectos de stop_service (aviso, margen, stop)."""
    hechos = []
    monkeypatch.setattr(tray, "notify", lambda title, body="": hechos.append(("notify", title, body)))
    monkeypatch.setattr(tray.shutil, "which", lambda b: systemctl)
    monkeypatch.setattr(tray.time, "sleep", lambda s: hechos.append(("sleep", s)))
    monkeypatch.setattr(tray.subprocess, "Popen", lambda *a, **k: hechos.append(("stop", a)))
    return hechos


def test_stop_service_avisa_antes_de_parar(monkeypatch):
    # el aviso sale ANTES: el kill del cgroup se comería una notificación posterior
    hechos = _mock(monkeypatch)
    tray.stop_service()
    assert hechos[0][0] == "notify"
    assert "systemctl --user start nyx" in hechos[0][2]  # cómo re-arrancar


def test_stop_service_da_margen_al_aviso_y_para_al_final(monkeypatch):
    hechos = _mock(monkeypatch)
    tray.stop_service()
    assert ("sleep", 0.3) in hechos  # margen para que el aviso llegue a pantalla
    assert hechos[-1] == ("stop", (["systemctl", "--user", "stop", "nyx"],))


def test_stop_service_sin_systemctl_no_hace_nada(monkeypatch):
    hechos = []
    monkeypatch.setattr(tray, "notify", lambda title, body="": hechos.append(title))
    monkeypatch.setattr(tray.shutil, "which", lambda b: None)
    monkeypatch.setattr(tray.subprocess, "Popen", lambda *a, **k: hechos.append(a))
    tray.stop_service()
    assert hechos == []


# --- #5: timeout del canal de control ≠ servicio caído --------------------------
def test_aviso_de_fallo_timeout_no_dice_caido(monkeypatch):
    # «gpu» pierde la carrera del gate y espera una inferencia larga: nyx sigue en marcha
    hechos = _avisos(monkeypatch)
    tray._aviso_de_fallo(socket.timeout("timed out"))  # alias de TimeoutError desde 3.10
    assert hechos == [("nyx no responde", "está ocupado con una operación larga — reintenta en un momento")]


def test_aviso_de_fallo_conexion_rechazada(monkeypatch):
    hechos = _avisos(monkeypatch)
    tray._aviso_de_fallo(ConnectionRefusedError())
    assert hechos == [("nyx no está en marcha", "")]


# --- #19: el menú del icono, consultado como lo pinta pystray -----------------------
class _Item:
    """Doble ligero de pystray.MenuItem (mismo constructor): texto, marcado, habilitado y visible
    son valores o funciones del propio ítem, resueltos al leerlos como hace pystray; `checked` no
    callable = no marcable (None). Valida al construir lo que pystray valida (_assert_action y
    _assert_callable, mismos errores) y adapta las acciones de 0 y 1 argumento igual que él: sin
    test de main() ni pystray en el CI, este doble es la única barrera frente a un crash de
    arranque del tray real."""

    def __init__(self, text, action, checked=None, radio=False, default=False, visible=True, enabled=True):
        self._text, self._action = text or "", self._assert_action(action)
        self._checked = self._assert_callable(checked, lambda _item: None)
        self._visible, self._enabled = visible, enabled

    @staticmethod
    def _assert_action(action):
        """pystray._base.MenuItem._assert_action: None → nada; sin __code__ (un Menú) → tal cual;
        0 o 1 argumento → envoltorio que la llama sin él / con el icono; 2 → tal cual; más → ValueError."""
        if action is None:
            return lambda *_: None
        if not hasattr(action, "__code__"):
            return action
        n = action.__code__.co_argcount - (1 if inspect.ismethod(action) else 0)
        if n == 0:
            return lambda *_: action()
        if n == 1:
            return lambda icon, *_: action(icon)
        if n == 2:
            return action
        raise ValueError(action)

    @staticmethod
    def _assert_callable(value, default):
        """pystray._base.MenuItem._assert_callable: None → el valor por defecto; callable → tal cual;
        el resto → ValueError."""
        if value is None:
            return default
        if callable(value):
            return value
        raise ValueError(value)

    def _r(self, v):
        return v(self) if callable(v) else v

    @property
    def text(self):
        return self._r(self._text)

    @property
    def checked(self):
        return self._checked(self)  # no marcable: el valor por defecto de _assert_callable da None

    @property
    def enabled(self):
        return self._r(self._enabled)

    @property
    def visible(self):
        propio = self._r(self._visible)
        return propio and self._action.visible if isinstance(self._action, _Menu) else propio

    @property
    def submenu(self):
        return self._action if isinstance(self._action, _Menu) else None

    def __call__(self, icon):
        if isinstance(self._action, _Menu):
            return None
        return self._action(icon, self)


class _Menu:
    """Doble ligero de pystray.Menu: itera los ítems visibles sin separadores consecutivos ni en
    cabeza o cola (pystray._base.Menu._visible_items)."""

    SEPARATOR = _Item("- - - -", None)

    def __init__(self, *items):
        self.items = tuple(items)

    @property
    def visible(self):
        return bool(list(self))

    def __iter__(self):
        visibles = [i for i in self.items if i.visible]
        limpios = [i for n, i in enumerate(visibles)
                   if i is not self.SEPARATOR or (n and visibles[n - 1] is not self.SEPARATOR)]
        while limpios and limpios[0] is self.SEPARATOR:
            limpios.pop(0)
        while limpios and limpios[-1] is self.SEPARATOR:
            limpios.pop()
        return iter(limpios)


@pytest.fixture(autouse=True)
def _pystray_falso(monkeypatch):
    """pystray se importa DENTRO de Tray.menu(); este módulo de sys.modules lo sustituye antes."""
    mod = ModuleType("pystray")
    mod.Menu, mod.MenuItem = _Menu, _Item
    monkeypatch.setitem(sys.modules, "pystray", mod)


class Icono:
    """El icono falso: registra el último color pintado y cuántas veces se recompuso el menú."""

    def __init__(self):
        self.icon = None
        self.title = None
        self.menus = 0
        self.stopped = False

    def update_menu(self):
        self.menus += 1

    def stop(self):
        self.stopped = True


class Sonda:
    """Canal de sondeo falso: `status` (valor o callable) es lo que responde fetch_status() y el
    icono registra lo que el tray pinta. icon_image → el nombre del estado (el «color»)."""

    def __init__(self, monkeypatch):
        self.status = None
        self.icono = Icono()
        self.avisos = _avisos(monkeypatch)
        monkeypatch.setattr(tray, "fetch_status", lambda: self.status() if callable(self.status) else self.status)
        monkeypatch.setattr(tray, "icon_image", lambda state, size=64: state)

    def sondear(self, t):
        t.step(self.icono)


def _status(modo, **mas):
    """Un status como el que publica app.status() en `modo`; `mas` pisa campos."""
    st = {"version": "0.4.0", "stt_ready": True, "stt_device": "cuda", "tts_ready": True, "tts_loading": False,
          "recording": False, "busy": False, "gpu_free": False, "speaking": False,
          "dictation_key": "KEY_RIGHTCTRL", "read_key": "ctrl+;", "mode": modo, "orders": None,
          "nyx": None, "session": None}
    st.update(mas)
    return st


def _agente(backend="efimero"):
    return {"backend": backend, "state": "idle", "reason": None}


def _menu(t):
    """Los items visibles del menú como (texto, marcado, habilitado, submenú)."""
    def ver(m):
        return [(i.text, i.checked, i.enabled, ver(i.submenu) if i.submenu else None) for i in m]
    return ver(t.menu())


def _pintado(monkeypatch, status):
    """Un Tray con el menú ya pintado a partir de `status` (un sondeo)."""
    sonda = Sonda(monkeypatch)
    sonda.status = status
    t = tray.Tray()
    sonda.sondear(t)
    return t, sonda


def test_el_resto_del_menu_es_identico_en_dictar_y_ordenes(monkeypatch):  # criterio 3
    vistos = []
    for modo, extra in ((config.DICTAR, {}), (config.ORDENES, {"nyx": _agente("herdr")})):
        t, _ = _pintado(monkeypatch, _status(modo, **extra))
        vistos.append([x for x in _menu(t) if not x[0].startswith("Nyx") and x[0] != ENTRADA])  # criterios 1 y 2
    assert vistos[0] == vistos[1]
    textos = [x[0] for x in vistos[0]]
    assert textos[:4] == ["nyx · lista (cuda)", "- - - -", "Dictar (Ctrl derecho)", "Leer selección (ctrl+;)"]
    assert textos[-4:] == ["Configuración", "Ver log", "Reiniciar nyx", "Parar nyx"]  # la lista no es vacua


def test_step_recompone_al_cambiar_el_color_o_la_sesion_y_no_si_no_cambia(monkeypatch):
    sonda = Sonda(monkeypatch)
    t = tray.Tray()
    sonda.status = _status(config.DICTAR, recording=True)
    sonda.sondear(t)
    assert (sonda.icono.icon, sonda.icono.menus) == ("recording", 1)  # down → recording
    sonda.sondear(t)
    assert sonda.icono.menus == 1  # mismo color y misma sesión: no se recompone
    # de la tecla de dictado a una sesión: mismo color, pero aparece «Parar sesión y abrir»
    sonda.status = _status(config.DICTAR, session={"path": "/tmp/s.md", "elapsed": 3, "kind": "mic"})
    sonda.sondear(t)
    assert (sonda.icono.icon, sonda.icono.menus) == ("recording", 2)


def test_run_sondea_hasta_que_el_servicio_desaparece_y_entonces_se_cierra(monkeypatch):
    reloj = iter(range(0, 1000, 10))  # cada lectura del reloj avanza 10 s
    monkeypatch.setattr(tray.time, "monotonic", lambda: next(reloj))
    monkeypatch.setattr(tray.time, "sleep", lambda s: None)
    respuestas = iter([_status(config.DICTAR), None])  # y luego siempre None (sin servicio)
    sonda = Sonda(monkeypatch)
    sonda.status = lambda: next(respuestas, None)
    tray.Tray().run(sonda.icono)
    assert sonda.icono.stopped and sonda.icono.menus == 1 and sonda.icono.icon == "idle"


ENTRADA = "Órdenes por voz"  # D1: la entrada marcable del menú


def _conmutador(t):
    """La entrada «Órdenes por voz» como (texto, marcado, habilitado, submenú); None si no está."""
    return next((x for x in _menu(t) if x[0] == ENTRADA), None)


def _menu_nyx(t):
    """(etiqueta del padre, items) del submenú Nyx si es visible; ([], []) si no."""
    padre = next((x for x in _menu(t) if x[0].startswith("Nyx")), None)
    return (padre[0], padre[3]) if padre else ([], [])


def test_en_dictar_la_entrada_aparece_desmarcada_y_no_hay_menu_nyx(monkeypatch):  # criterio 1
    # aunque el status trajera el bloque nyx, la puerta es el modo (D3), no el estado del agente
    t, _ = _pintado(monkeypatch, _status(config.DICTAR, nyx=_agente("herdr")))
    assert _conmutador(t) == (ENTRADA, False, True, None)  # desmarcada; habilitada: el servicio responde
    assert _menu_nyx(t) == ([], [])
    textos = [x[0] for x in _menu(t)]
    assert not {"Reiniciar Nyx", "Ir a su panel", "Sesión nueva"} & set(textos)


@pytest.mark.parametrize("backend, extras, donde", [
    ("herdr", ["Ir a su panel"], "herdr"),
    ("efimero", ["Sesión nueva"], "segundo plano"),
    ("pi", [], "segundo plano"),
])
def test_en_ordenes_la_entrada_aparece_marcada_y_el_menu_nyx_como_hoy(monkeypatch, backend, extras, donde):  # c2
    t, _ = _pintado(monkeypatch, _status(config.ORDENES, nyx=_agente(backend)))
    assert _conmutador(t) == (ENTRADA, True, True, None)
    padre, items = _menu_nyx(t)
    assert padre == f"Nyx · lista ({donde})"  # el estado del agente, como hoy
    assert [x[0] for x in items] == ["Reiniciar Nyx", *extras] and all(x[2] for x in items)


def test_el_menu_se_recompone_al_cambiar_el_mode_del_status_sin_que_cambie_el_color(monkeypatch):  # c4
    sonda = Sonda(monkeypatch)
    t = tray.Tray()
    sonda.status = _status(config.DICTAR)
    sonda.sondear(t)
    sonda.sondear(t)
    assert sonda.icono.menus == 1  # solo al pintarse (down → idle)
    # el servicio pasa a órdenes por CLI: en el siguiente sondeo el menú se recompone, mismo color
    sonda.status = _status(config.ORDENES, nyx=_agente())
    sonda.sondear(t)
    assert (sonda.icono.menus, sonda.icono.icon) == (2, "idle")
    assert _conmutador(t) == (ENTRADA, True, True, None) and _menu_nyx(t)[1]
    sonda.sondear(t)
    assert sonda.icono.menus == 2  # nada cambió: no se recompone
    # y al revés (órdenes → dictar) desaparece el menú Nyx y la entrada queda desmarcada
    sonda.status = _status(config.DICTAR)
    sonda.sondear(t)
    assert (sonda.icono.menus, sonda.icono.icon) == (3, "idle")
    assert _conmutador(t) == (ENTRADA, False, True, None) and _menu_nyx(t) == ([], [])


# --- #19: la acción de la entrada — canal de control falso (contrato de #16) ---------------
class Servicio:
    """El canal de control falso: registra los comandos y, con «mode», hace lo que el servicio
    (contrato de #16): persiste el flag, aplica el cambio y su status ya dice el modo nuevo;
    responde {ok, mode, changed}. `respuesta` (dict, str o excepción) fuerza la de «mode»."""

    def __init__(self, modo):
        self.modo = modo
        self.enabled = config.MODOS[modo]  # [orders] enabled en la config del servicio
        self.comandos = []
        self.respuesta = None

    def status(self):
        nyx = _agente() if self.modo == config.ORDENES else None
        return _status(self.modo, nyx=nyx, orders="pi" if nyx else None)

    def send_command(self, cmd, payload="", timeout=5):
        self.comandos.append((cmd, payload, timeout))
        if cmd != "mode":
            return "ok"
        if isinstance(self.respuesta, Exception):
            raise self.respuesta
        if self.respuesta is not None:
            return self.respuesta if isinstance(self.respuesta, str) else json.dumps(self.respuesta)
        req = json.loads(payload)
        de, self.modo = self.modo, req["mode"]
        self.enabled = config.MODOS[self.modo]
        return json.dumps({"ok": True, "mode": self.modo, "changed": de != self.modo})


def _con_servicio(monkeypatch, modo):
    """(tray, servicio, sonda) con el menú pintado en `modo` y el canal de control falso."""
    sonda = Sonda(monkeypatch)
    servicio = Servicio(modo)
    sonda.status = servicio.status
    monkeypatch.setattr(tray, "send_command", servicio.send_command)
    t = tray.Tray()
    sonda.sondear(t)
    return t, servicio, sonda


def _item(t, texto):
    return next(i for i in t.menu() if i.text == texto)


def test_pulsar_ordenes_por_voz_desde_dictar_manda_el_comando_del_contrato_y_el_menu_queda_marcado(monkeypatch):  # c5
    t, servicio, sonda = _con_servicio(monkeypatch, config.DICTAR)
    _item(t, ENTRADA)(sonda.icono)  # como pystray: action(icon, item)
    assert servicio.comandos == [("mode", json.dumps({"mode": config.ORDENES, "source": config.ORIGEN_TRAY}), 30)]
    assert servicio.enabled is True  # el servicio persistió enabled = true (aquí no se escribe nada)…
    assert servicio.status()["mode"] == config.ORDENES  # …y aplicó en caliente: el status expone ordenes
    assert _conmutador(t) == (ENTRADA, True, True, None) and _menu_nyx(t)[1]  # sin esperar al próximo sondeo
    assert sonda.avisos == []


def test_el_cambio_desde_el_menu_lleva_origen_tray_en_el_payload_en_ambos_sentidos(monkeypatch):  # c8 (R10)
    # la línea del log la escribe el servicio con el origen que recibe (#16 lo verifica con «tray»)
    for inicial, pedido in ((config.DICTAR, config.ORDENES), (config.ORDENES, config.DICTAR)):
        t, servicio, sonda = _con_servicio(monkeypatch, inicial)
        _item(t, ENTRADA)(sonda.icono)
        [(cmd, payload, _)] = servicio.comandos
        assert cmd == "mode" and json.loads(payload) == {"mode": pedido, "source": config.ORIGEN_TRAY}


def test_sin_servicio_la_entrada_aparece_deshabilitada_y_pulsarla_no_cambia_nada(monkeypatch):  # c7
    t, servicio, sonda = _con_servicio(monkeypatch, config.DICTAR)
    sonda.status = None  # el servicio se paró, o no responde (fetch_status → None)
    sonda.sondear(t)
    assert _conmutador(t) == (ENTRADA, False, False, None)  # deshabilitada
    _item(t, ENTRADA)(sonda.icono)
    assert servicio.comandos == [] and servicio.modo == config.DICTAR  # pulsarla no cambia nada
    assert sonda.avisos == [] and _conmutador(t) == (ENTRADA, False, False, None)


@pytest.mark.parametrize("fallo", [ConnectionRefusedError(), TimeoutError("timed out")])
def test_fetch_status_sin_servicio_o_sin_responder_es_none(monkeypatch, fallo):
    def send_command(cmd, payload="", timeout=5):
        raise fallo
    monkeypatch.setattr(tray, "send_command", send_command)
    assert tray.fetch_status() is None
    monkeypatch.setattr(tray, "send_command", lambda cmd, payload="", timeout=5: "nada de JSON")
    assert tray.fetch_status() is None  # un servicio de otra versión


def test_dos_pulsaciones_seguidas_desde_ordenes_dejan_el_modo_inicial_y_todo_consistente(monkeypatch):  # c6 (11)
    t, servicio, sonda = _con_servicio(monkeypatch, config.ORDENES)
    _item(t, ENTRADA)(sonda.icono)
    _item(t, ENTRADA)(sonda.icono)  # la segunda, enseguida: el menú ya dice lo que el servicio dice
    assert [json.loads(p)["mode"] for _, p, _ in servicio.comandos] == [config.DICTAR, config.ORDENES]
    assert servicio.modo == config.ORDENES and servicio.enabled is True  # modo final = inicial; config: true
    assert servicio.status()["mode"] == config.ORDENES  # el status
    assert _conmutador(t) == (ENTRADA, True, True, None) and _menu_nyx(t)[1]  # y el menú
    assert sonda.avisos == []


@pytest.mark.parametrize("respuesta, aviso", [
    ({"ok": False, "persisted": False, "error": "TOML roto"},
     ("Órdenes por voz: no se ha cambiado nada", "TOML roto")),
    # la config sí se guardó: no se puede decir «no se ha cambiado nada»
    ({"ok": False, "persisted": True, "error": "herdr no arranca"},
     ("Órdenes por voz: guardado en la config, pero no aplicado", "herdr no arranca — reinicia nyx para aplicarlo")),
    # fuera del contrato (I2): no se sabe qué pasó → no se afirma «no se ha cambiado nada"
    ("unknown", ("Órdenes por voz: cambio sin confirmar",
                  "nyx no confirma el cambio (respuesta: «unknown»); el modo real, en el menú o con nyx mode")),
    ("", ("Órdenes por voz: cambio sin confirmar",
           "nyx no confirma el cambio (respuesta: «sin respuesta»); el modo real, en el menú o con nyx mode")),
], ids=["no-persistido", "persistido-no-aplicado", "servicio-viejo", "vacío"])
def test_si_el_servicio_no_hace_el_cambio_el_tray_avisa_con_la_verdad(monkeypatch, respuesta, aviso):
    t, servicio, sonda = _con_servicio(monkeypatch, config.DICTAR)
    servicio.respuesta = respuesta
    _item(t, ENTRADA)(sonda.icono)
    assert [c for c in servicio.comandos if c[0] == "mode"]  # el comando salió…
    assert sonda.avisos == [aviso]  # …y el aviso dice lo que pasó de verdad
    assert _conmutador(t) == (ENTRADA, False, True, None)  # nada cambió en el servicio: el menú sigue en dictar


@pytest.mark.parametrize("fallo, aviso", [
    # el handler puede tardar (herdr) más que el timeout: vivo pero ocupado
    (TimeoutError("timed out"), ("nyx no responde", "está ocupado con una operación larga — reintenta en un momento")),
    (ConnectionRefusedError(), ("nyx no está en marcha", "")),
], ids=["ocupado", "parado"])
def test_si_el_canal_falla_al_cambiar_el_modo_avisa_como_el_resto_de_comandos(monkeypatch, fallo, aviso):
    t, servicio, sonda = _con_servicio(monkeypatch, config.DICTAR)
    servicio.respuesta = fallo
    _item(t, ENTRADA)(sonda.icono)
    assert len(servicio.comandos) == 1 and sonda.avisos == [aviso]


# --- #19 (R9): el README -----------------------------------------------------------------
RAIZ = Path(__file__).resolve().parents[1]  # como test_modo: portable (en Windows __file__ lleva «\»)


def _seccion(desde: str, hasta: str) -> str:
    readme = (RAIZ / "README.md").read_text(encoding="utf-8")
    return readme[readme.index(desde):readme.index(hasta)]


def test_el_readme_explica_el_conmutador_del_icono_y_que_el_menu_nyx_solo_sale_en_ordenes():
    bandeja = _seccion("## Icono en la bandeja", "## Nyx: órdenes por voz")
    assert "Órdenes por voz" in bandeja and "nyx mode" in bandeja  # el conmutador, y su equivalente CLI
    assert "solo" in bandeja and "órdenes" in bandeja and "Nyx" in bandeja  # el menú Nyx, solo en órdenes


def test_el_readme_dice_que_las_ordenes_tambien_se_activan_desde_el_icono_de_bandeja():
    ordenes = _seccion("## Nyx: órdenes por voz", "## Comandos de voz")
    assert "icono de bandeja" in ordenes and "Órdenes por voz" in ordenes


# --- #19: contrato con #17 — el menú Nyx se pinta por el `mode` del status, nunca por `nyx` ----
def test_en_dictar_con_nyx_en_el_status_como_queda_tras_una_orden_el_menu_nyx_sigue_oculto(monkeypatch):
    # #17 (M7): en dictar, tras el primer `nyx order` el status expone nyx (backend y estado)
    t, _ = _pintado(monkeypatch, _status(config.DICTAR, nyx=_agente("efimero") | {"state": "working"}))
    assert _conmutador(t) == (ENTRADA, False, True, None)  # desmarcada
    assert _menu_nyx(t) == ([], [])  # y sin menú Nyx, aunque haya orquestadora viva


def test_en_ordenes_el_menu_nyx_se_pinta_por_el_mode_aunque_el_status_no_traiga_nyx(monkeypatch):
    t, _ = _pintado(monkeypatch, _status(config.ORDENES, nyx=None))
    padre, items = _menu_nyx(t)
    assert padre == "Nyx" and [x[0] for x in items] == ["Reiniciar Nyx"]  # visible por el modo; sin panel ni sesión


# --- #19 (I3): el doble valida al construir lo que pystray valida ----------------------------
def test_el_doble_rechaza_al_construir_el_menu_una_accion_de_mas_de_dos_argumentos(monkeypatch):
    # sin test de main() ni pystray importable en el CI, el doble es la única barrera frente a un
    # crash de arranque del tray real (pystray._assert_action: ValueError con más de 2 argumentos)
    t, _ = _pintado(monkeypatch, _status(config.DICTAR))
    monkeypatch.setattr(tray.Tray, "toggle_mode", lambda self, icon, item, extra: None)
    with pytest.raises(ValueError):
        t.menu()


def test_el_doble_rechaza_un_checked_que_no_es_callable(monkeypatch):
    t, _ = _pintado(monkeypatch, _status(config.DICTAR))
    monkeypatch.setattr(tray.Tray, "en_ordenes", True)  # pystray._assert_callable: ValueError
    with pytest.raises(ValueError):
        t.menu()


def _accion(n):
    """Una acción de `n` argumentos posicionales que registra con cuántos la llamaron."""
    llamadas = []
    if n == 0:
        return lambda: llamadas.append(()), llamadas
    if n == 1:
        return lambda icon: llamadas.append((icon,)), llamadas
    if n == 2:
        return lambda icon, item: llamadas.append((icon, item)), llamadas
    return lambda *_: llamadas.append(()), llamadas  # solo *args: co_argcount 0 → pystray la llama sin argumentos


@pytest.mark.parametrize("n, con_que", [
    (0, lambda item: ()),
    (1, lambda item: ("icono",)),
    (2, lambda item: ("icono", item)),
    ("*args", lambda item: ()),
], ids=["0-args", "1-arg", "2-args", "solo-*args"])
def test_el_doble_adapta_las_acciones_como_pystray(n, con_que):
    accion, llamadas = _accion(n)
    item = _Item("x", accion)
    item("icono")
    assert llamadas == [con_que(item)]
