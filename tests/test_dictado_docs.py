"""La documentación del dictado en vivo (spec #41, R5, #50): `nyx/config.example.toml` documenta `[dictado]`
con exactamente las claves que lee el código —ni huérfanas en el ejemplo ni en el código— y el README cuenta
lo que hay que saber para usarlo (el texto solo se pega al terminar, `pausa_ms` es aproximado) y apagarlo."""

from __future__ import annotations

import re
from pathlib import Path

import tomllib

from nyx import config

RAIZ = Path(__file__).resolve().parents[1]


def _ejemplo() -> str:
    return (RAIZ / "nyx" / "config.example.toml").read_text(encoding="utf-8")


def _readme() -> str:
    return (RAIZ / "README.md").read_text(encoding="utf-8")


def _seccion(texto: str, desde: str, hasta: str) -> str:
    return texto[texto.index(desde):texto.index(hasta)]


def _entrada(readme: str, clave: str) -> str:
    """La línea de `clave` en «Configuración» (empieza por ``- **`clave`**``)."""
    return next(li for li in readme.splitlines() if li.startswith(f"- **`{clave}`**"))


def test_el_ejemplo_documenta_dictado_con_las_claves_y_los_defectos_del_codigo():
    ejemplo = _ejemplo()
    seccion = _seccion(ejemplo, "[dictado]", "[replacements]")
    dictado = tomllib.loads(ejemplo)["dictado"]
    assert dictado == config.DEFAULTS["dictado"]  # ni una clave huérfana en el ejemplo: las del código, con su defecto
    assert set(config._fijar_dictado({})) == set(dictado)  # ni en el código: lo que lee es lo que el ejemplo documenta
    lineas = seccion.splitlines()
    for clave in dictado:
        n = next(i for i, li in enumerate(lineas) if li.startswith(f"{clave} ="))
        assert lineas[n - 1].lstrip().startswith("#"), clave  # cada clave, con su comentario encima
    assert "aproximad" in seccion and "32 ms" in seccion  # pausa_ms no es exacto: el audio llega en ventanas de 32 ms
    assert "en_vivo = false" in seccion  # y cómo queda el camino de antes


def test_el_ejemplo_da_los_mismos_rangos_y_defectos_que_el_codigo(monkeypatch):
    """Los rangos y defectos del ejemplo son los que rige `_fijar_dictado`: lo que dice su aviso al
    rechazar un valor está en el ejemplo, tal cual."""
    avisos = []
    monkeypatch.setattr(config, "log", lambda *ps, level="info": avisos.append(" ".join(map(str, ps))))
    rigido = config._fijar_dictado({"en_vivo": 1, "pausa_ms": 10, "max_frase_s": -1, "umbral_vad": 5})
    assert rigido == config.DEFAULTS["dictado"]  # fuera de rango: rige el defecto
    assert len(avisos) == 4 and all("no vale" in a for a in avisos)
    seccion = _seccion(_ejemplo(), "[dictado]", "[replacements]")
    rangos = [re.search(r"\((.+?)\)", a)[1] for a in avisos]
    assert rangos == ["true | false", "150–1000", "mayor que 0", "0.1–0.9"]
    for rango in rangos:
        assert rango in seccion, rango
    assert "aviso" in seccion and "defecto" in seccion  # y qué pasa fuera de rango


def test_el_readme_tiene_dictado_en_vivo_en_uso_con_lo_que_hay_que_saber():
    readme = _readme()
    assert "### Dictado en vivo" in _seccion(readme, "## Uso", "## Leer en voz alta")  # subsección de Uso
    seccion = _seccion(readme, "### Dictado en vivo", "## Leer en voz alta")
    assert "solo se pega al terminar" in seccion  # lo que se ve en la píldora es un avance, no un pegado por frase
    assert "transcribiendo" in seccion and "cargando modelo…" in seccion  # qué se ve
    assert "no tira el dictado" in seccion and "frase no transcrita" in seccion  # una frase que el modelo no puede transcribir
    assert "aproximad" in seccion and "32 ms" in seccion and "pausa_ms" in seccion  # la pausa, aproximada, y cómo ajustarla
    assert "en_vivo = false" in seccion and "~/.config/nyx/config.toml" in seccion and "reinicia" in seccion  # cómo apagarlo


def test_el_readme_documenta_las_lineas_del_dictado_en_vivo_en_el_log_y_la_prueba_sin_texto_en_vivo():
    readme = _readme()
    nivel = _entrada(readme, "[log] level")
    assert "`[dictado] N frases · X s · Y s transcribiendo`" in nivel and "`[stt X.XXs]`" in nivel  # las líneas del dictado en vivo
    assert "frase no transcrita" in nivel and "warn" in nivel  # el aviso, con su nivel
    transcripts = _entrada(readme, "[log] transcripts")
    assert "[dictado]" in transcripts  # …y que sin transcripts ninguna lleva texto
    assert "no muestra texto en vivo" in _seccion(readme, "### Comprobar", "## Uso")  # `nyx doctor --test`
