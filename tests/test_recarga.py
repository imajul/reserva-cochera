"""Tests de la recarga escalonada del mapa."""

import threading
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import reservar_cochera as rc
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

APERTURA = rc.TZ_ARG.localize(datetime(2026, 12, 23, 16, 0, 0))


def _seg(dt):
    return (dt - APERTURA).total_seconds()


def _turnos(turno, hasta):
    out, desde = [], APERTURA
    while True:
        prox = rc._proxima_recarga(turno, desde, APERTURA)
        if _seg(prox) > hasta:
            return out
        out.append(_seg(prox))
        desde = prox + timedelta(milliseconds=1)


def test_siete_sesiones_dan_una_recarga_cada_medio_segundo():
    n = len(rc.COCHERAS_PRIORIDAD)
    todos = sorted(t for i in range(n) for t in _turnos(i, rc.RECARGA_FIN_RAPIDA_SEG))
    assert todos[0] == rc.RECARGA_INICIO_SEG
    assert {round(b - a, 3) for a, b in zip(todos, todos[1:])} == {0.5}


def test_despues_de_la_fase_rapida_baja_el_ritmo():
    t = [x for x in _turnos(0, 45) if x > rc.RECARGA_FIN_RAPIDA_SEG]
    assert all(b - a == rc.RECARGA_PERIODO_LENTO_SEG for a, b in zip(t, t[1:]))


def test_nunca_devuelve_un_turno_pasado():
    desde = APERTURA + timedelta(seconds=9.2)
    assert rc._proxima_recarga(2, desde, APERTURA) >= desde


def _correr(habilitado, resultado, ausente=False, segundos=6):
    """Corre _reservar_en_detalle con reloj simulado; devuelve (ok, recargas)."""
    reloj = {"t": APERTURA + timedelta(seconds=3)}
    recargas = []
    page, btn = MagicMock(), MagicMock()
    page.locator.return_value.first = btn
    btn.is_enabled.side_effect = lambda: habilitado(recargas)
    if ausente:
        btn.wait_for.side_effect = PlaywrightTimeoutError("x")

    def dormir(s):
        reloj["t"] += timedelta(seconds=s)

    def recargar(*_):
        recargas.append(_seg(reloj["t"]))
        dormir(1.5)
        return True

    with patch.object(rc, "ahora_arg", lambda: reloj["t"]), \
         patch.object(rc.time, "sleep", dormir), \
         patch.object(rc, "_recargar_mapa", recargar), \
         patch.object(rc, "screenshot"), \
         patch.object(rc, "_not_available_visible", return_value=False), \
         patch.object(rc, "_color_sidebar", return_value="desconocido"), \
         patch.object(rc, "_click_y_verificar", return_value=True) as click:
        ok = rc._reservar_en_detalle(
            page, 255, "c255", resultado, threading.Lock(), APERTURA,
            APERTURA + timedelta(seconds=segundos), turno=0,
        )
    return ok, recargas, click


def test_recarga_y_reserva_si_el_boton_estaba_desactualizado():
    ok, recargas, click = _correr(lambda r: len(r) >= 1, {})
    assert ok and len(recargas) == 1 and click.call_count == 1


def test_no_recarga_si_reserve_ya_esta_habilitado():
    ok, recargas, _ = _correr(lambda r: True, {})
    assert ok and recargas == []


def test_no_recarga_mientras_otra_sesion_verifica():
    ok, recargas, click = _correr(lambda r: False, {"en_curso": True})
    assert not ok and recargas == [] and click.call_count == 0


def test_recarga_tambien_si_reserve_no_aparece():
    _, recargas, _ = _correr(lambda r: False, {}, ausente=True)
    assert recargas


def test_si_recargar_cierra_la_sesion_espera_a_los_20s():
    _, recargas, _ = _correr(lambda r: False, {"recarga_cara": True}, segundos=30)
    assert recargas and min(recargas) >= rc.RECARGA_FIN_RAPIDA_SEG
