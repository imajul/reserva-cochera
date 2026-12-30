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
2026-12-20T19:00:04.0000000Z 2026-12-20 19:00:04,000 [INFO] [WAITLIST] Snapshot[entrada] 16:00:02.100→16:00:04.000 ARG | total: 30 | pre-reservadas: 6 | libres: 24 | sin_clasificar: 0
2026-12-20T19:00:04.0010000Z 2026-12-20 19:00:04,001 [INFO] [WAITLIST] Rojas[entrada]: [212, 213, 214, 276, 277, 278] (rangos: 212-214, 276-278)
2026-12-20T19:00:10.1000000Z 2026-12-20 19:00:10,100 [INFO] [WAITLIST] Verde detectado a las 16:00:10.100 ARG
2026-12-20T19:00:10.9000000Z 2026-12-20 19:00:10,900 [INFO] [WAITLIST] Snapshot[apertura] 16:00:10.250→16:00:10.900 ARG | total: 30 | pre-reservadas: 13 | libres: 17 | sin_clasificar: 0
2026-12-20T19:00:10.9010000Z 2026-12-20 19:00:10,901 [INFO] [WAITLIST] Rojas[apertura]: [208, 209, 212, 213, 214, 235, 236, 237, 238, 239, 276, 277, 278] (rangos: 208-209, 212-214, 235-239, 276-278)
2026-12-20T19:00:10.9020000Z 2026-12-20 19:00:10,902 [INFO] [WAITLIST] Asignadas en la apertura: [208, 209, 235, 236, 237, 238, 239] (rangos: 208-209, 235-239)
2026-12-20T19:00:25.5000000Z 2026-12-20 19:00:25,500 [INFO] [WAITLIST] Tomadas en los 15s siguientes: [253, 254, 255, 256, 257, 258] (rangos: 253-258)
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
    assert wl["pre"] == 13 and wl["total"] == 30
    assert wl["rangos"] == "208-209, 212-214, 235-239, 276-278"
    assert wl["snaps"]["entrada"]["rojas"] == 6
    assert wl["asignadas_apertura"][1] == "208-209, 235-239"
    assert wl["manuales"][0] == [253, 254, 255, 256, 257, 258]


def test_extract_waitlist_formato_viejo():
    log = ("2026-12-20T19:00:04.000Z 2026-12-20 19:00:04,000 [INFO] [WAITLIST] Snapshot 16:00:02.100→16:00:04.000 ARG "
           "| total: 30 | pre-reservadas: 7 | libres: 23 | sin_clasificar: 0\n"
           "2026-12-20T19:00:04.001Z 2026-12-20 19:00:04,001 [INFO] [WAITLIST] Pre-reservadas: [103, 212] (rangos: 103, 212)\n")
    wl = gr.extract_waitlist(gr.parse_log_lines(log))
    assert wl["pre"] == 7 and wl["lista"] == [103, 212]


def test_html_incluye_secciones():
    lines = gr.parse_log_lines(LOG)
    html = gr.build_html({"id": 1, "conclusion": "success"}, gr.extract_summary(lines), lines, {}, LOG,
                         [{"fecha": "2026-12-18", "pre": 5, "total": 30, "rangos": "212-214, 276-277"}])
    assert "Qué pasó hoy" in html
    assert "Pre-reservas" in html and "13 / 30" in html
    assert "Asignadas en la apertura" in html
    assert "212-214, 276-277" in html


def test_sin_waitlist():
    assert gr.extract_waitlist(gr.parse_log_lines("2026-12-20T19:00:00.000Z hola")) is None


def test_capturas_clave_exito():
    ruido = [f"{i:03d}_c255_negro_255_1600_{i}.png" for i in range(20, 150)]
    clave = ["151_c258_rechazo_258_160011570195.png", "168_c257_post_reserve_257_160013551439.png",
             "070_obs_waitlist_entrada_155959154000.png"]
    assert set(gr.select_key_screenshots(ruido + clave)) == set(clave)


def test_capturas_clave_respeta_maximo_y_conserva_ultimas():
    nombres = [f"{i:03d}_fallback_{i:03d}_error_160200000000.png" for i in range(1, 60)]
    nombres += [f"{i:03d}_c255_rechazo_255_160200000000.png" for i in range(60, 99)]
    nombres += ["099_error_reserva_160600000000.png"]
    sel = gr.select_key_screenshots(nombres)
    assert len(sel) <= gr.MAX_SCREENSHOTS
    assert "099_error_reserva_160600000000.png" in sel
    assert "098_c255_rechazo_255_160200000000.png" in sel


def test_capturas_clave_sin_coincidencias():
    nombres = [f"{i:03d}_01_login_form_155950620065.png" for i in range(1, 9)]
    assert gr.select_key_screenshots(nombres) == nombres[-3:]
    assert gr.select_key_screenshots([]) == []


def test_build_html_run_en_cola():
    """Un run en cola trae conclusion = null: el reporte se genera igual y lo dice."""
    run = {"id": 1, "status": "queued", "conclusion": None,
           "created_at": "2026-12-30T18:55:31Z", "html_url": "https://example.com"}
    html = gr.build_html(run, gr.extract_summary([]), [], {}, "")
    assert "sin terminar (queued)" in html
    assert "Run sin terminar" in html
    assert "Sin reserva" not in html
