"""Tests del parseo de pasos/tiempos y pre-reservas en generar_reporte.py."""
from datetime import datetime, timezone

import generar_reporte as gr
import reservar_cochera as rc

LOG = """\
2026-12-20T18:56:26.4537941Z 2026-12-20 18:56:26,453 [INFO]   Reserva automática de cochera — Parkalot
2026-12-20T18:56:26.4600000Z 2026-12-20 18:56:26,460 [INFO] Lanzando 7 sesiones paralelas: [255, 254, 256, 257, 252, 253, 258]
2026-12-20T18:59:07.2140000Z 2026-12-20 18:59:07,214 [INFO] Sesión iniciada ✓
2026-12-20T18:59:07.3000000Z 2026-12-20 18:59:07,300 [INFO] Buscando botón DETAILS para mañana (21st December)...
2026-12-20T18:59:15.6086263Z 2026-12-20 18:59:15,608 [INFO] [c256] DETAILS no disponible aún — reintentando en 3s...
2026-12-20T19:00:01.0620000Z 2026-12-20 19:00:01,062 [INFO] [c258] DETAILS clickeado — dentro del mapa ✓
2026-12-20T19:00:04.0000000Z 2026-12-20 19:00:04,000 [INFO] [WAITLIST] Snapshot 16:00:02.100→16:00:04.000 ARG | total: 30 | pre-reservadas: 7 | libres: 23 | sin_clasificar: 0
2026-12-20T19:00:04.0010000Z 2026-12-20 19:00:04,001 [INFO] [WAITLIST] Pre-reservadas: [103, 212, 213, 214, 276, 277, 278] (rangos: 103, 212-214, 276-278)
2026-12-20T19:00:10.9205876Z 2026-12-20 19:00:10,916 [INFO] [c257] ✅ RESERVE habilitado a las 16:00:10.916810 — cochera 257
2026-12-20T19:00:11.1660598Z 2026-12-20 19:00:11,165 [INFO] [c257] Click RESERVE ✓
2026-12-20T19:00:22.3045781Z 2026-12-20 19:00:22,304 [INFO] [c257] ✅ Reserva exitosa — Cochera 257
2026-12-20T19:00:22.3422949Z 2026-12-20 19:00:22,341 [INFO] [RESUMEN FINAL] ✅ Cochera: 257 | Prioritaria: SÍ | Vía: paralela | Fecha: 2026-12-21
"""


def test_rangos():
    assert rc._rangos([278, 212, 213, 214, 276, 277, 103]) == "103, 212-214, 276-278"
    assert rc._rangos([]) == "—"
    assert rc._rangos([5]) == "5"


def test_extract_steps_tiempos():
    st = gr.extract_steps(gr.parse_log_lines(LOG))
    assert st["apertura"] == datetime(2026, 12, 20, 19, 0, tzinfo=timezone.utc)
    assert round((st["click"] - st["reserve_on"]).total_seconds(), 3) == 0.249
    assert st["reserve_on_cochera"] == 257
    assert st["n_sesiones"] == 7
    assert st["n_details_reintentos"] == 1


def test_extract_waitlist():
    wl = gr.extract_waitlist(gr.parse_log_lines(LOG))
    assert wl["pre"] == 7 and wl["total"] == 30
    assert wl["rangos"] == "103, 212-214, 276-278"
    assert wl["lista"][0] == 103


def test_html_incluye_secciones():
    lines = gr.parse_log_lines(LOG)
    html = gr.build_html({"id": 1, "conclusion": "success"}, gr.extract_summary(lines), lines, {}, LOG,
                         [{"fecha": "2026-12-18", "pre": 5, "total": 30, "rangos": "212-214, 276-277"}])
    assert "Qué pasó hoy" in html
    assert "Pre-reservas" in html and "7 / 30" in html
    assert "212-214, 276-277" in html


def test_sin_waitlist():
    assert gr.extract_waitlist(gr.parse_log_lines("2026-12-20T19:00:00.000Z hola")) is None
