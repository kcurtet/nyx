"""El log no lleva texto dictado ni generado salvo que `[log] transcripts = true` (spec 031, M2, #35).

El servicio arranca con todo falso (el arnés de test_modo) sobre una config temporal; su UI falsa
escribe en el log lo mismo que el backend `none` (HeadlessUI: ⚠ por error, 🔊 al hablar), que es lo
más que nyx escribe sin ventana. Ninguna línea puede contener la frase dictada, la corregida, la
orden ni la respuesta: cada test se pone rojo si un sitio vuelve a escribir el texto."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import test_modo as arnes

import nyx.postprocess
from nyx import config
from nyx import orders as o
from nyx.orders import EfimeroBackend
from nyx.ui.base import HeadlessUI

FRASE = "guit pus en la rama principal"
CORREGIDA = "git push en la rama principal"
CFG_CON_REEMPLAZO = arnes.CFG_SIN_CLAVE + '\n[replacements]\n"guit pus" = "git push"\n'


def _con_transcripts(toml: str) -> str:
    return toml + "\n[log]\ntranscripts = true\n"


def _lineas() -> list[str]:
    """`NIVEL mensaje` de cada línea del log (sin fecha)."""
    return [linea.split(" ", 3)[3] for linea in arnes._log().splitlines()]


def _lineas_con_nivel() -> list[str]:
    """`NIVEL mensaje` de cada línea (sin fecha): el nivel es parte del contrato de #49 (aviso, error)."""
    return [linea.split(" ", 2)[2] for linea in arnes._log().splitlines()]


def _sin_ninguno(lineas: list[str], *textos: str) -> None:
    for texto in textos:
        assert not any(texto in linea for linea in lineas), f"«{texto}» en el log: {lineas}"


@pytest.fixture(autouse=True)
def _ui_que_hace_log(monkeypatch):
    """El UI falso del arnés deja en el log lo mismo que HeadlessUI.error (el backend `none`)."""
    error = arnes._UI.error

    def error_y_log(self, msg):
        error(self, msg)
        config.log(f"⚠ {msg}", level="warn")

    monkeypatch.setattr(arnes._UI, "error", error_y_log)


# ------------------------------------------------- criterio 5: dictado con corrección, sin texto
def test_sin_transcripts_el_stt_no_lleva_el_texto_ni_hay_linea_fix(monkeypatch, tmp_path):
    h, caja = arnes._servicio(monkeypatch, tmp_path, CFG_CON_REEMPLAZO, dictado=FRASE)
    assert config.LOG_TRANSCRIPTS is False  # la config no tiene la clave: rige false
    arnes._dictar(h, caja)
    assert ("emit", CORREGIDA) in caja.eventos  # el dictado se pega corregido, como siempre
    lineas = _lineas()
    assert any(re.search(r"\[stt \d+\.\d\ds\]$", linea) for linea in lineas), lineas  # la línea de tiempos, sin el texto
    assert not any("[fix" in linea for linea in lineas)  # solo existía para llevar el texto
    _sin_ninguno(lineas, FRASE, CORREGIDA, "guit pus", "git push")


def test_sin_transcripts_un_dictado_sin_corregir_tampoco_deja_el_texto(monkeypatch, tmp_path):
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes.CFG_SIN_CLAVE, dictado="hola mundo cruel")
    arnes._dictar(h, caja)
    assert ("emit", "hola mundo cruel") in caja.eventos
    lineas = _lineas()
    assert any(re.search(r"\[stt \d+\.\d\ds\]$", linea) for linea in lineas), lineas
    _sin_ninguno(lineas, "hola mundo", "cruel")


# ------------------------------------------------- criterio 6: el procesado falla con la frase en el mensaje
class _PostQueFalla:
    """Un postprocesador que revienta con la frase dictada dentro del mensaje."""

    def __init__(self, *_a, **_k):
        pass

    def apply_rules(self, text):
        return text

    def process(self, text):
        raise ValueError(f"no sé qué hacer con «{text}»")


def test_sin_transcripts_el_error_del_procesado_lleva_los_puntos_suspensivos_en_vez_de_la_frase(monkeypatch, tmp_path):
    monkeypatch.setattr(nyx.postprocess, "PostProcessor", _PostQueFalla)
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes.CFG_SIN_CLAVE, dictado=FRASE)
    arnes._dictar(h, caja)  # acaba en ui.error
    # la píldora (y el ⚠ del backend none) tampoco lleva la frase; las comillas del mensaje son del postprocesador
    assert ("ui", "error", "no sé qué hacer con ««…»»") in caja.eventos
    lineas = _lineas()
    assert any(linea == "[error] ValueError: no sé qué hacer con ««…»»" for linea in lineas), lineas
    assert any(linea == "⚠ no sé qué hacer con ««…»»" for linea in lineas), lineas
    _sin_ninguno(lineas, FRASE, "guit pus")


def test_sin_transcripts_un_error_sin_texto_en_alcance_no_cambia(monkeypatch, tmp_path):
    """Lo que no es dictado no se toca: el mensaje de un fallo ajeno sale tal cual."""
    monkeypatch.setattr(nyx.postprocess, "PostProcessor", _PostQueFalla)
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes.CFG_SIN_CLAVE, dictado="")
    h["start"]()
    h["stop"]()  # dictado vacío: el fallo del postprocesador no lleva nada que ocultar
    arnes._esperar(lambda: ("ui", "error", "no sé qué hacer con «»") in caja.eventos, caja.eventos, "el error")
    assert "[error] ValueError: no sé qué hacer con «»" in _lineas()


# ------------------------------------------------- ronda de arreglo (I1): el error se loggea con str(e), no con repr(e)
def _formas_del_dictado(dictado: str) -> tuple[str, ...]:
    """El dictado tal cual y como lo escapa repr(): con contrabarra y con comillas, repr(e) dejaba
    la frase entera en el log porque ocultar() buscaba el texto sin escapar."""
    return dictado, dictado.replace("\\", "\\\\"), dictado.replace("'", "\\'")


@pytest.mark.parametrize("dictado", ["programar ruta C:\\Users", 'es igual a "hola" y \'adiós\''],
                         ids=["contrabarra", "comillas"])
def test_sin_transcripts_un_dictado_con_contrabarra_o_comillas_no_se_cuela_escapado_en_el_error(monkeypatch, tmp_path, dictado):
    """I1: `repr(e)` escapa `\\` y `'`; con `transcripts = false` la frase dictada quedaba entera en el
    log (escapada) porque ocultar() no la encontraba dentro del repr."""
    monkeypatch.setattr(nyx.postprocess, "PostProcessor", _PostQueFalla)
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes.CFG_SIN_CLAVE, dictado=dictado)
    arnes._dictar(h, caja)
    assert ("ui", "error", "no sé qué hacer con ««…»»") in caja.eventos
    lineas = _lineas()
    assert "[error] ValueError: no sé qué hacer con ««…»»" in lineas, lineas
    _sin_ninguno(lineas, *_formas_del_dictado(dictado))


class _PostQueFallaEnDosLineas(_PostQueFalla):
    def process(self, text):
        raise ValueError(f"primera línea con «{text}»\nsegunda línea")


def test_sin_transcripts_un_error_con_varias_lineas_ocupa_una_sola_linea_de_log(monkeypatch, tmp_path):
    """Con str(e) un salto de línea del mensaje ya no viene escapado: sin apañarlo, una línea de log
    se reparte en dos físicas y el lector de errores (doctor) solo ve la primera."""
    monkeypatch.setattr(nyx.postprocess, "PostProcessor", _PostQueFallaEnDosLineas)
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes.CFG_SIN_CLAVE, dictado=FRASE)
    arnes._dictar(h, caja)
    crudo = arnes._log()
    assert "[error] ValueError: primera línea con ««…»» segunda línea" in crudo, crudo
    assert "\nsegunda línea" not in crudo, crudo
    _sin_ninguno(_lineas(), FRASE, "guit pus")


# ------------------------------------------------- criterio 7: modo órdenes, órdenes locales y `nyx say`
def test_sin_transcripts_en_ordenes_ni_la_orden_ni_la_respuesta_en_el_log(monkeypatch, tmp_path):
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes._ordenes(), dictado="Nyx, abre el repo nyx")
    arnes._dictar(h, caja)
    assert ("orden", "Abre el repo nyx") in caja.eventos  # la orden llegó entera a la orquestadora
    lineas = _lineas()
    assert "[orden → nyx-agent] 16 caracteres" in lineas, lineas  # la línea de tiempos y estado, sin la orden
    _sin_ninguno(lineas, "Abre el repo nyx", "Nyx, abre")


def test_sin_transcripts_la_respuesta_del_agente_sin_on_say_no_se_escribe(monkeypatch):
    """orders._say sin on_say solo tenía salida en el log: con transcripts = false no se escribe."""
    assert EfimeroBackend({"agent": "nyx-agent"}, on_say=None)._say("la respuesta del agente") is None
    _sin_ninguno(_lineas(), "la respuesta del agente")
    assert not any(linea.startswith("[orden] Nyx-agent:") for linea in _lineas())  # ni una línea vacía a medias


def test_sin_transcripts_la_orden_local_no_lleva_la_frase(monkeypatch, tmp_path):
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes._con_voz(), dictado="léelo")
    arnes._dictar(h, caja)
    assert ("ui", "error", "nada que leer") in caja.eventos  # se ejecutó la orden local (sin selección que leer)
    lineas = _lineas()
    assert "[orden local] read" in lineas, lineas  # la acción, sin el texto
    _sin_ninguno(lineas, "léelo")


def test_sin_transcripts_nyx_say_no_deja_el_texto_en_el_log(monkeypatch, tmp_path):
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes._con_voz())
    h["say"]("texto secreto que no debe salir")
    assert ("voz", "texto secreto que no debe salir", False) in caja.eventos  # se lee igual
    lineas = _lineas()
    assert "[tts] leyendo 31 caracteres" in lineas, lineas  # la línea de estado, sin el texto
    _sin_ninguno(lineas, "texto secreto", "debe salir")
    h["say-brief"]("otro texto breve")
    _sin_ninguno(_lineas(), "otro texto breve")


def test_headlessui_al_hablar_solo_deja_linea_con_transcripts(monkeypatch, capsys):
    """El backend `none` escribe 🔊 + el texto al hablar: con transcripts = false, nada."""
    monkeypatch.setattr(config, "_log_file", None)  # log() escribe en el LOG_PATH temporal del test
    HeadlessUI().speaking(None, "lo que nyx lee en voz alta")
    assert capsys.readouterr().out == ""
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", True)
    HeadlessUI().speaking(None, "lo que nyx lee en voz alta")
    assert "🔊 lo que nyx lee en voz alta" in capsys.readouterr().out


# ------------------------------------------------- criterio 8: con transcripts = true, como hoy
def test_con_transcripts_las_lineas_de_dictado_son_las_de_hoy(monkeypatch, tmp_path):
    h, caja = arnes._servicio(monkeypatch, tmp_path, _con_transcripts(CFG_CON_REEMPLAZO), dictado=FRASE)
    assert config.LOG_TRANSCRIPTS is True
    arnes._dictar(h, caja)
    lineas = _lineas()
    assert any(re.search(rf"\[stt \d+\.\d\ds\] '{FRASE}'$", linea) for linea in lineas), lineas
    assert any(re.search(rf"\[fix \d+\.\d\ds\] '{CORREGIDA}'$", linea) for linea in lineas), lineas


def test_con_transcripts_el_error_lleva_la_frase_como_hoy(monkeypatch, tmp_path):
    monkeypatch.setattr(nyx.postprocess, "PostProcessor", _PostQueFalla)
    h, caja = arnes._servicio(monkeypatch, tmp_path, _con_transcripts(arnes.CFG_SIN_CLAVE), dictado=FRASE)
    arnes._dictar(h, caja)
    lineas = _lineas()
    assert f"[error] ValueError: no sé qué hacer con «{FRASE}»" in lineas
    assert f"⚠ no sé qué hacer con «{FRASE}»" in lineas


def test_con_transcripts_en_ordenes_la_orden_y_la_respuesta_se_escriben_como_hoy(monkeypatch, tmp_path):
    h, caja = arnes._servicio(monkeypatch, tmp_path, _con_transcripts(arnes._ordenes()), dictado="Nyx, abre el repo nyx")
    arnes._dictar(h, caja)
    assert "[orden → nyx-agent] 'Abre el repo nyx'" in _lineas()
    EfimeroBackend({"agent": "nyx-agent"}, on_say=None)._say("la respuesta del agente")
    assert "[orden] Nyx-agent: la respuesta del agente" in _lineas()


def test_el_flag_se_lee_al_escribir_no_al_arrancar(monkeypatch, tmp_path):
    """El servicio arranca sin la clave (false); quien fije el global después cambia lo que se escribe."""
    h, caja = arnes._servicio(monkeypatch, tmp_path, arnes.CFG_SIN_CLAVE, dictado="frase dictada")
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", True)
    arnes._dictar(h, caja)
    assert any(re.search(r"\[stt \d+\.\d\ds\] 'frase dictada'$", linea) for linea in _lineas())


def test_ocultar_sustituye_cada_texto_por_el_mas_largo_primero(monkeypatch):
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", False)
    assert config.ocultar("fallo con «hola mundo» y «hola»", "hola", "hola mundo", "") == "fallo con ««…»» y ««…»»"
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", True)
    assert config.ocultar("fallo con «hola mundo»", "hola mundo") == "fallo con «hola mundo»"


# --------------------------------- salidas de terceros que citan la orden (el README promete que no se guarda)
ORDEN = "Nyx, borra la rama hd/t35"
_IDLE = (0, {"result": {"agent": {"agent_status": "idle"}}}, "")  # herdr agent get: el agente existe y está libre


def _herdr_que_imprime(*respuestas: tuple[tuple[str, str], tuple]) -> object:
    """Un _herdr de pega: el agente está idle y las llamadas indicadas devuelven esa salida (las
    demás, rc 1 y nada) — lo que herdr imprima puede citar la orden."""
    tabla = dict(respuestas)
    return lambda *a, **k: tabla.get(a[:2], _IDLE if a[:2] == ("agent", "get") else (1, None, ""))


@pytest.fixture(autouse=True)
def _al_fichero(monkeypatch):
    """Estos tests no arrancan el servicio: log() escribe en el LOG_PATH temporal del test."""
    monkeypatch.setattr(config, "_log_file", None)


def test_sin_transcripts_lo_que_herdr_imprime_citando_la_orden_no_la_deja_en_el_log(monkeypatch):
    """herdr imprime lo que quiera (un error de validación con el prompt, un timeout con la última
    entrada): las líneas de orders que lo llevan al log pasan por ocultar con la orden."""
    monkeypatch.setattr(o, "_herdr", _herdr_que_imprime((("agent", "prompt"), (1, None, f"error: agent busy; prompt was: {ORDEN}"))))
    ok, _ = o.HerdrBackend({"agent": "nyx-agent"}).send(ORDEN)
    assert ok is False
    assert "[orden] herdr falló: error: agent busy; prompt was: «…»" in _lineas()
    _sin_ninguno(_lineas(), ORDEN, "borra la rama")


def test_sin_transcripts_la_orden_que_cae_a_caballo_del_recorte_tampoco_se_cuela(monkeypatch):
    """Ronda 2: el recorte (120 / 200) va DESPUÉS de ocultar. Con la orden a caballo del corte, lo que
    sobrevive del recorte son los puntos suspensivos, no el principio de la orden."""
    relleno_herdr = "error: agent busy; " + "x" * 152 + " prompt was: "  # la orden empieza en el carácter 185
    relleno_turno = "timeout: " + "x" * 92 + " prompt: "  # … en el 110: el corte de 120 se la llevaba por dentro
    assert len(relleno_herdr) + len(ORDEN) > 200 and len(relleno_turno) + len(ORDEN) > 120
    monkeypatch.setattr(o, "_herdr", _herdr_que_imprime(
        (("agent", "prompt"), (1, None, f"{relleno_herdr}{ORDEN}"))))
    assert o.HerdrBackend({"agent": "nyx-agent"}).send(ORDEN)[0] is False
    lineas = _lineas()
    assert any(linea.startswith("[orden] herdr falló: error: agent busy; xxx") and linea.endswith("prompt was: «…»")
               for linea in lineas), lineas
    _sin_ninguno(lineas, "Nyx, borra")

    monkeypatch.setattr(o, "_herdr", _herdr_que_imprime(
        (("agent", "prompt"), (1, None, f"{relleno_turno}{ORDEN}"))))
    assert o.HerdrBackend({"agent": "nyx-agent"}).send(ORDEN)[0] is False
    lineas = _lineas()
    assert any(linea.startswith("[orden] el turno no arrancó (timeout: xxx") and "prompt: «…»); pulso Enter" in linea
               for linea in lineas), lineas
    _sin_ninguno(lineas, "Nyx, borra")

    pi = o.PiRpcBackend({"agent": "nyx-agent"})
    pi.proc = _ProcPi([json.dumps({"type": "response", "command": "prompt", "success": False,
                                   "error": f"{relleno_herdr}{ORDEN}"})])
    assert pi.send(ORDEN) == (True, "")
    pi._read_events()
    lineas = _lineas()
    assert any(linea.startswith("[orden] pi rechazó prompt: error: agent busy; xxx") and linea.endswith("prompt was: «…»")
               for linea in lineas), lineas
    _sin_ninguno(lineas, "Nyx, borra")


def test_sin_transcripts_el_turno_que_no_arranca_y_la_respuesta_de_pi_tampoco_citan_la_orden(monkeypatch):
    monkeypatch.setattr(o, "_herdr", _herdr_que_imprime(
        (("agent", "prompt"), (1, None, f"timeout: the pane still shows «{ORDEN}»"))))
    assert o.HerdrBackend({"agent": "nyx-agent"}).send(ORDEN)[0] is False
    lineas = _lineas()
    assert "[orden] el turno no arrancó (timeout: the pane still shows ««…»»); pulso Enter" in lineas, lineas
    _sin_ninguno(lineas, ORDEN, "borra la rama")

    pi = o.PiRpcBackend({"agent": "nyx-agent"})
    pi.proc = _ProcPi([json.dumps({"type": "response", "command": "prompt", "success": False,
                                   "error": f"prompt rejected: {ORDEN}"})])
    assert pi.send(ORDEN) == (True, "")
    pi._read_events()  # el lector del hilo, en línea: consume el rechazo y muere con el stdout
    assert "[orden] pi rechazó prompt: prompt rejected: «…»" in _lineas()
    _sin_ninguno(_lineas(), ORDEN, "borra la rama")


class _ProcPi:
    """Un pi --mode rpc de pega: stdout entrega esas líneas y stdin guarda lo que se le manda."""

    def __init__(self, lineas: list[str]):
        self.stdout = iter(lineas)
        self.escrito: list[str] = []

    @property
    def stdin(self):
        return self

    def write(self, texto: str) -> None:
        self.escrito.append(texto)

    def flush(self) -> None:
        pass

    def poll(self):
        return None


def test_con_transcripts_las_salidas_de_terceros_se_escriben_tal_cual_como_hoy(monkeypatch):
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", True)
    monkeypatch.setattr(o, "_herdr", _herdr_que_imprime((("agent", "prompt"), (1, None, f"error: agent busy; prompt was: {ORDEN}"))))
    o.HerdrBackend({"agent": "nyx-agent"}).send(ORDEN)
    assert f"[orden] herdr falló: error: agent busy; prompt was: {ORDEN}" in _lineas()


# ------------------------------------------------- ronda de arreglo (M1): ocultar respeta los límites de palabra
def test_ocultar_no_reemplaza_dentro_de_una_palabra(monkeypatch):
    """M1: un dictado corto reemplazaba dentro de las palabras: `raw = "a"` dejaba
    V«…»lueError('no se pudo proces«…»r…'). Solo palabras enteras, y los textos son literales."""
    monkeypatch.setattr(config, "LOG_TRANSCRIPTS", False)
    assert config.ocultar("ValueError('no se pudo procesar')", "a") == "ValueError('no se pudo procesar')"
    assert config.ocultar("falló al procesar: a", "a") == "falló al procesar: «…»"  # palabra entera, sí
    assert config.ocultar("No encuentro el backend efimero", "backend") == "No encuentro el «…» efimero"
    assert config.ocultar("camino C:\\Users (x) y C:\\Users2", "C:\\Users", "(x)") == "camino «…» «…» y C:\\Users2"


# ------------------------------------------------- criterio 10: config.example.toml y README documentan la clave
RAIZ = Path(__file__).resolve().parents[1]


def test_el_ejemplo_documenta_transcripts_comentada_y_sin_escritura():
    """La instalación nueva copia el ejemplo: la clave viene COMENTADA, así rige false sin escribirla."""
    texto = (RAIZ / "nyx" / "config.example.toml").read_text(encoding="utf-8")
    assert config.tomllib.loads(texto)["log"] == {"level": "info"}  # no está escrita
    bloque = texto[texto.index("[log]"):]
    assert "# transcripts = false" in bloque  # documentada, comentada
    assert "true" in bloque and "[replacements]" in bloque and "defecto" in bloque  # qué se guarda, para qué, y el defecto
    assert "actualiz" in bloque  # y la otra mitad: quien ya usaba nyx la recibe a true


def _entrada(readme: str, clave: str) -> str:
    return next(linea for linea in readme.splitlines() if linea.startswith(f"- **`{clave}`**"))


def test_el_readme_tiene_la_nota_de_privacidad_del_log_y_como_minar_replacements():
    readme = (RAIZ / "README.md").read_text(encoding="utf-8")
    seccion = readme[readme.index("## Configuración"):readme.index("## Compatibilidad")]
    nota = seccion[seccion.index("Log: "):]  # la sección del log
    assert "`[log] transcripts = true`" in nota and "no guarda" in nota.lower() and "por defecto" in nota.lower()
    assert "actualiz" in nota and "nyx doctor" in nota  # las configs de antes lo traen activado; doctor dice el estado
    entrada = _entrada(readme, "[replacements]")
    assert "`[log] transcripts = true`" in entrada and "Mira el log para encontrarlos" not in entrada  # ya no manda al log tal cual
    assert "`[log] transcripts`" in _entrada(readme, "[log] transcripts")  # la clave tiene su entrada, como level


def test_el_ejemplo_y_el_readme_no_dan_fix_por_nivel_info():
    """I2 (ronda de arreglo): `[fix]` solo se escribe con `[log] transcripts = true` (app.py); el
    ejemplo y el README lo seguían listando como parte del nivel info por defecto."""
    ejemplo = (RAIZ / "nyx" / "config.example.toml").read_text(encoding="utf-8")
    [linea] = [li for li in ejemplo.splitlines() if '"info"' in li and "[stt" in li]
    assert "[fix]" in linea and "transcripts = true" in linea, linea  # condicionado, no propio del nivel
    readme = (RAIZ / "README.md").read_text(encoding="utf-8")
    entrada = _entrada(readme, "[log] level")
    assert "[fix]" in entrada and "`[log] transcripts = true`" in entrada, entrada
