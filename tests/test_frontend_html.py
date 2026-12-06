"""Tests de validación del HTML del frontend (issues #12 y #4).

Tests estáticos (sin dependencias) sobre el source de frontend/index.html:
las filas Escudo/Inmunidad del Resumen deben usar el mismo markup <tr>
del helper row() que el resto de filas, los colores deben venir de
variables CSS definidas en :root, y el contador de inmunidad (issue #4)
debe correr en el cliente con alerta de vencimiento (<1h / vencida).

La verificación visual en navegador (DOM renderizado, estilos calculados
y edge cases) se hace manualmente con el archivo servido localmente;
ver la sección de verificación del PR que cierra el issue #12.

Uso:
    python -m pytest tests/test_frontend_html.py -q
"""

from pathlib import Path
import re

import pytest

HTML = Path(__file__).parent.parent / "frontend" / "index.html"


@pytest.fixture(scope="module")
def source():
    return HTML.read_text(encoding="utf-8")


def _skip_string(src, i):
    quote = src[i]
    i += 1
    while i < len(src):
        if src[i] == "\\":
            i += 2
            continue
        if src[i] == quote:
            return i + 1
        i += 1
    return i


def _find_matching(src, start, open_ch, close_ch):
    depth = 0
    i = start
    while i < len(src):
        ch = src[i]
        if ch in "\"'`":
            i = _skip_string(src, i)
            continue
        if src.startswith("//", i):
            end = src.find("\n", i + 2)
            i = len(src) if end == -1 else end + 1
            continue
        if src.startswith("/*", i):
            end = src.find("*/", i + 2)
            i = len(src) if end == -1 else end + 2
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise AssertionError(f"No se encontró el cierre '{close_ch}'")


def _fn_span(src, name):
    start = src.find(f"function {name}(")
    assert start != -1, f"No se encontró function {name}() en index.html"
    paren = src.find("(", start)
    paren_end = _find_matching(src, paren, "(", ")")
    brace = src.find("{", paren_end)
    brace_end = _find_matching(src, brace, "{", "}")
    return start, brace, brace_end


def _fn_body(src, name):
    """Devuelve el cuerpo de function <name>() {...} del script inline."""
    _, brace, brace_end = _fn_span(src, name)
    return src[brace + 1:brace_end]


def _fn_src(src, name):
    """Devuelve la firma y el cuerpo de function <name>() {...}."""
    start, _, brace_end = _fn_span(src, name)
    return src[start:brace_end + 1]


# ---------- AC1: markup <tr> idéntico al resto de filas ----------

def test_shieldrow_devuelve_row_helper(source):
    """shieldRow() devuelve row(...) — <tr><td> — en todas sus ramas."""
    body = _fn_body(source, "shieldRow")
    returns = re.findall(r"return ([^;]+);", body)
    assert returns, "shieldRow() no tiene returns"
    for r in returns:
        r = r.strip()
        assert r.startswith("row("), (
            f"shieldRow() retorna '{r}' — debe usar el helper row() "
            "(mismo markup <tr> que las demás filas)"
        )


def test_immunityrow_devuelve_row_helper(source):
    """immunityRow() devuelve row(...) en todas sus ramas (o '' si null)."""
    body = _fn_body(source, "immunityRow")
    returns = re.findall(r"return ([^;]+);", body)
    assert returns, "immunityRow() no tiene returns"
    for r in returns:
        r = r.strip()
        assert r == "''" or r.startswith("row("), (
            f"immunityRow() retorna '{r}' — debe usar row() (o '' si no hay inmunidad)"
        )


def test_source_sin_div_row_dentro_de_funciones_de_fila(source):
    """Ninguna función de fila genera <div class=\"row\">."""
    assert '<div class="row">' not in source, (
        'Queda <div class="row"> en el source: markup inválido dentro de <tbody>'
    )


# ---------- AC2: colores vía variables CSS de :root ----------

def test_source_sin_muted_foreground(source):
    """var(--muted-foreground) no está definida en :root: no debe usarse."""
    assert "var(--muted-foreground)" not in source, (
        "var(--muted-foreground) se usa pero NO existe en :root "
        "(hereda --text, blanco brillante). Usar var(--text-3)."
    )


def test_source_sin_verde_hardcodeado(source):
    """#22c55e hardcodeado fuera: la fila de inmunidad usa var(--success)."""
    assert "#22c55e" not in source, (
        "Color #22c55e hardcodeado en vez de var(--success) (#10b981)"
    )


def test_root_define_variables_usadas(source):
    """:root define las variables que las filas corregidas usan."""
    assert re.search(r"--text-3\s*:\s*#[0-9a-fA-F]{6}", source), (
        "--text-3 no está definida en :root"
    )
    assert re.search(r"--success\s*:\s*#[0-9a-fA-F]{6}", source), (
        "--success no está definida en :root"
    )


def test_colores_de_las_filas_usan_variables_definidas(source):
    """Todo var(--X) usado en estilos inline de las filas existe en :root."""
    m = re.search(r":root\s*\{(.*?)\n\}", source, re.S)
    assert m, "No se encontró el bloque :root"
    defined = set(re.findall(r"(--[\w-]+)\s*:", m.group(1)))
    usados = set(re.findall(r"var\((--[\w-]+)\)", source))
    faltan = usados - defined
    assert not faltan, (
        f"Variables CSS usadas pero no definidas en :root: {sorted(faltan)}"
    )


# ---------- Issue #4: contador de inmunidad en vivo + alerta ---------- #

def test_immunityrow_calcula_countdown_en_cliente(source):
    """El countdown se computa en el cliente (no depende del backend)."""
    src = _fn_src(source, "immunityCellBody")
    assert "Date.now()" in src, (
        "immunityCellBody() no calcula el restante contra Date.now() — "
        "el contador debe correr en el cliente (issue #4)"
    )
    assert "formatCountdown" in src, (
        "immunityCellBody() no formatea el countdown (se esperaba formatCountdown)"
    )
    fmt = _fn_body(source, "formatCountdown")
    assert "padStart" in fmt, (
        "formatCountdown() no formatea el countdown (se esperaba padStart hh:mm:ss)"
    )

def test_parse_utc_no_usa_date_naive(source):
    """ImmunityDate viaja en UTC: el parseo debe ser Date.UTC, no Date() naive."""
    body = _fn_body(source, "parseUtc")
    assert "Date.UTC(" in body, (
        "parseUtc() debe construir la fecha con Date.UTC() — la API manda "
        "ImmunityDate en UTC sin zona (issue #4)"
    )


def test_alerta_menor_1h_con_pill_warn(source):
    """<1h: fila en color de alerta (--warn) + pill '⚠ <1h'."""
    body = _fn_body(source, "immunityCellBody")
    assert "3600" in body, "immunityCellBody() no discrimina el umbral de 1h"
    assert "var(--warn)" in body, "<1h debe usar var(--warn), no un color hardcodeado"
    assert "pill warn" in body, "<1h debe añadir la pill de alerta '⚠ <1h'"


def test_inmunidad_vencida_en_danger(source):
    """Ya vencida (remainS=0): texto 'vencida' con var(--danger)."""
    body = _fn_body(source, "immunityCellBody")
    assert "vencida" in body and "var(--danger)" in body, (
        "immunityCellBody() no muestra el estado vencida con var(--danger)"
    )

def test_tick_redibuja_solo_la_celda(source):
    """El tick de 1s actualiza la celda del contador, no toda la tabla."""
    body = _fn_body(source, "tickImmunity")
    assert "renderAll" not in body, (
        "tickImmunity() llama a renderAll(): re-renderizaría todo el Resumen "
        "cada segundo — debe tocar solo la celda del contador"
    )
    assert "api(" not in body, (
        "tickImmunity() llama a la API cada segundo — martillar /ship/info "
        "1 req/s; el re-sync es de 60s en startImmunityClock()"
    )
    assert "cell.innerHTML" in body, (
        "tickImmunity() debe escribir en la celda del contador (cell.innerHTML)"
    )


def test_reloj_cada_1s_y_resync_60s(source):
    """Tick de 1s + re-sync de /ship/info cada 60s (misma cadencia que el heartbeat)."""
    body = _fn_body(source, "startImmunityClock")
    assert "setInterval(tickImmunity, 1000)" in body, (
        "startImmunityClock() no arranca el tick de 1s"
    )
    assert "60000" in body and "loadShip" in body, (
        "startImmunityClock() no programa el re-sync de /ship/info cada 60s"
    )


def test_logout_detiene_el_reloj(source):
    """doLogout() detiene el contador y el re-sync (sin timers huérfanos)."""
    body = _fn_body(source, "doLogout")
    assert "stopImmunityClock()" in body, (
        "doLogout() no detiene el reloj de inmunidad: dejaría corriendo "
        "el tick y el re-sync tras cerrar sesión"
    )


# ---------- Review PR #14: alerta de vencida durable + carrera de logout ---------- #

def test_alerta_vencida_no_depende_de_active(source):
    """La alerta 'vencida' se decide por la fecha, no por `active` del backend.

    El backend marca active=false en cuanto vence la inmunidad
    (pss_client/api.py::_immunity_info). Si la alerta dependiera de `active`,
    desaparecería en el siguiente re-sync de 60s.
    """
    body = _fn_body(source, "immunityCellBody")
    vencida = body.find("vencida")
    assert vencida != -1, "immunityCellBody() no tiene estado 'vencida'"
    activo = body.find("!im.active")
    assert activo == -1 or vencida < activo, (
        "immunityCellBody() consulta `im.active` antes del estado 'vencida': "
        "la alerta se perdería cuando el backend marque active=false"
    )


def test_vencida_usa_frontera_le_0(source):
    """La frontera de vencida es remainS <= 0 (delta negativo o instante exacto)."""
    body = _fn_body(source, "immunityCellBody")
    m = re.search(r"if \(remainS\s*(<=|===|==|<)\s*0\)", body)
    assert m, "immunityCellBody() no tiene condición de vencida sobre remainS"
    assert m.group(1) == "<=", (
        f"immunityCellBody() marca vencida con remainS {m.group(1)} 0 — "
        "debe ser <= 0 para cubrir también el delta negativo"
    )


def test_render_y_tick_comparten_el_formateador(source):
    """immunityRow() y tickImmunity() delegan en immunityCellBody() (fuente única)."""
    row_body = _fn_body(source, "immunityRow")
    tick_body = _fn_body(source, "tickImmunity")
    assert "immunityCellBody(" in row_body, (
        "immunityRow() debe usar immunityCellBody() para componer la celda"
    )
    assert "immunityCellBody(" in tick_body, (
        "tickImmunity() debe usar immunityCellBody() para redibujar la celda"
    )


def test_tick_localiza_la_celda_por_data_cell(source):
    """El tick localiza la celda por data-cell, no por el texto visible de la fila."""
    body = _fn_body(source, "tickImmunity")
    assert 'data-cell="immunity"' in body, (
        "tickImmunity() debe localizar la celda con el selector data-cell=\"immunity\""
    )
    assert "textContent" not in body, (
        "tickImmunity() no debe buscar la fila por su texto: el label vive en "
        "IMMUNITY_LABEL y la celda se marca con data-cell"
    )


def test_row_soporta_data_cell(source):
    """row() acepta un data-cell opcional para anclar la celda del contador."""
    body = _fn_body(source, "row")
    assert "data-cell" in body, (
        "row() no emite data-cell: el tick no puede localizar la celda"
    )


def test_logout_invalida_peticiones_en_vuelo(source):
    """doLogout() invalida las respuestas en vuelo antes de cerrar sesión."""
    body = _fn_body(source, "doLogout")
    assert "sessionGeneration++" in body, (
        "doLogout() no incrementa sessionGeneration: un loadShip() en vuelo "
        "podría resucitar el reloj y repintar el dashboard tras cerrar sesión"
    )
    assert body.index("stopImmunityClock()") < body.index("await api("), (
        "doLogout() debe detener el reloj antes de esperar al logout"
    )


def test_loadship_descarta_respuestas_obsoletas(source):
    """loadShip()/loadUser() descartan la respuesta si cambió la sesión."""
    for name in ("loadShip", "loadUser"):
        body = _fn_body(source, name)
        assert "sessionGeneration" in body, (
            f"{name}() debe comprobar sessionGeneration antes de pintar"
        )
        assert "token !== session" in body, (
            f"{name}() debe descartar la respuesta si el session_token cambió"
        )


def test_parse_utc_rechaza_fechas_imposibles(source):
    """parseUtc() valida el round-trip: 2026-99-99 no es una fecha válida."""
    body = _fn_body(source, "parseUtc")
    assert "getUTCFullYear" in body and "getUTCMonth" in body, (
        "parseUtc() debe comprobar que las partes UTC hacen round-trip: "
        "Date.UTC normaliza fechas imposibles (2026-99-99 -> 2034-06-07)"
    )


def test_shieldrow_muestra_el_maximo_derivado(source):
    """El Resumen muestra MaxShield, no el Shield=0 fuera de batalla."""
    body = _fn_body(source, "shieldRow")
    assert "info.max_shield" in body
    assert "Escudo máximo" in body
    assert "s?.shield" not in body


def test_crew_muestra_base_y_bonus_de_gym(source):
    """Tripulación desglosa el HP base y el bonus ya devueltos por la API."""
    body = _fn_body(source, "renderCrew")
    assert "c.base_max_hp" in body
    assert "c.hp_gym_bonus" in body
