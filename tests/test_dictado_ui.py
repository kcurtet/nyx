"""La píldora con dictado en vivo (spec #41, M4, M13, R4): `live_text(texto)` muestra la cola del texto
acumulado con el punto rojo y el vúmeter de siempre, sin cronómetro. El recorte vive en helpers puros de
`nyx/ui/base.py` (probados sin display); los widgets reales de GTK corren con gi y, donde no lo hay (el CI de
Linux), con un gi fingido que basta para lo que ejercitan (la elisión de la etiqueta); Tk solo con display."""
from __future__ import annotations

import sys
import types

import pytest

import nyx.ui
from nyx import config
from nyx.ui.base import BARS, HeadlessUI, PillModel, cola, cola_px


# ---------------------------------------------------------------- el helper puro: la cola del texto
@pytest.mark.parametrize("texto, ancho, esperado", [
    ("hola", 48, "hola"),  # cabe: tal cual
    ("a" * 48, 48, "a" * 48),  # justo: sin «…»
    ("a" * 120, 48, "…" + "a" * 47),  # no cabe: «…» al principio y los últimos 47 (criterio 7)
    ("abcde", 3, "…de"),  # recorte corto: el final manda
    ("abc", 1, "…"),  # ancho 1: solo la marca
    ("", 48, ""),
], ids=["cabe", "justo", "120-caracteres", "ancho-3", "ancho-1", "vacío"])
def test_cola_deja_el_final_y_marca_el_principio_cuando_no_cabe(texto, ancho, esperado):
    assert cola(texto, ancho) == esperado


def test_cola_px_recorta_por_el_principio_hasta_caber_en_px():
    mide = lambda s: 10 * len(s)  # noqa: E731  (un px por carácter, como mediría una fuente monoespaciada)
    assert cola_px("hola", mide, 100) == "hola"  # cabe: tal cual, sin marca
    assert cola_px("a" * 120, mide, 210) == "…" + "a" * 20  # 21 caracteres × 10 px = 210: los últimos 20 y «…»
    assert cola_px("…" + "b" * 60, mide, 55) == "…" + "b" * 4  # un texto ya marcado no acumula dos «…»
    assert mide(cola_px("a" * 120, mide, 205)) <= 205


# ---------------------------------------------------------------- PillModel: el estado que mandan pintar
def _nivel():
    return 0.5


def test_live_text_deja_el_cronometro_y_muestra_el_texto_con_el_punto_rojo_y_el_vumetro():
    m = PillModel()
    m.recording(_nivel)
    assert m.timer and m.text == "0:00" and m.cola is False
    m.live_text("hola que tal")
    assert m.text == "hola que tal" and m.timer is False and m.cola is True
    assert m.dot == "rec" and m.level_source is _nivel and m.show_meter  # punto rojo y vúmetro como hoy
    assert m.visible and m.animating and m.muted is False  # el texto se lee: no va atenuado como el cronómetro


def test_con_live_text_el_tick_solo_mueve_el_vumetro_y_nunca_toca_el_texto():
    m = PillModel()
    m.recording(_nivel)
    m.live_text("hola")
    niveles = list(m.levels)
    for _ in range(5):
        m.tick()
    assert m.text == "hola"  # sin cronómetro: el texto es lo dictado
    assert list(m.levels)[-5:] == [_nivel() ** 0.6] * 5 and list(m.levels)[:-5] == niveles[5:]  # el vúmetro siguió vivo


def test_las_transiciones_de_hoy_vuelven_al_cronometro_o_al_texto_plano_sin_cola():
    m = PillModel()
    m.recording(_nivel)
    m.live_text("hola")
    m.recording(_nivel)  # un dictado nuevo
    assert m.timer is True and m.text == "0:00" and m.cola is False
    m.live_text("hola")
    m.busy("transcribiendo")  # se soltó la tecla: «transcribiendo» como hoy
    assert m.text == "transcribiendo" and m.cola is False and m.timer is False and m.level_source is None
    m.live_text("hola")
    m.done("pegado")
    assert m.cola is False and m.text == "pegado"
    m.live_text("hola")
    m.error("fallo")
    assert m.cola is False and m.text == "fallo"
    m.live_text("hola")
    m.speaking(_nivel, "leyendo")
    assert m.cola is False and m.text == "leyendo" and m.dot == "speak"


def test_live_text_sobre_una_pildora_oculta_no_hace_nada():
    """E9: una píldora oculta no resucita con texto en vivo (ola «pensando» + punto rojo no tienen sentido);
    recording() la enseña antes de la primera frase."""
    m = PillModel()
    m.hide()
    m.live_text("hola")
    assert not m.visible and not m.animating and m.text == "" and m.cola is False and m.timer is True


def test_live_text_no_toca_visible_ni_animando_en_una_pildora_visible():
    m = PillModel()
    m.recording(_nivel)
    m.live_text("hola")
    assert m.visible and m.animating  # los que puso recording(): el texto no cambia el estado de la ventana


# ---------------------------------------------------------------- HeadlessUI: el log
@pytest.mark.parametrize("transcripts, lineas", [(True, 1), (False, 0)], ids=["transcripts-true", "transcripts-false"])
def test_headless_live_text_solo_deja_linea_con_transcripts_true(monkeypatch, capsys, transcripts, lineas):
    """M9/spec 031 M2: con transcripts = false ninguna línea lleva texto dictado — y una por frase sin texto
    es ruido, así que no hay línea; con true, una línea por frase, `● vivo: «…»` (ruling de #48)."""
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", transcripts)
    HeadlessUI().live_text("hola " * 30)
    out = capsys.readouterr().out.splitlines()
    assert len(out) == lineas
    if transcripts:
        assert out[0].endswith("● vivo: «" + ("hola " * 30)[:60] + "»")  # recortado a 60, como speaking


def test_headless_recording_sigue_sin_cambios(capsys):
    HeadlessUI().recording(lambda: 0.0)
    assert capsys.readouterr().out.strip().endswith("● grabando")


def test_ui_recording_sigue_teniendo_un_solo_argumento():
    import inspect

    for cls in (HeadlessUI, PillModel):
        assert list(inspect.signature(cls.recording).parameters) == ["self", "level_source"], cls


# ---------------------------------------------------------------- los widgets reales (GTK con gi o fingido; Tk, con display)
class _Etiqueta:
    """Un Gtk.Label fingido: recuerda texto y elisión."""

    def __init__(self):
        self.textos: list[str] = []
        self.elisiones: list[int] = []

    def set_text(self, t):
        self.textos.append(t)

    def set_ellipsize(self, modo):
        self.elisiones.append(modo)

    def add_css_class(self, *_):
        pass

    def remove_css_class(self, *_):
        pass


class _Ventana:
    def set_visible(self, *_):
        pass


class _Fingido:
    """Cualquier cosa de gi: se instancia y se llama con lo que sea (aquí solo hace falta Gtk.Application)."""

    def __init__(self, *_, **__):
        pass

    def __getattr__(self, _):
        return lambda *_, **__: _Fingido()


@pytest.fixture
def _gi_o_fingido(monkeypatch, request):
    """El gi de verdad si sirve (GTK 4 y Gtk4LayerShell cargables); si no (el CI de Linux no instala PyGObject, y un
    escritorio con PyGObject puede no tener esos typelibs), uno de mentira en sys.modules:
    gtk_layer solo lo necesita al importar (require_version, GLib, Gtk, Gtk4LayerShell) y GtkPill() solo
    Gtk.Application —los widgets del test son los dobles de arriba y no hay bucles (GLib.timeout_add no
    se llama). Al terminar se descarga gtk_layer, importado contra el doble: quien lo importe después con gi
    de verdad no puede heredar sus clases fingidas."""
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Gtk4LayerShell", "1.0")
        return
    except (ImportError, ValueError, TypeError):
        pass
    gi = types.ModuleType("gi")
    gi.require_version = lambda *_: None
    gi.repository = types.ModuleType("gi.repository")
    for nombre in ("GLib", "Gtk", "Gtk4LayerShell"):  # lo que gtk_layer importa: clases vacías (Application incluida)
        setattr(gi.repository, nombre, types.SimpleNamespace(Application=_Fingido))
    monkeypatch.setitem(sys.modules, "gi", gi)
    monkeypatch.setitem(sys.modules, "gi.repository", gi.repository)
    request.addfinalizer(lambda: sys.modules.pop("nyx.ui.gtk_layer", None))


def test_gtk_live_text_deja_la_cola_con_puntos_suspensivos_al_inicio_y_elide_al_inicio_solo_en_este_modo(monkeypatch, _gi_o_fingido):
    """La etiqueta es de 48 caracteres; live_text deja uno de margen (E8): caben 47 sin marca, y a partir de
    48, «…» y los últimos 46. Corre donde haya gi y en el CI, con el gi fingido de la fixture (por eso
    ejercita la lógica de elisión de gtk_layer, no solo el helper)."""
    gi = pytest.importorskip("gi")  # el de verdad o el fingido: nunca se salta
    gi.require_version("Gtk", "4.0")
    from nyx.ui.gtk_layer import GtkPill

    pill = GtkPill()
    pill.label, pill.win, pill.dot = _Etiqueta(), _Ventana(), _Etiqueta()
    pill.meter = type("Medidor", (), {"set_visible": lambda *a: None, "queue_draw": lambda *a: None})()
    pill._tick_id = 0  # nada de bucles: aquí solo se mira qué se pinta
    pill.recording(lambda: 0.0)  # la píldora, enseñada por el dictado (una oculta no resucita con texto en vivo)
    pill.live_text("a" * 120)
    assert pill.label.textos[-1] == "…" + "a" * 46 and pill.label.elisiones[-1] == 1  # START: la cola manda
    pill.live_text("a" * 47)
    assert pill.label.textos[-1] == "a" * 47  # 47 caracteres caben en los 47 + «…» de la etiqueta: sin marca
    pill.live_text("a" * 48)
    assert pill.label.textos[-1] == "…" + "a" * 46  # 48 ya no: «…» al principio y los últimos 46
    pill.busy("transcribiendo")
    assert pill.label.textos[-1] == "transcribiendo" and pill.label.elisiones[-1] == 3  # END, como hoy


def test_tk_live_text_recorta_desde_el_principio_con_su_ancho_de_siempre(monkeypatch):
    """Sin enseñar ventana (E1): solo hacen falta el modelo, la métrica de la fuente y los ítems del canvas.
    Con 10 px por carácter, los 25 del recorte previo miden 250 px y no caben en los ~150 del texto: _draw
    tiene que recortar por píxeles desde el principio (cola_px) o no cabría (M2)."""
    pytest.importorskip("tkinter")
    if not nyx.ui._tk_ok():
        pytest.skip("Tk necesita display (Windows o X11)")
    from nyx.ui.tk_pill import TkPill, W

    monkeypatch.setattr(TkPill, "_show", lambda self: None)  # ninguna ventana -topmost en el escritorio de quien corre la suite
    pill = TkPill()
    try:
        monkeypatch.setattr(pill.font, "measure", lambda t: 10 * len(t))  # métrica fija: la fuente real cambia con el sistema
        maxw = W - (36 + BARS * 4 + 10) - 16  # su ancho de siempre: 300 px menos el punto, el vúmetro y los márgenes de _draw
        assert maxw == 150
        pill.recording(lambda: 0.0)  # la píldora, enseñada por el dictado (sin ventana: _show está parcheado)
        pill.live_text("W" * 120)
        assert pill.m.text == "…" + "W" * (25 - 1) and pill.m.cola and pill.m.timer is False
        assert pill.font.measure(pill.m.text) == 250 > maxw  # no cabe…
        pill._draw()
        texto = pill.cv.itemcget(pill.cv.find_all()[-1], "text")
        assert texto == "…" + "W" * 14  # …así que se recorta por el principio hasta caber: 15 × 10 px
        assert pill.m.text.endswith(texto[1:])  # y lo que queda es la cola del texto
        pill.busy("transcribiendo")
        assert pill.m.cola is False and pill.m.text == "transcribiendo"
    finally:
        pill.root.destroy()
