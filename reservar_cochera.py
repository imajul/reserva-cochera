"""
Automatización de reserva de cochera en Parkalot.
Flujo:
  1. Arranca a las 15:55 ARG y espera hasta las 16:00
  2. Login
  3. Click en el SEGUNDO botón DETAILS (el del día siguiente)
  4. En el mapa, buscar cochera según orden de prioridad
  5. Click en la cochera → Click en RESERVE

Días de ejecución: domingo a jueves (para reservar lunes a viernes).
Orden de prioridad: 255 → 254 → 256 → 257 → primera disponible en la lista.
"""

import os
import sys
import time
import json
import logging
import threading
import urllib.request
import urllib.parse
from datetime import datetime, timedelta
import pytz
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# ─── Configuración ────────────────────────────────────────────────────────────
PARKALOT_URL    = "https://app.parkalot.io/#/client"
EMAIL           = os.environ.get("PARKALOT_EMAIL", "")
PASSWORD        = os.environ.get("PARKALOT_PASSWORD", "")


# Orden de prioridad de cocheras
COCHERAS_PRIORIDAD = [255, 254, 256, 257, 252, 253, 258]

# Días en que corre el script (para reservar el día siguiente hábil)
# Domingo=6, Lunes=0, Martes=1, Miércoles=2, Jueves=3
DIAS_EJECUCION  = {6, 0, 1, 2, 3}

TZ_ARG          = pytz.timezone("America/Argentina/Buenos_Aires")
HORA_APERTURA   = 16
MINUTO_APERTURA = 0
INTERVALO_REINTENTO_SEG = 5
TIMEOUT_ESPERA_MIN = 10

_log_filename = f"reserva_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(_log_filename, encoding="utf-8"),
    ]
)
log = logging.getLogger(__name__)


def ahora_arg() -> datetime:
    return datetime.now(TZ_ARG)

def enviar_whatsapp(mensaje: str):
    pass

def debe_ejecutar_hoy() -> bool:
    return ahora_arg().date().weekday() in DIAS_EJECUCION

def fecha_manana_str() -> str:
    return (ahora_arg().date() + timedelta(days=1)).strftime("%Y-%m-%d")

def esperar_hasta_previa_apertura():
    ahora = ahora_arg()
    apertura = ahora.replace(hour=HORA_APERTURA, minute=MINUTO_APERTURA, second=0, microsecond=0)
    pre_apertura = apertura - timedelta(seconds=60)
    if ahora < pre_apertura:
        espera_seg = (pre_apertura - ahora).total_seconds()
        log.info(f"Son las {ahora.strftime('%H:%M:%S')} ARG. Esperando hasta las {pre_apertura.strftime('%H:%M:%S')} ({int(espera_seg)}s)...")
        time.sleep(espera_seg)
    log.info("Entrando en modo de espera activa...")

_screenshot_counter = 0
_screenshot_lock = threading.Lock()

def screenshot(page, nombre: str):
    global _screenshot_counter
    with _screenshot_lock:
        _screenshot_counter += 1
        n = _screenshot_counter
    ts = ahora_arg().strftime("%H%M%S%f")[:12]
    path = f"{n:03d}_{nombre}_{ts}.png"
    try:
        page.screenshot(path=path, full_page=True)
        log.info(f"📸 Screenshot: {path}")
    except Exception as e:
        log.warning(f"No se pudo guardar screenshot {path}: {e}")


LOGIN_REINTENTOS   = 3
LOGIN_PAUSA_SEG    = 5

def login(page):
    log.info("Navegando a Parkalot...")
    page.goto(PARKALOT_URL, wait_until="networkidle")
    page.wait_for_timeout(2000)
    screenshot(page, "01_login_form")

    for intento in range(1, LOGIN_REINTENTOS + 1):
        if intento > 1:
            log.info(f"Reintentando login (intento {intento}/{LOGIN_REINTENTOS})...")
            page.goto(PARKALOT_URL, wait_until="networkidle")
            page.wait_for_timeout(1000)

        log.info("Iniciando sesión...")
        page.locator(
            "input[type='email'], input[name='email'], "
            "input[placeholder*='mail' i], input[formcontrolname='email']"
        ).first.fill(EMAIL)
        page.locator(
            "input[type='password'], input[formcontrolname='password']"
        ).first.fill(PASSWORD)
        page.locator(
            "button:has-text('LOG IN'), button:has-text('Log in'), "
            "button:has-text('Login'), button:has-text('Ingresar'), button[type='submit']"
        ).first.click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(2000)
        screenshot(page, f"0{intento + 1}_post_login")

        # Verificar que el login fue exitoso: el formulario debe desaparecer
        email_locator = page.locator(
            "input[type='email'], input[name='email'], "
            "input[placeholder*='mail' i], input[formcontrolname='email']"
        ).first
        try:
            email_locator.wait_for(state="hidden", timeout=3000)
            log.info("Sesión iniciada ✓")
            return
        except PlaywrightTimeoutError:
            # El formulario sigue visible — puede ser error transitorio del servidor
            error_texto = ""
            try:
                error_texto = page.locator(
                    "[class*='error' i], [class*='alert' i], [role='alert']"
                ).first.inner_text(timeout=1000).strip()
            except Exception:
                pass
            log.warning(
                f"Login intento {intento}/{LOGIN_REINTENTOS} falló"
                + (f": {error_texto}" if error_texto else " (formulario sigue visible)")
            )
            screenshot(page, f"0{intento + 1}_login_error")
            if intento < LOGIN_REINTENTOS:
                log.info(f"Esperando {LOGIN_PAUSA_SEG}s antes de reintentar...")
                time.sleep(LOGIN_PAUSA_SEG)

    raise RuntimeError(
        f"Login falló tras {LOGIN_REINTENTOS} intentos. "
        "Verificar credenciales o estado de Parkalot."
    )


def _ordinal_en(n: int) -> str:
    if 11 <= n % 100 <= 13:
        suffix = "TH"
    else:
        suffix = {1: "ST", 2: "ND", 3: "RD"}.get(n % 10, "TH")
    return f"{n}{suffix}"


def _corregir_fecha_si_necesario(page, prefix: str):
    """Garantiza que la página muestra el mapa de MAÑANA, nunca el de hoy.

    El script siempre reserva para el día siguiente. Si el usuario liberó su
    cochera hoy, Parkalot puede mostrar un DETAILS para hoy que, de clickearse,
    llevaría al mapa de hoy. Esta función detecta y corrige ese caso.
    """
    hoy    = ahora_arg().date()
    manana = hoy + timedelta(days=1)
    hoy_iso    = hoy.isoformat()
    manana_iso = manana.isoformat()

    # ── 1. Verificación por URL (más confiable) ───────────────────────────────
    url = page.url
    if manana_iso in url:
        log.info(f"Fecha correcta en URL: {manana_iso} ✓")
        return
    if hoy_iso in url:
        nueva_url = url.replace(hoy_iso, manana_iso)
        log.info(f"URL muestra hoy ({hoy_iso}) — corrigiendo a {manana_iso}...")
        page.goto(nueva_url, wait_until="domcontentloaded")
        page.wait_for_timeout(300)
        screenshot(page, f"{prefix}_fecha_corregida_url")
        log.info("Fecha corregida por URL ✓")
        return

    # ── 2. Verificación por texto de la página ────────────────────────────────
    hoy_ordinal    = _ordinal_en(hoy.day)
    manana_ordinal = _ordinal_en(manana.day)
    # Accept both full name ("SEPTEMBER") and 3-letter abbreviation ("SEP")
    hoy_mes_full   = hoy.strftime("%B").upper()
    manana_mes_full = manana.strftime("%B").upper()
    hoy_mes_abr    = hoy_mes_full[:3]
    manana_mes_abr = manana_mes_full[:3]
    hoy_mes        = hoy_mes_full
    manana_mes     = manana_mes_full

    def _contiene_fecha(textos_upper, ordinal, mes_full, mes_abr):
        return any(
            ordinal in t and (mes_full in t or mes_abr in t) for t in textos_upper
        )

    try:
        textos = page.locator(
            "h1, h2, h3, h4, h5, h6, "
            "[class*='title' i], [class*='header' i], [class*='date' i], "
            "[class*='Typography']"
        ).all_inner_texts()
        textos_upper = [t.upper() for t in textos]

        muestra_manana = _contiene_fecha(textos_upper, manana_ordinal, manana_mes_full, manana_mes_abr)
        muestra_hoy    = _contiene_fecha(textos_upper, hoy_ordinal, hoy_mes_full, hoy_mes_abr)

        if muestra_manana:
            log.info(f"Fecha correcta en página: {manana_ordinal} {manana_mes} ✓")
            return

        selectores_next = [
            "[data-testid='ChevronRightIcon']",
            "[data-testid='NavigateNextIcon']",
            "[data-testid='ArrowForwardIcon']",
            "button[aria-label*='next' i]",
            "button[aria-label*='siguiente' i]",
            "button[aria-label*='forward' i]",
        ]

        if muestra_hoy:
            log.warning(
                f"Página muestra HOY ({hoy_ordinal} {hoy_mes}) en lugar de mañana "
                f"({manana_ordinal} {manana_mes}) — avanzando..."
            )
        else:
            # No se detectó ninguna fecha conocida; avanzar igual por precaución.
            log.warning(
                f"No se pudo confirmar fecha en página. "
                f"Esperado: {manana_ordinal} {manana_mes}. Intentando avanzar al día siguiente..."
            )

        screenshot(page, f"{prefix}_fecha_incorrecta")
        for sel in selectores_next:
            try:
                btn = page.locator(sel).first
                if btn.count() > 0 and btn.is_visible(timeout=500):
                    btn.click()
                    page.wait_for_timeout(300)
                    screenshot(page, f"{prefix}_fecha_corregida")
                    log.info("Fecha avanzada al día siguiente ✓")
                    return
            except Exception:
                continue

        log.warning("No se encontró botón 'siguiente' — la fecha puede ser incorrecta.")
    except Exception as e:
        log.warning(f"No se pudo verificar fecha en página: {e}")


_RESERVAS_EXISTENTES_JS = """
() => {
    const out = [];
    for (const el of document.querySelectorAll('body *')) {
        if (el.children.length !== 0) continue;
        if ((el.textContent || '').trim().toLowerCase() !== 'booked') continue;
        let a = el;
        const ordRe = /(\\d{1,2})\\s*(st|nd|rd|th)\\b/i;
        while (a && !ordRe.test(a.innerText || '')) a = a.parentElement;
        if (!a) continue;
        const txt = a.innerText || '';
        const m = txt.match(ordRe);
        const m2 = txt.match(/(\\d+)\\s+booked/i);
        out.push({ord: (m[1] + m[2]).toLowerCase(), num: m2 ? +m2[1] : null});
    }
    return out;
}
"""


def reserva_existente_manana(page):
    """Si la home muestra la card de MAÑANA con 'NNN booked', devuelve NNN.

    Cuando la cuenta ya tiene reserva para mañana, Parkalot muestra esa card
    (con RELEASE) en vez del botón DETAILS: sin este chequeo el fallback
    buscaba DETAILS durante 5 minutos y el run terminaba en 'failure'
    aunque la cochera estuviera reservada (run 21/12, cochera 254).
    """
    manana_ordinal = _ordinal_en((ahora_arg().date() + timedelta(days=1)).day).lower()
    try:
        for r in page.evaluate(_RESERVAS_EXISTENTES_JS) or []:
            if r.get("ord") == manana_ordinal and r.get("num"):
                return int(r["num"])
    except Exception as e:
        log.debug(f"No se pudo verificar reserva existente: {e}")
    return None


def click_details_del_dia(page, intento: int = 0) -> bool:
    """Clickea el botón DETAILS de la card de MAÑANA. Nunca clickea el de hoy.

    Busca el botón DETAILS cuya card contenga el ordinal de mañana (ej. "4th").
    Si ese botón aún no existe (las reservas de mañana no abrieron), retorna False.
    """
    prefix = f"intento_{intento:02d}"
    manana = ahora_arg().date() + timedelta(days=1)
    manana_ordinal = _ordinal_en(manana.day).lower()   # e.g. "4th"

    log.info(f"Buscando botón DETAILS para mañana ({manana_ordinal} {manana.strftime('%B')})...")
    page.wait_for_timeout(300)
    screenshot(page, f"{prefix}_antes_details")

    try:
        page.wait_for_selector("text=DETAILS", timeout=8000)
    except PlaywrightTimeoutError:
        log.warning("No se encontró ningún botón DETAILS — reservas aún no habilitadas.")
        screenshot(page, f"{prefix}_sin_details")
        return False

    details_btns = page.get_by_text("DETAILS").all()
    log.info(f"Botones DETAILS visibles: {len(details_btns)}")

    # Buscar el DETAILS cuya card-ancestro contenga el ordinal de mañana
    for btn in details_btns:
        try:
            ancestor = btn.locator(
                f"xpath=ancestor::*[contains(., '{manana_ordinal}')][1]"
            )
            if ancestor.count() > 0:
                log.info(f"Botón DETAILS de mañana ({manana_ordinal}) encontrado ✓")
                screenshot(page, f"{prefix}_details_manana_ok")
                btn.click()
                page.wait_for_load_state("domcontentloaded")
                page.wait_for_timeout(500)
                screenshot(page, f"{prefix}_post_details")
                log.info("Click en DETAILS de mañana ✓")
                _corregir_fecha_si_necesario(page, prefix)
                return True
        except Exception as e:
            log.debug(f"Error verificando ancestro DETAILS: {e}")
            continue

    log.warning(
        f"Botón DETAILS para mañana ({manana_ordinal}) no disponible aún "
        f"— reservas de mañana no abiertas todavía."
    )
    screenshot(page, f"{prefix}_sin_details_manana")
    return False


def seleccionar_y_reservar_cochera(page, intento: int = 0, solo_cocheras: list = None) -> bool:
    prefix = f"intento_{intento:02d}"
    log.info("Obteniendo cocheras disponibles en la lista...")
    page.wait_for_timeout(300)
    screenshot(page, f"{prefix}_mapa")

    cocheras_disponibles = {}
    try:
        n_previo = -1
        for scroll_iter in range(10):
            todos = page.locator("button.MuiButtonBase-root:has(h6)").all()
            items_esta_iter = {}
            for item in todos:
                try:
                    box = item.bounding_box()
                    if box and box["width"] >= 150:
                        n = int(item.locator("h6").inner_text().strip())
                        items_esta_iter[n] = item
                except (ValueError, Exception):
                    continue

            cocheras_disponibles.update(items_esta_iter)
            log.info(f"  scroll iter {scroll_iter}: {len(items_esta_iter)} ítems en viewport → acumulado {sorted(cocheras_disponibles.keys())}")
            screenshot(page, f"{prefix}_scroll_{scroll_iter:02d}")

            if len(cocheras_disponibles) == n_previo:
                break
            n_previo = len(cocheras_disponibles)

            if all(p in cocheras_disponibles for p in COCHERAS_PRIORIDAD):
                log.info("Cocheras prioritarias localizadas — deteniendo scroll")
                break

            if items_esta_iter:
                list(items_esta_iter.values())[-1].scroll_into_view_if_needed()
                page.wait_for_timeout(200)

    except Exception as e:
        log.error(f"Error obteniendo lista de cocheras: {e}")
        screenshot(page, f"{prefix}_error_lista")
        return False

    if not cocheras_disponibles:
        log.warning("No hay cocheras disponibles en la lista.")
        screenshot(page, f"{prefix}_sin_cocheras")
        return False

    cocheras_ordenadas = sorted(cocheras_disponibles.keys())
    log.info(f"[ESTADO SIDEBAR] Cocheras visibles: {cocheras_ordenadas}")
    # Loguear estado individual de cada cochera prioritaria
    for cp in COCHERAS_PRIORIDAD:
        estado = "VISIBLE" if cp in cocheras_disponibles else "AUSENTE"
        log.info(f"[ESTADO SIDEBAR] Cochera {cp}: {estado}")
    screenshot(page, f"{prefix}_sidebar_completo")
    log.info(f"Cocheras en lista: {cocheras_ordenadas}")

    # ── Diagnóstico de prioridades ────────────────────────────────────────────
    prioridades_presentes = [c for c in COCHERAS_PRIORIDAD if c in cocheras_disponibles]
    prioridades_ausentes  = [c for c in COCHERAS_PRIORIDAD if c not in cocheras_disponibles]
    log.info(f"[DIAGNÓSTICO] Prioritarias en lista (aún visibles): {prioridades_presentes}")
    log.info(f"[DIAGNÓSTICO] Prioritarias ausentes (ya tomadas antes del fallback): {prioridades_ausentes}")
    log.info(f"[DIAGNÓSTICO] Total disponibles en lista: {len(cocheras_disponibles)}")

    if solo_cocheras is not None:
        cocheras_a_intentar = [c for c in solo_cocheras if c in cocheras_disponibles]
        if not cocheras_a_intentar:
            log.warning(f"Cocheras objetivo {solo_cocheras} no encontradas en la lista visible.")
            return False
    else:
        cocheras_a_intentar = [c for c in COCHERAS_PRIORIDAD if c in cocheras_disponibles]
        for c in sorted(cocheras_disponibles.keys()):
            if c not in cocheras_a_intentar:
                cocheras_a_intentar.append(c)
    log.info(f"Orden de intentos: {cocheras_a_intentar}")

    def _reubicar_cochera(num: int):
        """Busca cochera por número en el DOM actual (con scroll si hace falta)."""
        for scroll_iter in range(10):
            items = page.locator("button.MuiButtonBase-root:has(h6)").all()
            for item in items:
                try:
                    box = item.bounding_box()
                    if box and box["width"] >= 150 and int(item.locator("h6").inner_text().strip()) == num:
                        return item
                except Exception:
                    continue
            if not items:
                break
            items[-1].scroll_into_view_if_needed()
            page.wait_for_timeout(200)
        return None

    resultados_fallback = {}  # cochera_num → "tomada" | "no_encontrada" | "sin_reserve" | "rechazada" | "ok"

    for cochera_num in cocheras_a_intentar:
        log.info(f"[DECISIÓN] Intentando cochera {cochera_num} ({'prioritaria' if cochera_num in COCHERAS_PRIORIDAD else 'alternativa'})...")
        if not _buscar_y_clickear_cochera(page, cochera_num):
            log.warning(f"[DECISIÓN] Cochera {cochera_num}: no encontrada en sidebar — saltando")
            resultados_fallback[cochera_num] = "no_encontrada"
            continue
        screenshot(page, f"{prefix}_cochera_{cochera_num}_sel")
        color = _color_sidebar(page, cochera_num)
        log.info(f"[ESTADO SIDEBAR] Cochera {cochera_num} post-click: color={color}")

        reserve_btn = page.locator("button.MuiLoadingButton-root:has-text('Reserve')").first
        try:
            reserve_btn.wait_for(timeout=3000)
        except PlaywrightTimeoutError:
            log.warning(f"Cochera {cochera_num}: botón RESERVE no encontrado. Siguiente...")
            screenshot(page, f"{prefix}_cochera_{cochera_num}_sin_reserve")
            resultados_fallback[cochera_num] = "sin_reserve"
            continue

        if not reserve_btn.is_enabled():
            # Esperar brevemente por si el botón está deshabilitado de forma transitoria
            # al abrirse el panel de detalle. NO recargar la página: un page.reload()
            # destruye los elementos [data-item-index] del virtual scroll, impidiendo
            # encontrar cocheras en el resto de la iteración.
            log.info(f"Cochera {cochera_num}: RESERVE deshabilitado — esperando 2s...")
            screenshot(page, f"{prefix}_cochera_{cochera_num}_disabled")
            page.wait_for_timeout(2000)
            if not reserve_btn.is_enabled():
                log.warning(f"Cochera {cochera_num}: RESERVE sigue deshabilitado — ya reservada. Siguiente...")
                screenshot(page, f"{prefix}_cochera_{cochera_num}_ocupada")
                resultados_fallback[cochera_num] = "tomada"
                continue

        log.info(f"Cochera {cochera_num} disponible — reservando...")
        screenshot(page, f"{prefix}_pre_reserve_{cochera_num}")
        reserve_btn.click()
        log.info("Click en RESERVE ✓")

        try:
            page.wait_for_load_state("domcontentloaded", timeout=10000)
        except PlaywrightTimeoutError:
            pass
        page.wait_for_timeout(3000)
        screenshot(page, f"{prefix}_post_reserve_{cochera_num}")

        try:
            confirm = page.locator(
                "button:has-text('Confirm'), button:has-text('OK'), "
                "button:has-text('Yes'), button:has-text('Aceptar')"
            ).first
            confirm.wait_for(timeout=3000)
            confirm.click()
            page.wait_for_timeout(1500)
            screenshot(page, f"{prefix}_confirmacion_{cochera_num}")
            log.info("Confirmación adicional aceptada ✓")
        except PlaywrightTimeoutError:
            pass

        screenshot(page, "resultado_reserva")

        for texto_fallo in ("Not available", "Failed"):
            try:
                page.locator(f"text={texto_fallo}").first.wait_for(
                    state="visible", timeout=1500
                )
                log.warning(f"Cochera {cochera_num}: '{texto_fallo}' — reserva rechazada. Siguiente...")
                screenshot(page, f"{prefix}_rechazo_{cochera_num}")
                resultados_fallback[cochera_num] = "rechazada_servidor"
                break
            except PlaywrightTimeoutError:
                pass
        else:
            resultados_fallback[cochera_num] = "ok"
            log.info(f"✅ Reserva exitosa — Cochera {cochera_num}")
            es_prioritaria = cochera_num in COCHERAS_PRIORIDAD
            log.info(f"[RESUMEN FINAL] ✅ Cochera: {cochera_num} | Prioritaria: {'SÍ' if es_prioritaria else 'NO'} | Vía: fallback | Fecha: {fecha_manana_str()}")
            enviar_whatsapp(
                f"✅ Cochera {cochera_num} reservada para el {fecha_manana_str()} 🚗"
            )
            return True

    # Resumen de lo intentado en fallback
    tomadas       = [c for c, r in resultados_fallback.items() if r == "tomada"]
    no_encontradas = [c for c, r in resultados_fallback.items() if r == "no_encontrada"]
    rechazadas    = [c for c, r in resultados_fallback.items() if r == "rechazada_servidor"]
    log.warning(f"[DIAGNÓSTICO] Fallback exhausto — tomadas: {tomadas}, no_encontradas: {no_encontradas}, rechazadas_servidor: {rechazadas}")
    log.warning("Se intentaron todas las cocheras disponibles — todas ocupadas.")
    screenshot(page, f"{prefix}_todas_ocupadas")
    return False


_SCROLL_CONTAINER_JS = """
() => {
    // Encuentra el contenedor scroll de la lista virtual Virtuoso
    const item = document.querySelector('[data-item-index]');
    if (!item) return null;
    let el = item.parentElement;
    while (el) {
        const cs = window.getComputedStyle(el);
        if (cs.overflowY === 'auto' || cs.overflowY === 'scroll' ||
            cs.overflow === 'auto' || cs.overflow === 'scroll') {
            return el.scrollHeight;
        }
        el = el.parentElement;
    }
    return null;
}
"""

_SCROLL_TO_JS = """
(pos) => {
    const item = document.querySelector('[data-item-index]');
    if (!item) return;
    let el = item.parentElement;
    while (el) {
        const cs = window.getComputedStyle(el);
        if (cs.overflowY === 'auto' || cs.overflowY === 'scroll' ||
            cs.overflow === 'auto' || cs.overflow === 'scroll') {
            el.scrollTop = pos;
            return;
        }
        el = el.parentElement;
    }
}
"""


def _buscar_y_clickear_cochera(page, cochera_num: int) -> bool:
    """Encuentra la cochera por número en la lista virtual del sidebar y la clickea.

    La lista usa Virtuoso (virtual scroll): solo los items visibles están en el DOM.
    Primero intenta un selector directo; si no está renderizado, scrollea el
    contenedor virtual en pasos hasta encontrarla.
    """
    def _intentar_click():
        btn = page.locator("button.MuiCardActionArea-root").filter(
            has=page.locator(f"h6:text-is('{cochera_num}')")
        ).first
        if btn.count() > 0:
            btn.scroll_into_view_if_needed()
            btn.click()
            page.wait_for_timeout(300)
            return True
        return False

    try:
        # Intento directo (item ya renderizado en el viewport actual)
        if _intentar_click():
            return True

        # Item no visible: scrollear el contenedor virtual en pasos de 400px
        scroll_height = page.evaluate(_SCROLL_CONTAINER_JS)
        if scroll_height is None:
            log.warning(f"Cochera {cochera_num}: no se encontró scroll container")
            return False

        pos = 0
        step = 400
        while pos <= scroll_height:
            page.evaluate(_SCROLL_TO_JS, pos)
            page.wait_for_timeout(150)
            if _intentar_click():
                return True
            pos += step

    except Exception as e:
        log.warning(f"Cochera {cochera_num}: error buscando en sidebar — {e}")

    log.warning(f"Cochera {cochera_num} no encontrada en el sidebar")
    return False


_COLOR_JS = """
(el) => {
    // La barra de color está en el div con opacity:0.72 dentro del MuiCollapse expandido.
    // Su atributo inline `background` contiene el color real de la cochera.
    const bar = el.querySelector('.MuiCollapse-entered [style*="opacity: 0.72"]') ||
                el.querySelector('[style*="opacity: 0.72"]');
    if (!bar) return 'negro';
    const bg = bar.style.background || bar.style.backgroundColor || '';
    const m = bg.match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)/);
    if (!m) return 'negro';
    const [r, g, b] = [+m[1], +m[2], +m[3]];
    if (r > 150 && r > g * 1.5 && r > b * 1.5) return 'rojo';
    if (g > 120 && g > r * 1.2 && g > b * 0.9) return 'verde';
    return 'negro';
}
"""


def _not_available_visible(page) -> bool:
    """True si la card expandida muestra 'Not available' (cochera ya tomada)."""
    try:
        return page.locator("text=Not available").first.is_visible()
    except Exception:
        return False


def _color_sidebar(page, cochera_num: int) -> str:
    """Detecta el color del item expandido en el sidebar (post-click).
    El color solo aparece cuando el item está expandido (MuiCollapse-entered)."""
    try:
        btn = page.locator("button.MuiCardActionArea-root").filter(
            has=page.locator(f"h6:text-is('{cochera_num}')")
        ).first
        if btn.count() > 0:
            return page.evaluate(_COLOR_JS, btn)
    except Exception:
        pass
    return "desconocido"


VERIF_TIMEOUT_SEG = 6.0      # máximo esperando un resultado tras el click
VERIF_MIN_REHABILITADO = 1.0  # RESERVE habilitado antes de esto puede ser el estado previo al click


def _click_y_verificar(page, reserve_btn, num: int, prefix: str) -> bool:
    """Clickea RESERVE y espera la PRIMERA señal de resultado (sin esperas fijas).

    Éxito:   aparece 'Booked for you' o el botón RELEASE.
    Rechazo: aparece 'Not available' / 'Failed', o RESERVE vuelve a habilitarse.
    Si en VERIF_TIMEOUT_SEG no hay señal: criterio anterior (RESERVE habilitado → rechazo).
    """
    t_click = ahora_arg()
    log.info(f"[{prefix}] ✅ RESERVE habilitado a las {t_click.strftime('%H:%M:%S.%f')} — cochera {num}")
    reserve_btn.click()
    log.info(f"[{prefix}] Click RESERVE ✓")

    exito = [page.get_by_text("Booked for you").first,
             page.locator("button:has-text('Release')").first]
    fallos = [("Not available", page.locator("text=Not available").first),
              ("Failed", page.locator("text=Failed").first)]
    confirm = page.locator(
        "button:has-text('Confirm'), button:has-text('OK'), "
        "button:has-text('Yes'), button:has-text('Aceptar')"
    ).first
    btn = page.locator("button.MuiLoadingButton-root:has-text('Reserve')").first

    def _visible(loc) -> bool:
        try:
            return loc.is_visible()
        except Exception:
            return False

    while (ahora_arg() - t_click).total_seconds() < VERIF_TIMEOUT_SEG:
        for texto, loc in fallos:
            if _visible(loc):
                log.warning(f"[{prefix}] ⚠️ '{texto}' detectado — reserva rechazada por servidor "
                            f"(+{(ahora_arg() - t_click).total_seconds():.2f}s)")
                screenshot(page, f"{prefix}_rechazo_{num}")
                return False
        if any(_visible(loc) for loc in exito):
            log.info(f"[{prefix}] Confirmación 'Booked for you'/RELEASE "
                     f"(+{(ahora_arg() - t_click).total_seconds():.2f}s)")
            screenshot(page, f"{prefix}_post_reserve_{num}")
            log.info(f"[{prefix}] ✅ Reserva exitosa — Cochera {num}")
            return True
        if _visible(confirm):
            try:
                confirm.click()
                log.info(f"[{prefix}] Confirmación aceptada ✓")
            except Exception:
                pass
        if (ahora_arg() - t_click).total_seconds() >= VERIF_MIN_REHABILITADO:
            try:
                if _visible(btn) and btn.is_enabled():
                    log.warning(f"[{prefix}] ⚠️ RESERVE volvió habilitado — reserva rechazada por el servidor")
                    screenshot(page, f"{prefix}_fallo_verificacion_{num}")
                    return False
            except Exception:
                pass
        time.sleep(0.1)

    # Sin señal clara: criterio anterior.
    screenshot(page, f"{prefix}_resultado_{num}")
    try:
        if _visible(btn) and btn.is_enabled():
            log.warning(f"[{prefix}] ⚠️ Sin confirmación y RESERVE habilitado — se asume rechazo")
            return False
    except Exception:
        pass
    log.info(f"[{prefix}] ✅ Reserva exitosa — Cochera {num} (sin 'Booked for you'; RESERVE no rehabilitado)")
    return True


# ─── Recarga escalonada ──────────────────────────────────────────────────────
# Si nadie más reserva, el mapa abierto no se entera de la apertura y RESERVE queda
# gris aunque la cochera esté libre (run 23/12: 90s perdidos en las 7 sesiones).
# Cada sesión recarga en su propio turno: con 7 sesiones hay una página recién
# cargada cada 0.5s mientras las demás siguen vigilando.
RECARGA_INICIO_SEG       = 4.0   # primer turno, desde la apertura
RECARGA_DESFASE_SEG      = 0.5   # separación entre sesiones
RECARGA_PERIODO_SEG      = 3.5   # cada cuánto recarga una misma sesión
RECARGA_FIN_RAPIDA_SEG   = 20.0  # RESERVE se habilita entre :10 y :16; después, más lento
RECARGA_PERIODO_LENTO_SEG = 7.0
RECARGA_VIGILANCIA_MIN_SEG = 1.0  # mínimo mirando el botón entre dos recargas

_SELECTOR_LISTA = "button.MuiCardActionArea-root h6"
_SELECTOR_EMAIL = "input[type='email'], input[name='email'], input[formcontrolname='email']"


def _proxima_recarga(turno: int, desde, apertura_dt):
    """Primer turno de recarga de la sesión `turno` que no sea anterior a `desde`."""
    seg = RECARGA_INICIO_SEG + RECARGA_DESFASE_SEG * turno
    minimo = (desde - apertura_dt).total_seconds()
    while seg < minimo:
        seg += RECARGA_PERIODO_SEG if seg < RECARGA_FIN_RAPIDA_SEG else RECARGA_PERIODO_LENTO_SEG
    return apertura_dt + timedelta(seconds=seg)


def _probar_recarga(page, prefix: str, resultado: dict, lock: threading.Lock) -> None:
    """Antes de la apertura, comprueba que recargar no cierra la sesión.

    Si la cierra, cada recarga costaría un login (~6s sin vigilar el botón): se marca
    `recarga_cara` y las sesiones no recargan hasta pasada la ventana normal de apertura.
    """
    apertura_dt = ahora_arg().replace(
        hour=HORA_APERTURA, minute=MINUTO_APERTURA, second=0, microsecond=0)
    if (apertura_dt - ahora_arg()).total_seconds() < 25:
        return
    try:
        page.reload(wait_until="networkidle", timeout=8000)
        page.wait_for_timeout(1500)
        if not page.locator(_SELECTOR_EMAIL).first.is_visible():
            log.info(f"[RECARGA] [{prefix}] Prueba previa: la sesión sobrevive a la recarga ✓")
            return
    except Exception as e:
        log.warning(f"[RECARGA] [{prefix}] Prueba previa falló: {e}")
        return
    log.warning(f"[RECARGA] [{prefix}] Prueba previa: recargar cierra la sesión — "
                f"no se recarga hasta +{RECARGA_FIN_RAPIDA_SEG:.0f}s")
    with lock:
        resultado["recarga_cara"] = True
    login(page)


def _recargar_mapa(page, num: int, prefix: str) -> bool:
    """Recarga de verdad el mapa y vuelve a seleccionar la cochera `num`.

    Usa reload(): la URL lleva '#', y un goto() a la misma URL no recarga la página.
    Si la recarga no vuelve al mapa, entra de nuevo por login/DETAILS.
    """
    t0 = ahora_arg()
    try:
        page.reload(wait_until="domcontentloaded", timeout=8000)
        page.locator(
            f"{_SELECTOR_LISTA}, {_SELECTOR_EMAIL}, :text('DETAILS')"
        ).first.wait_for(state="visible", timeout=6000)
        if page.locator(_SELECTOR_LISTA).count() == 0:
            # El login puede verse un instante mientras se restaura la sesión.
            try:
                page.locator(f"{_SELECTOR_LISTA}, :text('DETAILS')").first.wait_for(
                    state="visible", timeout=1500)
            except PlaywrightTimeoutError:
                pass
        if page.locator(_SELECTOR_LISTA).count() == 0:
            log.warning(f"[RECARGA] [{prefix}] La recarga no volvió al mapa — reingresando")
            if page.locator(_SELECTOR_EMAIL).count() > 0:
                login(page)
            if not click_details_del_dia(page, 900):
                return False
            page.wait_for_selector(_SELECTOR_LISTA, timeout=6000)
        ok = _buscar_y_clickear_cochera(page, num)
    except Exception as e:
        log.warning(f"[RECARGA] [{prefix}] Error recargando el mapa: {e}")
        return False
    btn = page.locator("button.MuiLoadingButton-root:has-text('Reserve')").first
    try:
        estado = "ausente" if btn.count() == 0 else ("HABILITADO" if btn.is_enabled() else "deshabilitado")
    except Exception:
        estado = "desconocido"
    log.info(
        f"[RECARGA] [{prefix}] Cochera {num}: iniciada {t0.strftime('%H:%M:%S.%f')[:-3]}, "
        f"duró {(ahora_arg() - t0).total_seconds():.2f}s → RESERVE {estado}"
    )
    return ok


def _reservar_en_detalle(page, num: int, prefix: str, resultado: dict, lock: threading.Lock,
                          apertura_dt, deadline_global, turno: int = 0) -> bool:
    """
    Con la cochera `num` ya seleccionada en el mapa, polling del botón RESERVE.

    - Verde (enabled)  → reserva y retorna True
    - Negro (disabled) → espera; chequea sidebar cada 2s para detectar rojo
    - Sidebar roja o RESERVE ausente post-apertura → retorna False inmediatamente
    - Sigue sin habilitarse → recarga el mapa en su turno (ver _proxima_recarga)
    """
    proxima_recarga = _proxima_recarga(turno, ahora_arg(), apertura_dt)
    ultimo_screenshot_negro = None
    ultimo_check_sidebar = None

    while ahora_arg() <= deadline_global:
        with lock:
            if resultado.get("reservado"):
                return False
            no_recargar = resultado.get("en_curso") or (
                resultado.get("recarga_cara")
                and ahora_arg() < apertura_dt + timedelta(seconds=RECARGA_FIN_RAPIDA_SEG)
            )

        reserve_btn = page.locator("button.MuiLoadingButton-root:has-text('Reserve')").first
        try:
            reserve_btn.wait_for(timeout=100)

            if reserve_btn.is_enabled():
                # Reclamar el intento dentro del lock. Mientras una sesión verifica
                # (en_curso), las demás NO clickean pero siguen vivas: si la reserva
                # se rechaza, retoman al instante en vez de haber abandonado.
                with lock:
                    if resultado.get("reservado"):
                        return False
                    if resultado.get("en_curso"):
                        ocupado = True
                    else:
                        ocupado = False
                        resultado["en_curso"] = True
                        resultado["cochera"] = num
                if ocupado:
                    time.sleep(0.05)
                    continue
                try:
                    ok = _click_y_verificar(page, reserve_btn, num, prefix)
                except Exception as e:
                    log.warning(f"[{prefix}] Error verificando reserva de {num}: {e}")
                    ok = False
                with lock:
                    resultado["en_curso"] = False
                    if ok:
                        resultado["reservado"] = True
                    else:
                        resultado["cochera"] = None
                return ok
            else:
                # Negro: captura cada 1s y verificar sidebar cada 2s para detectar rojo
                now = ahora_arg()
                if ultimo_screenshot_negro is None or (now - ultimo_screenshot_negro).total_seconds() >= 1:
                    ts = now.strftime('%H%M%S%f')
                    screenshot(page, f"{prefix}_negro_{num}_{ts}")
                    ultimo_screenshot_negro = now
                if now >= apertura_dt:
                    # Una cochera tomada muestra "Not available" en el bloque horario de
                    # la card expandida (y NO tiene barra de color): sin este chequeo la
                    # sesión esperaba hasta el deadline sobre una cochera ocupada
                    # mientras otras seguían libres (run 21/12: 255 tomada, 254 libre).
                    if _not_available_visible(page):
                        log.info(f"[{prefix}] Cochera {num}: 'Not available' — tomada por otro, siguiente")
                        screenshot(page, f"{prefix}_tomada_{num}")
                        return False
                    if ultimo_check_sidebar is None or (now - ultimo_check_sidebar).total_seconds() >= 2:
                        color = _color_sidebar(page, num)
                        ultimo_check_sidebar = now
                        if color == 'rojo':
                            log.info(f"[{prefix}] Cochera {num}: sidebar roja — tomada por otro, siguiente")
                            screenshot(page, f"{prefix}_roja_{num}")
                            return False
                    # Mientras otra sesión verifica su reserva no se recarga.
                    if now >= proxima_recarga and not no_recargar:
                        _recargar_mapa(page, num, prefix)
                        proxima_recarga = _proxima_recarga(
                            turno, ahora_arg() + timedelta(seconds=RECARGA_VIGILANCIA_MIN_SEG), apertura_dt
                        )
                        continue
                time.sleep(0.1)

        except PlaywrightTimeoutError:
            # RESERVE desapareció: chequear sidebar para confirmar si es rojo
            now = ahora_arg()
            if now >= apertura_dt:
                if _not_available_visible(page):
                    log.info(f"[{prefix}] Cochera {num}: RESERVE ausente + 'Not available' — tomada, siguiente")
                    screenshot(page, f"{prefix}_tomada_{num}")
                    return False
                color = _color_sidebar(page, num)
                if color == 'rojo':
                    log.info(f"[{prefix}] Cochera {num}: RESERVE ausente + sidebar roja — tomada, siguiente")
                    screenshot(page, f"{prefix}_roja_{num}")
                    return False
                if now >= proxima_recarga and not no_recargar:
                    _recargar_mapa(page, num, prefix)
                    proxima_recarga = _proxima_recarga(
                        turno, ahora_arg() + timedelta(seconds=RECARGA_VIGILANCIA_MIN_SEG), apertura_dt
                    )
                    continue
            time.sleep(0.1)

    log.warning(f"[{prefix}] Cochera {num}: deadline global expirado")
    screenshot(page, f"{prefix}_timeout_{num}")
    return False


def _sesion_cochera(cochera_num: int, resultado: dict, lock: threading.Lock) -> None:
    """
    Flujo por sesión:
      1. Login
      2. Click DETAILS en cuanto esté disponible (sin espera fija)
      3. Para cada cochera en orden de prioridad (empezando por cochera_num):
         - Rojo en sidebar → saltar
         - Negro o verde → clickear y monitorear RESERVE:
             * Verde → reservar inmediatamente
             * Negro → esperar hasta que se habilite
             * Ausente >20s post-apertura → cochera tomada, siguiente
    """
    prefix = f"c{cochera_num}"
    esperar_hasta_previa_apertura()
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"]
        )
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},
            locale="es-AR",
            timezone_id="America/Argentina/Buenos_Aires"
        )
        page = context.new_page()
        try:
            login(page)
            _probar_recarga(page, prefix, resultado, lock)

            # ── 1. Click DETAILS en cuanto aparezca ──────────────────────────
            url_mapa = None
            intento_details = 0
            while url_mapa is None:
                with lock:
                    if resultado.get("reservado"):
                        return
                intento_details += 1
                if click_details_del_dia(page, intento_details):
                    url_mapa = page.url
                    log.info(f"[{prefix}] DETAILS clickeado — dentro del mapa ✓")
                else:
                    log.info(f"[{prefix}] DETAILS no disponible aún — reintentando en 3s...")
                    time.sleep(3)
                    page.goto(PARKALOT_URL, wait_until="networkidle")
                    page.wait_for_timeout(1000)

            # Deadline global: apertura + 45s. RESERVE se habilita entre :10 y :16 y la
            # reserva paralela más lenta registrada terminó a los 35s. Si a los 45s no
            # hubo resultado, el mapa quedó desactualizado o las cocheras están tomadas:
            # conviene pasar cuanto antes al fallback, que carga el mapa de nuevo.
            apertura_dt = ahora_arg().replace(
                hour=HORA_APERTURA, minute=MINUTO_APERTURA, second=0, microsecond=0
            )
            deadline_global = apertura_dt + timedelta(seconds=45)

            # ── 2. Iterar cocheras: esta sesión arranca con cochera_num ───────
            otras = [c for c in COCHERAS_PRIORIDAD if c != cochera_num]
            cocheras_a_intentar = [cochera_num] + otras

            for num in cocheras_a_intentar:
                with lock:
                    if resultado.get("reservado"):
                        return

                if ahora_arg() > deadline_global:
                    log.warning(f"[{prefix}] Deadline global expirado — fin de sesión")
                    break

                # ── 2a. Clickear cochera directamente ────────────────────────
                # El color solo es visible DESPUÉS de expandir el item (click),
                # por lo que el chequeo pre-click siempre devolvía "desconocido".
                # El estado real (verde/negro/rojo) se detecta en _reservar_en_detalle.
                log.info(f"[DECISIÓN] [{prefix}] Intentando cochera {num} ({'prioritaria' if num in COCHERAS_PRIORIDAD else 'alternativa'})...")
                screenshot(page, f"{prefix}_pre_click_{num}")
                if not _buscar_y_clickear_cochera(page, num):
                    log.warning(f"[{prefix}] Cochera {num} no encontrada — siguiente")
                    continue
                screenshot(page, f"{prefix}_post_click_{num}")

                # ── 2c. Monitorear RESERVE ────────────────────────────────────
                reservado = _reservar_en_detalle(
                    page, num, prefix, resultado, lock, apertura_dt, deadline_global,
                    turno=COCHERAS_PRIORIDAD.index(cochera_num),
                )
                if reservado:
                    return

                # Cochera tomada o deadline: volver al mapa e intentar siguiente
                if url_mapa:
                    page.goto(url_mapa, wait_until="domcontentloaded")
                    page.wait_for_timeout(500)

            log.warning(f"[{prefix}] ❌ Todas las cocheras agotadas")
            screenshot(page, f"{prefix}_sin_resultado")

        except Exception as e:
            log.exception(f"[{prefix}] Error inesperado: {e}")
            try:
                screenshot(page, f"{prefix}_error")
            except Exception:
                pass
        finally:
            browser.close()


# ─── Observador de pre-reservas (waitlist) ───────────────────────────────────
# Sesión extra, de sólo lectura: entra al mapa apenas aparece DETAILS (16:00:0x),
# antes de que RESERVE se habilite para nadie (~16:00:10), y lee el color de la
# barra de cada cochera en el sidebar. Lo que ya está rojo en ese momento no pudo
# reservarse a mano → fue pre-asignado (waitlist del mediodía o fija).
# Nunca clickea cocheras ni RESERVE; cualquier error se loguea y se ignora.
OBSERVADOR_WAITLIST = os.environ.get("OBSERVADOR_WAITLIST", "1") != "0"

_SNAPSHOT_SIDEBAR_JS = """
async (stepMs) => {
    stepMs = stepMs || 120;
    const sleep = ms => new Promise(r => setTimeout(r, ms));
    const parseRgb = s => {
        const m = (s || '').match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)(?:,\\s*([\\d.]+))?/);
        if (!m) return null;
        if (m[4] !== undefined && +m[4] === 0) return null;
        return [+m[1], +m[2], +m[3]];
    };
    const clasificar = rgb => {
        if (!rgb) return 'desconocido';
        const [r, g, b] = rgb;
        if (r > 150 && r > g * 1.5 && r > b * 1.3) return 'rojo';
        if (g > 120 && g > r * 1.2 && g > b * 0.9) return 'verde';
        if (b > r * 1.15 && b > 90) return 'azul';
        return 'otro';
    };
    const leerCard = btn => {
        const h6 = btn.querySelector('h6');
        if (!h6) return null;
        const num = parseInt(h6.textContent.trim(), 10);
        if (isNaN(num)) return null;
        const p = btn.querySelector('p, .MuiTypography-body2, .MuiTypography-body1');
        const zona = p ? p.textContent.trim() : '';
        const root = btn.closest('[data-item-index]') || btn.parentElement || btn;
        // La barra de estado es un div fino (≤8px) y ancho al pie de la card.
        let color = null, raw = '';
        for (const el of root.querySelectorAll('*')) {
            const r = el.getBoundingClientRect();
            if (r.height > 0 && r.height <= 8 && r.width >= 100) {
                const bg = el.style.background || el.style.backgroundColor ||
                           getComputedStyle(el).backgroundColor;
                const rgb = parseRgb(bg);
                if (rgb) { color = rgb; raw = bg; break; }
            }
        }
        if (!color) {
            const bar = root.querySelector('[style*="opacity: 0.72"]');
            if (bar) { raw = bar.style.background || bar.style.backgroundColor || ''; color = parseRgb(raw); }
        }
        return {num, zona, estado: clasificar(color), raw: (raw || '').slice(0, 40)};
    };

    const item = document.querySelector('[data-item-index]');
    let cont = item ? item.parentElement : null;
    while (cont) {
        const cs = getComputedStyle(cont);
        if (['auto', 'scroll'].includes(cs.overflowY) || ['auto', 'scroll'].includes(cs.overflow)) break;
        cont = cont.parentElement;
    }
    const vistos = {};
    const posDe = {};
    const recolectar = () => {
        document.querySelectorAll('button.MuiCardActionArea-root').forEach(btn => {
            const c = leerCard(btn);
            if (c && !(c.num in posDe) && cont) posDe[c.num] = cont.scrollTop;
            if (c && !(c.num in vistos && vistos[c.num].estado !== 'desconocido')) vistos[c.num] = c;
        });
    };
    if (cont) cont.scrollTop = 0;
    await sleep(150);
    recolectar();
    if (cont) {
        for (let pos = 0; pos <= cont.scrollHeight + 400; pos += 350) {
            cont.scrollTop = pos;
            await sleep(stepMs);
            recolectar();
        }
        // Dejar la lista posicionada en las prioritarias (252-258): el chequeo
        // de verde mira solo las cards renderizadas. Con scrollTop=0 la lista
        // virtual quedaba vacía y el verde nunca se detectaba (run 21/12).
        const destino = [255, 254, 256, 257, 252, 253, 258].find(n => n in posDe);
        cont.scrollTop = destino !== undefined ? posDe[destino] : 0;
        cont.dispatchEvent(new Event('scroll'));
        await sleep(200);
    }
    return Object.values(vistos);
}
"""


# Chequeo barato (sin scroll): ¿alguna card renderizada tiene la barra verde?
# Las cocheras pasan de azul (no reservable) a verde en el instante de apertura;
# la asignación de la waitlist ocurre en ese mismo instante (~16:00:10).
_HAY_VERDE_JS = """
() => {
    const btns = document.querySelectorAll('button.MuiCardActionArea-root');
    if (!btns.length) return null;
    for (const btn of btns) {
        const root = btn.closest('[data-item-index]') || btn.parentElement || btn;
        for (const el of root.querySelectorAll('*')) {
            const r = el.getBoundingClientRect();
            if (r.height > 0 && r.height <= 8 && r.width >= 100) {
                const bg = el.style.background || el.style.backgroundColor || getComputedStyle(el).backgroundColor;
                const m = (bg || '').match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)/);
                if (m) {
                    const [r_, g, b] = [+m[1], +m[2], +m[3]];
                    if (g > 120 && g > r_ * 1.2 && g > b * 0.9) return true;
                    break;
                }
            }
        }
    }
    return false;
}
"""


_REPOSICIONAR_JS = """
() => {
    const item = document.querySelector('[data-item-index]');
    let el = item ? item.parentElement : null;
    while (el) {
        const cs = getComputedStyle(el);
        if (['auto', 'scroll'].includes(cs.overflowY) || ['auto', 'scroll'].includes(cs.overflow)) break;
        el = el.parentElement;
    }
    if (!el) return;
    el.scrollTop = Math.max(0, el.scrollTop - 1);
    el.dispatchEvent(new Event('scroll'));
}
"""


def _rangos(nums: list) -> str:
    """[211, 212, 213, 276] → '211-213, 276'"""
    nums = sorted(set(nums))
    if not nums:
        return "—"
    partes, ini, prev = [], nums[0], nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
            continue
        partes.append(f"{ini}-{prev}" if ini != prev else f"{ini}")
        ini = prev = n
    partes.append(f"{ini}-{prev}" if ini != prev else f"{ini}")
    return ", ".join(partes)


def _loguear_snapshot(cards: list, t_ini, t_fin, etiqueta: str = "entrada") -> list:
    """Loguea un snapshot y devuelve la lista de cocheras rojas."""
    rojas  = sorted(c["num"] for c in cards if c["estado"] == "rojo")
    libres = sorted(c["num"] for c in cards if c["estado"] in ("azul", "verde"))
    otras  = sorted(c["num"] for c in cards if c["estado"] not in ("rojo", "azul", "verde"))
    log.info(
        f"[WAITLIST] Snapshot[{etiqueta}] {t_ini.strftime('%H:%M:%S.%f')[:-3]}→{t_fin.strftime('%H:%M:%S.%f')[:-3]} ARG | "
        f"total: {len(cards)} | pre-reservadas: {len(rojas)} | libres: {len(libres)} | sin_clasificar: {len(otras)}"
    )
    log.info(f"[WAITLIST] Rojas[{etiqueta}]: {rojas} (rangos: {_rangos(rojas)})")
    log.info(f"[WAITLIST] Libres[{etiqueta}]: {libres}")
    if otras:
        crudos = {c["num"]: c["raw"] for c in cards if c["num"] in otras[:10]}
        log.info(f"[WAITLIST] Sin clasificar: {otras} — colores crudos: {crudos}")
    zonas = {}
    for c in cards:
        if c["estado"] == "rojo":
            zonas[c["zona"] or "?"] = zonas.get(c["zona"] or "?", 0) + 1
    if zonas:
        log.info(f"[WAITLIST] Rojas por zona[{etiqueta}]: {zonas}")
    return rojas


def _sesion_observador(resultado: dict, lock: threading.Lock) -> None:
    prefix = "obs"
    try:
        esperar_hasta_previa_apertura()
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
            context = browser.new_context(
                viewport={"width": 1440, "height": 900},
                locale="es-AR",
                timezone_id="America/Argentina/Buenos_Aires",
            )
            page = context.new_page()
            try:
                login(page)
                limite = ahora_arg().replace(
                    hour=HORA_APERTURA, minute=MINUTO_APERTURA, second=0, microsecond=0
                ) + timedelta(seconds=60)
                intento = 0
                while True:
                    if ahora_arg() > limite:
                        log.warning(f"[{prefix}] [WAITLIST] DETAILS no apareció a tiempo — sin snapshot")
                        return
                    intento += 1
                    if click_details_del_dia(page, 100 + intento):
                        break
                    time.sleep(3)
                    page.goto(PARKALOT_URL, wait_until="networkidle")
                    page.wait_for_timeout(1000)
                try:
                    page.wait_for_selector("button.MuiCardActionArea-root h6", timeout=5000)
                except PlaywrightTimeoutError:
                    pass
                apertura_dt = ahora_arg().replace(
                    hour=HORA_APERTURA, minute=MINUTO_APERTURA, second=0, microsecond=0
                )

                # 1) Entrada al mapa: lo rojo acá fue asignado ANTES de la apertura.
                t_ini = ahora_arg()
                cards = page.evaluate(_SNAPSHOT_SIDEBAR_JS, 120) or []
                t_fin = ahora_arg()
                screenshot(page, f"{prefix}_waitlist_entrada")
                rojas_entrada = _loguear_snapshot(cards, t_ini, t_fin, "entrada")

                # 2) Esperar el instante de apertura (barras azul → verde).
                #    La waitlist se asigna en ese mismo instante, antes de que nadie
                #    pueda clickear RESERVE: snapshot rápido apenas aparece el verde.
                t_verde = None
                limite_verde = apertura_dt + timedelta(seconds=40)
                vacios = 0
                while ahora_arg() <= limite_verde:
                    try:
                        hay = page.evaluate(_HAY_VERDE_JS)
                        if hay:
                            t_verde = ahora_arg()
                            break
                        if hay is None:
                            vacios += 1
                            if vacios % 20 == 1:
                                log.warning(f"[{prefix}] [WAITLIST] Sidebar sin cards renderizadas — reposicionando")
                                page.evaluate(_REPOSICIONAR_JS)
                    except Exception:
                        pass
                    time.sleep(0.05)
                if not t_verde:
                    log.warning(f"[{prefix}] [WAITLIST] No se detectó el verde de apertura — sin snapshot de apertura")
                    return
                log.info(f"[WAITLIST] Verde detectado a las {t_verde.strftime('%H:%M:%S.%f')[:-3]} ARG")
                page.wait_for_timeout(150)
                t_ini = ahora_arg()
                cards = page.evaluate(_SNAPSHOT_SIDEBAR_JS, 40) or []
                t_fin = ahora_arg()
                screenshot(page, f"{prefix}_waitlist_apertura")
                rojas_apertura = _loguear_snapshot(cards, t_ini, t_fin, "apertura")
                nuevas = sorted(set(rojas_apertura) - set(rojas_entrada))
                log.info(f"[WAITLIST] Asignadas en la apertura: {nuevas} (rangos: {_rangos(nuevas)})")

                # 3) 15s después: lo que se agregue son reservas manuales/bots.
                espera = (t_verde + timedelta(seconds=15) - ahora_arg()).total_seconds()
                if espera > 0:
                    time.sleep(espera)
                t_ini = ahora_arg()
                cards = page.evaluate(_SNAPSHOT_SIDEBAR_JS, 60) or []
                t_fin = ahora_arg()
                screenshot(page, f"{prefix}_waitlist_post")
                rojas_post = _loguear_snapshot(cards, t_ini, t_fin, "post15s")
                manuales = sorted(set(rojas_post) - set(rojas_apertura))
                log.info(f"[WAITLIST] Tomadas en los 15s siguientes: {manuales} (rangos: {_rangos(manuales)})")
            finally:
                browser.close()
    except Exception as e:
        log.warning(f"[{prefix}] [WAITLIST] Observador falló (no afecta la reserva): {e}")


def main():
    log.info("=" * 60)
    log.info("  Reserva automática de cochera — Parkalot")
    log.info("=" * 60)

    ahora = ahora_arg()
    log.info(f"Hora actual ARG: {ahora.strftime('%A %Y-%m-%d %H:%M:%S')}")

    if not debe_ejecutar_hoy():
        log.info(f"Hoy ({ahora.strftime('%A')}) no corresponde ejecutar. Finalizando.")
        sys.exit(0)

    log.info(f"Objetivo: reservar cochera para el {fecha_manana_str()}")
    log.info(f"Orden de prioridad: {COCHERAS_PRIORIDAD}")

    # ── Sesiones paralelas: una por cochera prioritaria ─────────────────────
    # Cada thread corre su propio browser con login independiente.
    # La primera que concrete la reserva gana; Parkalot rechaza las demás
    # porque la cuenta ya tiene una reserva activa.
    resultado = {}
    lock = threading.Lock()

    COCHERAS_PARALELAS = [255, 254, 256, 257, 252, 253, 258]
    log.info(f"Lanzando {len(COCHERAS_PARALELAS)} sesiones paralelas: {COCHERAS_PARALELAS}")

    threads = [
        threading.Thread(
            target=_sesion_cochera,
            args=(num, resultado, lock),
            name=f"sesion_c{num}",
            daemon=True,
        )
        for num in COCHERAS_PARALELAS
    ]
    obs = None
    if OBSERVADOR_WAITLIST:
        obs = threading.Thread(
            target=_sesion_observador, args=(resultado, lock), name="observador", daemon=True
        )
    for t in threads:
        t.start()
    if obs:
        obs.start()
    for t in threads:
        t.join()
    if obs:
        obs.join(timeout=30)

    reservado = resultado.get("reservado", False)
    cochera_ganadora = resultado.get("cochera")

    if reservado:
        es_prioritaria = cochera_ganadora in COCHERAS_PRIORIDAD
        log.info(f"[RESUMEN FINAL] ✅ Cochera: {cochera_ganadora} | Prioritaria: {'SÍ' if es_prioritaria else 'NO'} | Vía: paralela | Fecha: {fecha_manana_str()}")
        enviar_whatsapp(
            f"✅ Cochera {cochera_ganadora} reservada para el {fecha_manana_str()} 🚗"
        )
        log.info("Script finalizado correctamente.")
        return

    # ── Fallback: ninguna sesión paralela reservó ────────────────────────────
    log.warning("[DIAGNÓSTICO] Paralelas fallidas — todas las cocheras prioritarias (252-258) rechazadas o tomadas")
    log.warning("⚠️  Ninguna sesión paralela concretó reserva — iniciando fallback...")
    TIMEOUT_FALLBACK_MIN = 5
    intentos = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"]
        )
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},
            locale="es-AR",
            timezone_id="America/Argentina/Buenos_Aires"
        )
        page = context.new_page()
        try:
            login(page)
            url_mapa = None
            limite_fallback = ahora_arg() + timedelta(minutes=TIMEOUT_FALLBACK_MIN)

            while not reservado and ahora_arg() <= limite_fallback:
                intentos += 1
                log.info(f"[Fallback #{intentos} — {ahora_arg().strftime('%H:%M:%S')} ARG]")
                try:
                    screenshot(page, f"fallback_{intentos:03d}")
                    if url_mapa:
                        page.goto(url_mapa, wait_until="domcontentloaded")
                        page.wait_for_timeout(300)
                    else:
                        page.goto(PARKALOT_URL, wait_until="networkidle")
                        page.wait_for_timeout(300)
                        if click_details_del_dia(page, intentos):
                            url_mapa = page.url
                        else:
                            existente = reserva_existente_manana(page)
                            if existente:
                                log.info(f"✅ La cuenta ya tiene reservada la cochera {existente} para mañana")
                                screenshot(page, f"fallback_{intentos:03d}_reserva_existente")
                                es_prio = existente in COCHERAS_PRIORIDAD
                                log.info(f"[RESUMEN FINAL] ✅ Cochera: {existente} | Prioritaria: {'SÍ' if es_prio else 'NO'} | Vía: existente | Fecha: {fecha_manana_str()}")
                                reservado = True
                                break
                            time.sleep(INTERVALO_REINTENTO_SEG)
                            continue
                    reservado = seleccionar_y_reservar_cochera(page, intentos)
                except Exception as e:
                    log.warning(f"Error en fallback #{intentos}: {e}")
                    screenshot(page, f"fallback_{intentos:03d}_error")
                    url_mapa = None
                if not reservado:
                    time.sleep(1)

            if not reservado:
                log.error(f"❌ No se pudo reservar luego de {intentos} intentos de fallback.")
                screenshot(page, "error_reserva")
                enviar_whatsapp(
                    f"❌ No se pudo reservar cochera para el {fecha_manana_str()}. "
                    f"Revisá el log en GitHub Actions."
                )
                sys.exit(1)
            else:
                log.info("Script finalizado correctamente (vía fallback).")
        except Exception as e:
            log.exception(f"Error inesperado en fallback: {e}")
            try:
                screenshot(page, "error_reserva")
            except Exception:
                pass
            enviar_whatsapp(
                f"❌ Error inesperado al reservar cochera para el {fecha_manana_str()}. "
                f"Revisá el log en GitHub Actions."
            )
            sys.exit(1)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
