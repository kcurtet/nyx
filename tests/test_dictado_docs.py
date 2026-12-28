"""La documentación del dictado en vivo (spec #41, R5, #50): `nyx/config.example.toml` documenta `[dictado]`
con exactamente las claves que lee el código —ni huérfanas en el ejemplo ni en el código— y el README cuenta
lo que hay que saber para usarlo (el texto solo se pega al terminar, `pausa_ms` es aproximado) y apagarlo."""

from __future__ import annotations

import re
from pathlib import Path

from nyx import config, dictado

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


def _bloque_toml(texto: str) -> str:
    """El contenido del primer bloque de código toml de `texto` (cercado con tres acentos graves)."""
    inicio = texto.index("```toml\n") + len("```toml\n")
    return texto[inicio:texto.index("```", inicio)]


def test_el_ejemplo_documenta_dictado_con_las_claves_y_los_defectos_del_codigo():
    ejemplo = _ejemplo()
    seccion = _seccion(ejemplo, "[dictado]", "[replacements]")
    dictado = config.tomllib.loads(ejemplo)["dictado"]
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
    assert rangos == ["true | false", "150–1000", "1 o más", "0.1–0.9"]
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
    assert "en_vivo = true" in _bloque_toml(seccion)  # el bloque de config, con la clave que enciende (#52 D2)
    # el hilo que no termina (#53)
    assert f"a los {dictado.ESPERA_S:g} s nyx lo da por colgado" in seccion and "audio entero" in seccion and "nada se pega dos veces" in seccion


def test_los_numeros_del_readme_de_dictado_son_los_del_codigo(monkeypatch):  # #52 C3
    """El rango y el defecto de `pausa_ms` y el de `umbral_vad` no se copian a mano: salen de
    `config.DEFAULTS["dictado"]` y de los rangos que `_fijar_dictado` dice al rechazar, como el test del ejemplo."""
    avisos = []
    monkeypatch.setattr(config, "log", lambda *ps, level="info": avisos.append(" ".join(map(str, ps))))
    config._fijar_dictado({"en_vivo": 1, "pausa_ms": 10, "max_frase_s": -1, "umbral_vad": 5})
    rangos = {m[1]: m[2] for m in (re.fullmatch(r"\[dictado\] (\w+) = .* no vale \((.+?)\); rige .*", a) for a in avisos)}
    d = config.DEFAULTS["dictado"]
    seccion = _seccion(_readme(), "### Dictado en vivo", "## Leer en voz alta")
    bloque = _bloque_toml(seccion)
    piso, techo = rangos["pausa_ms"].split("–")
    assert f"(de {piso} a {techo}; fuera de rango rige {d['pausa_ms']}, con un aviso en el log)" in seccion
    assert f"pausa_ms = {d['pausa_ms']}" in bloque and f"umbral_vad = {d['umbral_vad']}" in bloque
    assert f"({rangos['umbral_vad']})" in bloque
    # y el plazo del hilo que no termina (#53): el del log es el de la constante, no una copia
    nivel = _entrada(_readme(), "[log] level")
    assert f"`[dictado] el hilo de dictado en vivo no terminó en {dictado.ESPERA_S:g} s; …`" in nivel


def test_el_readme_documenta_las_lineas_del_dictado_en_vivo_en_el_log_y_la_prueba_sin_texto_en_vivo():
    readme = _readme()
    nivel = _entrada(readme, "[log] level")
    assert "`[dictado] N frases · X s · Y s transcribiendo`" in nivel and "`[stt X.XXs]`" in nivel  # las líneas del dictado en vivo
    assert "frase no transcrita" in nivel and "warn" in nivel  # el aviso, con su nivel
    # y las de diagnóstico de M9/M10 (#52 D1): qué falló y qué hace nyx después
    assert "`[dictado] ninguna frase transcrita (N intentos)`" in nivel
    assert "`[dictado] el hilo de dictado en vivo murió (…)`" in nivel and f"`[dictado] el hilo de dictado en vivo no terminó en {dictado.ESPERA_S:g} s; …`" in nivel
    assert "error" in nivel  # …con su nivel: el hilo muerto y ninguna frase, errores; el plazo, aviso (warn, ya arriba)
    transcripts = _entrada(readme, "[log] transcripts")
    assert "[dictado]" in transcripts  # …y que sin transcripts ninguna lleva texto
    assert "no muestra texto en vivo" in _seccion(readme, "### Comprobar", "## Uso")  # `nyx doctor --test`
