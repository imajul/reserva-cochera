"""
Genera un reporte HTML desde un run de GitHub Actions del workflow "Reserva Automática Cochera".

Uso:
    python generar_reporte.py [--run-id NNNN] [--output reporte.html] [--gh-token TOKEN]

Si --run-id se omite, usa el run más reciente.
Si --output se omite, genera reporte_YYYY-MM-DD.html
"""

import os
import sys
import re
import json
import base64
import zipfile
import tempfile
import argparse
import subprocess
from pathlib import Path
from datetime import datetime, timezone, timedelta

REPO = "imajul/reserva-cochera"
WORKFLOW_NAME = "Reserva Automática Cochera"


# ─── GitHub API helpers ───────────────────────────────────────────────────────

def gh(path: str, token: str = None, binary: bool = False):
    """Call gh api and return parsed JSON (or raw bytes if binary=True)."""
    env = os.environ.copy()
    if token:
        env["GH_TOKEN"] = token
    cmd = ["gh", "api", path]
    result = subprocess.run(cmd, capture_output=True, env=env)
    if result.returncode != 0:
        raise RuntimeError(f"gh api {path} failed: {result.stderr.decode()}")
    if binary:
        return result.stdout
    return json.loads(result.stdout)


def get_latest_run_id(token: str = None) -> int:
    data = gh(f"repos/{REPO}/actions/runs", token=token)
    for run in data.get("workflow_runs", []):
        if run.get("name") == WORKFLOW_NAME:
            return run["id"]
    raise RuntimeError(f"No runs found for workflow '{WORKFLOW_NAME}'")


def get_run_info(run_id: int, token: str = None) -> dict:
    return gh(f"repos/{REPO}/actions/runs/{run_id}", token=token)


def get_jobs(run_id: int, token: str = None) -> list:
    data = gh(f"repos/{REPO}/actions/runs/{run_id}/jobs", token=token)
    return data.get("jobs", [])


def get_job_logs(job_id: int, token: str = None) -> str:
    env = os.environ.copy()
    if token:
        env["GH_TOKEN"] = token
    result = subprocess.run(
        ["gh", "api", f"repos/{REPO}/actions/jobs/{job_id}/logs"],
        capture_output=True, env=env
    )
    # logs endpoint returns text even with non-zero exit on redirect
    return result.stdout.decode("utf-8", errors="replace")


def get_artifacts(run_id: int, token: str = None) -> list:
    data = gh(f"repos/{REPO}/actions/runs/{run_id}/artifacts", token=token)
    return data.get("artifacts", [])


def download_artifact_zip(artifact_id: int, token: str = None) -> bytes:
    return gh(f"repos/{REPO}/actions/artifacts/{artifact_id}/zip", token=token, binary=True)


# ─── Log parsing ─────────────────────────────────────────────────────────────

# Matches GitHub Actions log line: "YYYY-MM-DDTHH:MM:SS.ffffffZ some text"
_LOG_LINE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z)\s+(.*)$"
)

def parse_log_lines(raw: str) -> list[dict]:
    """Return list of {ts, text, level, event_type}."""
    lines = []
    for raw_line in raw.splitlines():
        m = _LOG_LINE_RE.match(raw_line.strip())
        if m:
            ts_str, text = m.group(1), m.group(2)
            try:
                ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            except ValueError:
                ts = None
        else:
            ts = None
            text = raw_line.strip()
        if not text:
            continue
        level, event_type = classify_line(text)
        lines.append({"ts": ts, "text": text, "level": level, "event_type": event_type})
    return lines


def classify_line(text: str) -> tuple[str, str]:
    """Return (level, event_type). level: info/warning/error/success. event_type: key category."""
    t = text.lower()
    if "[resumen final]" in t:
        return "success", "resumen"
    if "[waitlist]" in t:
        return "info", "waitlist"
    if "[diagnóstico]" in t or "[diagnostico]" in t:
        if "fallback exhausto" in t or "paralelas fallidas" in t:
            return "warning", "diagnostico_fallo"
        return "info", "diagnostico"
    if "❌" in text or "[error]" in t or "error" in t and ("exception" in t or "traceback" in t):
        return "error", "error"
    if "⚠️" in text or "[warning]" in t or "warning" in t:
        return "warning", "warning"
    if "✅" in text or "reserva exitosa" in t or "reservado" in t:
        return "success", "success"
    if "📸 screenshot" in t:
        return "info", "screenshot"
    if "[fallback #" in t:
        return "info", "fallback"
    if "reserve habilitado" in t:
        return "success", "reserve_enabled"
    if "not available" in t or "rechazada" in t:
        return "warning", "rejected"
    if "login" in t or "sesión iniciada" in t:
        return "info", "login"
    return "info", "info"


def extract_summary(lines: list[dict]) -> dict:
    """Extract key facts from parsed log lines."""
    summary = {
        "cochera": None,
        "prioritaria": None,
        "via": None,
        "fecha_reserva": None,
        "success": False,
        "diagnosticos": [],
        "fallback_usado": False,
        "paralelas_fallidas": False,
        "prioridades_presentes": None,
        "prioridades_ausentes": None,
        "fallback_exhausto": None,
        "tiempo_inicio": None,
        "tiempo_fin": None,
    }

    ts_list = [l["ts"] for l in lines if l["ts"] is not None]
    if ts_list:
        summary["tiempo_inicio"] = min(ts_list)
        summary["tiempo_fin"] = max(ts_list)

    for line in lines:
        text = line["text"]

        # [RESUMEN FINAL] ✅ Cochera: 255 | Prioritaria: SÍ | Vía: paralela | Fecha: 2026-12-16
        m = re.search(r"\[RESUMEN FINAL\].*Cochera:\s*(\d+).*Prioritaria:\s*(\S+).*Vía:\s*(\S+).*Fecha:\s*([\d-]+)", text, re.IGNORECASE)
        if m:
            summary["cochera"] = int(m.group(1))
            summary["prioritaria"] = m.group(2).rstrip("|").strip()
            summary["via"] = m.group(3).rstrip("|").strip()
            summary["fecha_reserva"] = m.group(4).strip()
            summary["success"] = True

        if "[DIAGNÓSTICO]" in text or "[DIAGNOSTICO]" in text:
            summary["diagnosticos"].append(text)

        if "fallback exhausto" in text.lower():
            summary["fallback_exhausto"] = text
            summary["fallback_usado"] = True

        if "paralelas fallidas" in text.lower():
            summary["paralelas_fallidas"] = True

        if "fallback #" in text.lower():
            summary["fallback_usado"] = True

        m = re.search(r"prioritarias en lista.*?:\s*(\[.*?\])", text, re.IGNORECASE)
        if m:
            try:
                summary["prioridades_presentes"] = json.loads(m.group(1))
            except Exception:
                summary["prioridades_presentes"] = m.group(1)

        m = re.search(r"prioritarias ausentes.*?:\s*(\[.*?\])", text, re.IGNORECASE)
        if m:
            try:
                summary["prioridades_ausentes"] = json.loads(m.group(1))
            except Exception:
                summary["prioridades_ausentes"] = m.group(1)

    return summary


# ─── Pasos y tiempos ─────────────────────────────────────────────────────────


ARG_OFFSET = timedelta(hours=-3)
_PY_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(\d{3}) \[")


def line_time(line: dict):
    """Timestamp UTC de la línea (prefiere el asctime de Python, con ms)."""
    m = _PY_TS_RE.search(line["text"])
    if m:
        try:
            return datetime.strptime(f"{m.group(1)}.{m.group(2)}", "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return line["ts"]


def _find(lines, needle, last=False):
    seq = reversed(lines) if last else lines
    for l in seq:
        if needle.lower() in l["text"].lower():
            t = line_time(l)
            if t:
                return t, l["text"]
    return None, None


def _count(lines, needle) -> int:
    return sum(1 for l in lines if needle.lower() in l["text"].lower())


def fmt_arg(t) -> str:
    return (t + ARG_OFFSET).strftime("%H:%M:%S.%f")[:-3] if t else "—"


def fmt_rel(t, ref) -> str:
    if not t or not ref:
        return "—"
    secs = (t - ref).total_seconds()
    sign = "+" if secs >= 0 else "−"
    secs = abs(secs)
    if secs >= 60:
        return f"{sign}{int(secs // 60)}m {secs % 60:04.1f}s"
    return f"{sign}{secs:.1f}s"


def extract_steps(lines: list[dict]) -> dict:
    """Detecta los hitos del run y arma la tabla de pasos + narrativa."""
    st = {}
    st["inicio"], _ = _find(lines, "Reserva automática de cochera")
    st["lanzadas"], txt = _find(lines, "sesiones paralelas:")
    m = re.search(r"Lanzando (\d+) sesiones", txt or "")
    st["n_sesiones"] = int(m.group(1)) if m else None
    st["login_ini"], _ = _find(lines, "Sesión iniciada ✓")
    st["login_fin"], _ = _find(lines, "Sesión iniciada ✓", last=True)
    st["n_logins"] = _count(lines, "Sesión iniciada ✓")
    st["details_primer"], _ = _find(lines, "Buscando botón DETAILS")
    st["n_details_reintentos"] = _count(lines, "DETAILS no disponible aún")
    st["mapa"], _ = _find(lines, "dentro del mapa ✓")
    if not st["mapa"]:
        st["mapa"], _ = _find(lines, "Click en DETAILS de mañana ✓")
    st["primer_intento"], txt = _find(lines, "[DECISIÓN]")
    st["waitlist"], _ = _find(lines, "[WAITLIST] Snapshot")
    st["verde"], _ = _find(lines, "[WAITLIST] Verde detectado")
    st["reserve_on"], txt = _find(lines, "RESERVE habilitado")
    m = re.search(r"cochera (\d+)", txt or "")
    st["reserve_on_cochera"] = int(m.group(1)) if m else None
    st["click"], _ = _find(lines, "Click RESERVE ✓")
    if not st["click"]:
        st["click"], _ = _find(lines, "Click en RESERVE ✓")
    st["rechazos"] = _count(lines, "reserva rechazada") + _count(lines, "rechazada por servidor")
    st["rojas"] = _count(lines, "sidebar roja")
    st["exito"], _ = _find(lines, "Reserva exitosa")
    st["fallback"], _ = _find(lines, "iniciando fallback")
    st["n_fallback"] = _count(lines, "[Fallback #")
    st["fin"], _ = _find(lines, "[RESUMEN FINAL]")
    if not st["fin"]:
        st["fin"], _ = _find(lines, "No se pudo reservar", last=True)

    ref = None
    base = st["mapa"] or st["details_primer"] or st["inicio"]
    if base:
        b = base + ARG_OFFSET
        ref = (b.replace(hour=16, minute=0, second=0, microsecond=0) - ARG_OFFSET)
    st["apertura"] = ref
    return st


def build_steps_html(st: dict, summary: dict) -> str:
    ref = st.get("apertura")
    filas = [
        ("inicio", "Arranque", "GitHub Actions dispara el script (cron-job.org a las 15:55 ARG)."),
        ("lanzadas", "Sesiones lanzadas",
         f"Se abren {st.get('n_sesiones') or '?'} navegadores en paralelo, uno por cochera prioritaria"
         + (" + 1 observador de pre-reservas." if st.get("waitlist") else ".")),
        ("login_ini", "Primer login OK", "Cada sesión espera hasta 60s antes de la apertura y hace login."),
        ("login_fin", "Último login OK", f"{st.get('n_logins', 0)} logins exitosos en total."),
        ("details_primer", "Primer intento DETAILS",
         f"Buscan el botón DETAILS de mañana; reintentos sin éxito: {st.get('n_details_reintentos', 0)}."),
        ("mapa", "Mapa abierto", "Apareció DETAILS y la primera sesión entró al mapa."),
        ("primer_intento", "Cochera seleccionada", "Cada sesión clickea su cochera y vigila el botón RESERVE."),
        ("waitlist", "Snapshot entrada", "El observador lee el color de todas las cocheras al entrar al mapa."),
        ("verde", "Apertura (verde)", "Las barras pasan de azul a verde: la reserva queda abierta y se asigna la waitlist."),
        ("reserve_on", "RESERVE habilitado",
         f"Parkalot habilita la reserva (cochera {st.get('reserve_on_cochera') or '?'})."),
        ("click", "Click RESERVE", "La sesión ganadora envía la reserva."),
        ("exito", "Reserva verificada", "Esperas fijas para descartar 'Not available'/'Failed'/rechazo silencioso."),
        ("fallback", "Inicio fallback", f"Ninguna paralela reservó; intentos de fallback: {st.get('n_fallback', 0)}."),
        ("fin", "Fin", "Resumen final escrito."),
    ]
    orden = {k: i for i, (k, _, _) in enumerate(filas)}
    presentes = sorted((f for f in filas if st.get(f[0])), key=lambda f: (st[f[0]], orden[f[0]]))
    rows, prev = "", None
    for key, nombre, expl in presentes:
        t = st[key]
        delta = fmt_rel(t, prev) if prev else "—"
        rows += (f"<tr><td><b>{esc(nombre)}</b></td><td class='ts'>{fmt_arg(t)}</td>"
                 f"<td class='ts'>{fmt_rel(t, ref)}</td><td class='ts'>{delta}</td><td>{esc(expl)}</td></tr>\n")
        prev = t

    # Narrativa
    p = []
    if st.get("inicio"):
        p.append(f"El script arrancó a las {fmt_arg(st['inicio'])[:8]} ARG y lanzó "
                 f"{st.get('n_sesiones') or 'las'} sesiones paralelas.")
    if st.get("login_ini") and st.get("login_fin"):
        p.append(f"Los {st.get('n_logins')} logins se completaron entre {fmt_arg(st['login_ini'])[:8]} y {fmt_arg(st['login_fin'])[:8]}.")
    if st.get("mapa"):
        extra = f" después de {st['n_details_reintentos']} reintentos sin DETAILS (sumando todas las sesiones)" if st.get("n_details_reintentos") else ""
        p.append(f"El botón DETAILS apareció y se entró al mapa a las {fmt_arg(st['mapa'])} ({fmt_rel(st['mapa'], ref)} desde las 16:00){extra}.")
    if st.get("reserve_on"):
        espera = fmt_rel(st["reserve_on"], st.get("mapa")) if st.get("mapa") else "—"
        p.append(f"Con la cochera ya seleccionada, el botón RESERVE estuvo deshabilitado (negro) {espera.lstrip('+')} "
                 f"hasta que Parkalot lo habilitó a las {fmt_arg(st['reserve_on'])} ({fmt_rel(st['reserve_on'], ref)}).")
    if st.get("click") and st.get("reserve_on"):
        p.append(f"El click en RESERVE salió {fmt_rel(st['click'], st['reserve_on']).lstrip('+')} después de habilitarse.")
    if st.get("exito") and st.get("click"):
        p.append(f"La verificación posterior (esperas fijas anti falso-positivo) tomó {fmt_rel(st['exito'], st['click']).lstrip('+')} "
                 f"y confirmó la reserva a las {fmt_arg(st['exito'])[:8]}. Ese tiempo no retrasa la reserva: ya estaba enviada.")
    if st.get("rojas"):
        p.append(f"Hubo {st['rojas']} detecciones de cochera roja (tomada por otro) durante la carrera.")
    if st.get("rechazos"):
        p.append(f"Parkalot rechazó {st['rechazos']} intento(s) de reserva.")
    if st.get("fallback"):
        p.append(f"Ninguna sesión paralela reservó y se entró al fallback a las {fmt_arg(st['fallback'])[:8]} "
                 f"({st.get('n_fallback', 0)} intentos).")
    if summary.get("success"):
        p.append(f"Resultado: cochera {summary.get('cochera')} "
                 f"({'prioritaria' if (summary.get('prioritaria') or '').upper() in ('SÍ','SI') else 'no prioritaria'}, vía {summary.get('via')}).")
    else:
        p.append("Resultado: no se concretó ninguna reserva.")

    return f"""
<div class="section-title">Qué pasó hoy</div>
<div class="narrativa">{' '.join(esc(x) for x in p)}</div>
<table>
  <thead><tr><th>Paso</th><th>Hora ARG</th><th>vs 16:00</th><th>Δ paso anterior</th><th>Qué se hizo</th></tr></thead>
  <tbody>{rows}</tbody>
</table>
"""


# ─── Pre-reservas (waitlist) ─────────────────────────────────────────────────

_SNAP_RE = re.compile(
    r"\[WAITLIST\] Snapshot(?:\[(\w+)\])? (\S+)→(\S+) ARG \| total: (\d+) \| pre-reservadas: (\d+) "
    r"\| libres: (\d+) \| sin_clasificar: (\d+)"
)
_LISTA_RE = re.compile(r"(\[[\d, ]*\]) \(rangos: (.*)\)")


def _lista_rangos(text: str):
    m = _LISTA_RE.search(text)
    if not m:
        return [], "—"
    try:
        return json.loads(m.group(1)), m.group(2)
    except Exception:
        return [], m.group(2)


def extract_waitlist(lines: list[dict]) -> dict | None:
    """Parsea las líneas [WAITLIST] del observador.

    Snapshots: 'entrada' (~16:00:02, antes de abrir), 'apertura' (apenas las
    barras pasan a verde, ~16:00:10) y 'post15s'. Pre-reservadas = rojas en
    'apertura' (o en el único snapshot, en logs viejos).
    """
    snaps, wl, warnings = {}, {}, []
    for l in lines:
        t = l["text"]
        if "[WAITLIST]" not in t:
            continue
        m = _SNAP_RE.search(t)
        if m:
            et = m.group(1) or "entrada"
            snaps[et] = {"total": int(m.group(4)), "rojas": int(m.group(5)), "libres": int(m.group(6)),
                         "sin_clasificar": int(m.group(7)), "t": line_time(l),
                         "desde": m.group(2), "hasta": m.group(3), "lista": [], "rangos": "—"}
            continue
        m = re.search(r"\[WAITLIST\] (?:Rojas\[(\w+)\]|Pre-reservadas):", t)
        if m:
            et = m.group(1) or "entrada"
            if et in snaps:
                snaps[et]["lista"], snaps[et]["rangos"] = _lista_rangos(t)
            continue
        if "Verde detectado" in t:
            wl["t_verde"] = line_time(l)
        elif "Asignadas en la apertura" in t:
            wl["asignadas_apertura"] = _lista_rangos(t)
        elif "Tomadas en los 15s" in t:
            wl["manuales"] = _lista_rangos(t)
        elif "por zona" in t:
            et = re.search(r"\[(\w+)\]:", t)
            wl.setdefault("zonas", {})[et.group(1) if et else "entrada"] = t.split(":", 3)[-1].strip()
        elif any(k in t for k in ("falló", "no apareció", "No se detectó", "después de una reserva")):
            warnings.append(t)
    if not snaps:
        return {"error": warnings[0]} if warnings else None
    base = snaps.get("apertura") or snaps.get("entrada") or next(iter(snaps.values()))
    wl.update({"snaps": snaps, "pre": base["rojas"], "total": base["total"], "libres": base["libres"],
               "sin_clasificar": base["sin_clasificar"], "rangos": base["rangos"], "lista": base["lista"],
               "t": base["t"], "warning": warnings[0] if warnings else None,
               "zonas": (wl.get("zonas") or {}).get("apertura") or (wl.get("zonas") or {}).get("entrada")})
    return wl


def get_waitlist_history(current_run_id: int, token: str = None, n: int = 10) -> list[dict]:
    """Busca el snapshot [WAITLIST] en los últimos n runs (fail-soft)."""
    hist = []
    try:
        data = gh(f"repos/{REPO}/actions/runs?per_page=40", token=token)
    except Exception:
        return hist
    for run in data.get("workflow_runs", []):
        if len(hist) >= n:
            break
        if run.get("name") != WORKFLOW_NAME or run["id"] == current_run_id:
            continue
        if run.get("conclusion") not in ("success", "failure"):
            continue
        try:
            jobs = get_jobs(run["id"], token)
            job = next((j for j in jobs if "reserva" in j.get("name", "").lower()), None)
            if not job:
                continue
            wl = extract_waitlist(parse_log_lines(get_job_logs(job["id"], token)))
        except Exception:
            continue
        if wl and "pre" in wl:
            hist.append({"fecha": run.get("created_at", "")[:10], "pre": wl["pre"],
                         "total": wl["total"], "rangos": wl["rangos"]})
    return hist


def build_waitlist_html(wl: dict | None, st: dict, hist: list[dict]) -> str:
    html = '<div class="section-title">Pre-reservas (waitlist) — nunca seleccionables a mano</div>\n'
    if not wl:
        html += ('<div class="diag-box">Sin dato: este run no tiene snapshot del observador '
                 '(se agregó el 21/12/2026; los runs anteriores no lo incluyen).</div>\n')
    elif "error" in wl:
        html += f'<div class="diag-box warn">{esc(wl["error"])}</div>\n'
    else:
        snaps = wl["snaps"]
        html += f"""
<div class="stat-row">
  <div class="stat-box"><div class="label">Pre-reservadas</div><div class="value">{wl['pre']} / {wl['total']}</div></div>
  <div class="stat-box"><div class="label">Rango(s)</div><div class="value" style="font-size:1rem">{esc(wl['rangos'])}</div></div>
  <div class="stat-box"><div class="label">Libres al abrir</div><div class="value">{wl['libres']}</div></div>
  <div class="stat-box"><div class="label">Apertura (verde)</div><div class="value" style="font-size:1rem">{fmt_arg(wl.get('t_verde'))} ({fmt_rel(wl.get('t_verde'), st.get('apertura'))})</div></div>
</div>
"""
        filas = []
        if "entrada" in snaps:
            e = snaps["entrada"]
            filas.append(("Antes de abrir", e["desde"], e["rojas"], e["rangos"],
                          "Rojas al entrar al mapa (~16:00:02). Asignadas antes de la apertura (fijas o waitlist previa)."))
        if wl.get("asignadas_apertura"):
            lst, rg = wl["asignadas_apertura"]
            filas.append(("Asignadas en la apertura", snaps.get("apertura", {}).get("desde", "—"), len(lst), rg,
                          "Pasaron a rojo en el mismo instante en que todo se puso verde → asignación de la waitlist."))
        if wl.get("manuales"):
            lst, rg = wl["manuales"]
            filas.append(("Tomadas en los 15s siguientes", snaps.get("post15s", {}).get("desde", "—"), len(lst), rg,
                          "Reservas manuales/bots (incluye la nuestra)."))
        if filas:
            rows = "".join(f"<tr><td><b>{esc(a)}</b></td><td class='ts'>{esc(b)}</td><td>{c}</td><td>{esc(d)}</td><td>{esc(e)}</td></tr>"
                           for a, b, c, d, e in filas)
            html += f"""<table><thead><tr><th>Momento</th><th>Snapshot (ARG)</th><th>#</th><th>Cocheras</th><th>Interpretación</th></tr></thead>
<tbody>{rows}</tbody></table>\n"""
        ap = snaps.get("apertura")
        if ap and st.get("click"):
            if ap["t"] and ap["t"] > st["click"]:
                html += ('<div class="diag-box warn">⚠️ El snapshot de apertura terminó después de nuestro click en RESERVE; '
                         'puede incluir alguna reserva manual.</div>\n')
        if wl.get("zonas"):
            html += f'<div class="diag-box">Por zona: {esc(str(wl["zonas"]))}</div>\n'
        if wl.get("sin_clasificar"):
            html += (f'<div class="diag-box warn">{wl["sin_clasificar"]} cocheras con color no reconocido '
                     '(ver línea [WAITLIST] Sin clasificar en el log).</div>\n')
        if wl.get("warning"):
            html += f'<div class="diag-box warn">{esc(wl["warning"])}</div>\n'
    if hist:
        rows = "".join(f"<tr><td>{esc(h['fecha'])}</td><td>{h['pre']} / {h['total']}</td><td>{esc(h['rangos'])}</td></tr>"
                       for h in hist)
        html += f"""<table><thead><tr><th>Run (fecha UTC)</th><th>Pre-reservadas</th><th>Rangos</th></tr></thead>
<tbody>{rows}</tbody></table>\n"""
    return html


# ─── Screenshot handling ──────────────────────────────────────────────────────

PRIORITY_PATTERNS = [
    r"_mapa",
    r"_scroll_00",
    r"resultado_reserva",
    r"_rechazo_",
    r"_verde_",
    r"_post_reserve_",
]

def sort_screenshots(names: list[str]) -> list[str]:
    """Sort by leading NNN counter, with priority patterns first."""
    def sort_key(name):
        m = re.match(r"^(\d+)_", name)
        num = int(m.group(1)) if m else 9999
        prio = 0
        for i, pat in enumerate(PRIORITY_PATTERNS):
            if re.search(pat, name, re.IGNORECASE):
                prio = -(len(PRIORITY_PATTERNS) - i)
                break
        return (prio, num)
    return sorted(names, key=sort_key)


# Capturas que se incrustan en el reporte: (patrón, máximo por grupo), de mayor a
# menor importancia. El resto queda en el artifact de GitHub Actions (30 días).
# Con las ~170 del run el HTML pesaba 30 MB.
MAX_SCREENSHOTS = 15
CLAVE_PATTERNS = [
    (r"_post_reserve_|resultado_|_reserva_existente|error_reserva", 3),
    (r"_waitlist_", 3),
    (r"_rechazo_|_fallo_verificacion_", 4),
    (r"_error(_|$)|_sin_resultado|_todas_ocupadas|_sin_cocheras", 3),
    (r"_tomada_|_roja_|_timeout_", 3),
    (r"_post_details", 1),
    (r"_sin_details", 1),
]


def select_key_screenshots(names: list[str], maximo: int = MAX_SCREENSHOTS) -> list[str]:
    """Elige las capturas clave. Si un grupo excede su cupo, conserva las últimas."""
    def num(name):
        m = re.match(r"^(\d+)_", name)
        return int(m.group(1)) if m else 9999

    pendientes = sorted(names, key=num)
    elegidas = []
    for pat, cupo in CLAVE_PATTERNS:
        grupo = [n for n in pendientes if re.search(pat, Path(n).stem)]
        pendientes = [n for n in pendientes if n not in grupo]
        elegidas += grupo[-cupo:]
    # Sin ninguna clave (el run murió temprano): las últimas muestran dónde quedó.
    return elegidas[:maximo] if elegidas else pendientes[-3:]


def label_screenshot(filename: str) -> str:
    """Extract descriptive label from filename like 005_fallback_001_sel_160012345.png"""
    name = Path(filename).stem
    # Remove leading NNN_
    name = re.sub(r"^\d+_", "", name)
    # Remove trailing timestamp (8+ digits)
    name = re.sub(r"_\d{8,}$", "", name)
    return name.replace("_", " ")


def load_screenshots(tmpdir: Path) -> dict[str, str]:
    """Return {filename: base64_data_uri} for all PNGs in tmpdir."""
    result = {}
    for png in tmpdir.glob("**/*.png"):
        with open(png, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        result[png.name] = f"data:image/png;base64,{b64}"
    return result


# ─── HTML generation ──────────────────────────────────────────────────────────

CSS = """
body { font-family: system-ui, -apple-system, sans-serif; max-width: 1200px; margin: 0 auto; padding: 1rem; color: #1e293b; }
.header { background: #1e293b; color: white; padding: 1.5rem; border-radius: 8px; margin-bottom: 1rem; }
.header h1 { margin: 0 0 0.5rem; font-size: 1.4rem; }
.header .meta { font-size: 0.9rem; color: #94a3b8; }
.success { color: #22c55e; }
.failure { color: #ef4444; }
.warning-text { color: #f59e0b; }
.badge { display: inline-block; padding: 2px 10px; border-radius: 999px; font-size: 0.82em; font-weight: 600; }
.badge-green { background: #dcfce7; color: #166534; }
.badge-red { background: #fee2e2; color: #991b1b; }
.badge-yellow { background: #fef9c3; color: #854d0e; }
.badge-blue { background: #dbeafe; color: #1e40af; }
.section-title { font-size: 1.05rem; font-weight: 700; margin: 1.75rem 0 0.5rem; color: #334155; border-bottom: 2px solid #e2e8f0; padding-bottom: 4px; }
table { width: 100%; border-collapse: collapse; font-size: 0.875em; margin-bottom: 1rem; }
th { background: #f1f5f9; text-align: left; padding: 7px 12px; font-weight: 600; }
td { padding: 6px 12px; border-bottom: 1px solid #e2e8f0; vertical-align: top; font-family: monospace; }
td.ts { white-space: nowrap; color: #64748b; font-size: 0.8em; }
td.ev-label { font-family: system-ui, sans-serif; min-width: 90px; }
.row-success { background: #f0fdf4; }
.row-error { background: #fff1f2; }
.row-warning { background: #fffbeb; }
.narrativa { background: #f8fafc; border-left: 4px solid #0ea5e9; padding: 0.8rem 1rem; margin: 0.5rem 0 1rem; line-height: 1.55; border-radius: 0 4px 4px 0; }
.diag-box { background: #f8fafc; border-left: 4px solid #6366f1; padding: 0.6rem 1rem; margin: 0.4rem 0; font-family: monospace; font-size: 0.875em; border-radius: 0 4px 4px 0; }
.diag-box.ok { border-color: #22c55e; background: #f0fdf4; }
.diag-box.warn { border-color: #f59e0b; background: #fffbeb; }
.diag-box.err { border-color: #ef4444; background: #fff1f2; }
details { margin: 0.5rem 0; }
summary { cursor: pointer; padding: 6px; background: #f1f5f9; border-radius: 4px; font-size: 0.9rem; font-weight: 600; }
.log-block { background: #0f172a; color: #94a3b8; font-family: 'Cascadia Code', 'Fira Code', monospace; font-size: 0.75em; padding: 1rem; border-radius: 6px; overflow-x: auto; white-space: pre; max-height: 500px; overflow-y: auto; }
.screenshots { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 1rem; }
.screenshot-card { border: 1px solid #e2e8f0; border-radius: 6px; overflow: hidden; box-shadow: 0 1px 3px rgba(0,0,0,0.07); }
.screenshot-card.highlight { border-color: #6366f1; box-shadow: 0 0 0 2px #c7d2fe; }
.screenshot-card img { width: 100%; height: auto; display: block; cursor: zoom-in; }
.screenshot-card .caption { padding: 5px 10px; font-size: 0.72em; color: #64748b; background: #f8fafc; word-break: break-all; }
.stat-row { display: flex; gap: 1rem; flex-wrap: wrap; margin-bottom: 1rem; }
.stat-box { flex: 1; min-width: 140px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 6px; padding: 0.75rem 1rem; }
.stat-box .label { font-size: 0.75rem; color: #64748b; text-transform: uppercase; letter-spacing: 0.05em; }
.stat-box .value { font-size: 1.3rem; font-weight: 700; margin-top: 2px; }
"""

LIGHTBOX_JS = """
document.querySelectorAll('.screenshot-card img').forEach(img => {
  img.addEventListener('click', () => {
    const overlay = document.createElement('div');
    overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,0.85);display:flex;align-items:center;justify-content:center;z-index:9999;cursor:zoom-out;';
    const big = document.createElement('img');
    big.src = img.src;
    big.style.cssText = 'max-width:95vw;max-height:95vh;border-radius:4px;box-shadow:0 8px 32px rgba(0,0,0,0.5);';
    overlay.appendChild(big);
    overlay.addEventListener('click', () => overlay.remove());
    document.body.appendChild(overlay);
  });
});
"""


def duration_str(start, end) -> str:
    if not start or not end:
        return "—"
    delta = end - start
    secs = int(delta.total_seconds())
    if secs < 60:
        return f"{secs}s"
    return f"{secs // 60}m {secs % 60}s"


def esc(text: str) -> str:
    return (text
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;"))


def level_badge(level: str) -> str:
    if level == "success":
        return '<span class="badge badge-green">✅ OK</span>'
    if level == "error":
        return '<span class="badge badge-red">❌ Error</span>'
    if level == "warning":
        return '<span class="badge badge-yellow">⚠️ Warn</span>'
    return '<span class="badge badge-blue">ℹ️ Info</span>'


def row_class(level: str) -> str:
    return {"success": "row-success", "error": "row-error", "warning": "row-warning"}.get(level, "")


def diag_class(text: str) -> str:
    t = text.lower()
    if "fallback exhausto" in t or "paralelas fallidas" in t:
        return "err"
    if "ausentes" in t and "[]" not in t:
        return "warn"
    if "✅" in text or "ok" in t:
        return "ok"
    return ""


def build_html(
    run_info: dict,
    summary: dict,
    lines: list[dict],
    screenshots: dict[str, str],
    raw_log: str,
    hist: list | None = None,
) -> str:
    run_id = run_info.get("id", "?")
    # Mientras el run está en cola o corriendo, la API devuelve conclusion = null.
    conclusion = run_info.get("conclusion")
    sin_terminar = not conclusion
    if sin_terminar:
        conclusion = f"sin terminar ({run_info.get('status') or 'unknown'})"
    created_at = run_info.get("created_at", "")
    run_url = run_info.get("html_url", "#")

    fecha = summary.get("fecha_reserva") or (created_at[:10] if created_at else "")
    cochera = summary.get("cochera")
    prioritaria = summary.get("prioritaria")
    via = summary.get("via")
    success = summary.get("success", False)
    dur = duration_str(summary.get("tiempo_inicio"), summary.get("tiempo_fin"))

    # Header badge
    if success:
        status_html = '<span class="success">✅ Reserva exitosa</span>'
    elif sin_terminar:
        status_html = '<span class="warning-text">⏳ Run sin terminar</span>'
    else:
        status_html = '<span class="failure">❌ Sin reserva</span>'

    cochera_str = str(cochera) if cochera else "—"
    prio_badge = ""
    if prioritaria:
        prio_badge = f' <span class="badge {"badge-green" if prioritaria.upper() in ("SÍ","SI","YES") else "badge-yellow"}">{prioritaria}</span>'

    # Stats row
    stats_html = f"""
<div class="stat-row">
  <div class="stat-box">
    <div class="label">Resultado</div>
    <div class="value">{status_html}</div>
  </div>
  <div class="stat-box">
    <div class="label">Cochera</div>
    <div class="value">{esc(cochera_str)}{prio_badge}</div>
  </div>
  <div class="stat-box">
    <div class="label">Vía</div>
    <div class="value">{esc(via or "—")}</div>
  </div>
  <div class="stat-box">
    <div class="label">Duración</div>
    <div class="value">{esc(dur)}</div>
  </div>
  <div class="stat-box">
    <div class="label">Run ID</div>
    <div class="value" style="font-size:0.9rem"><a href="{esc(run_url)}">{run_id}</a></div>
  </div>
</div>
"""

    # Diagnostics
    diag_html = ""
    if summary["diagnosticos"]:
        diag_html = '<div class="section-title">Diagnósticos</div>\n'
        for d in summary["diagnosticos"]:
            dc = diag_class(d)
            diag_html += f'<div class="diag-box {dc}">{esc(d)}</div>\n'

    steps = extract_steps(lines)
    steps_html = build_steps_html(steps, summary)
    waitlist_html = build_waitlist_html(extract_waitlist(lines), steps, hist or [])

    # Timeline: only show key events (not every info line to keep it readable)
    KEY_TYPES = {"resumen", "diagnostico", "diagnostico_fallo", "error", "success",
                 "warning", "fallback", "reserve_enabled", "rejected", "screenshot", "waitlist"}

    timeline_rows = ""
    for line in lines:
        if line["event_type"] not in KEY_TYPES:
            continue
        ts_str = line["ts"].strftime("%H:%M:%S") if line["ts"] else ""
        rc = row_class(line["level"])
        badge = level_badge(line["level"])
        timeline_rows += (
            f'<tr class="{rc}">'
            f'<td class="ts">{esc(ts_str)}</td>'
            f'<td class="ev-label">{badge}</td>'
            f'<td>{esc(line["text"])}</td>'
            f'</tr>\n'
        )

    timeline_html = f"""
<div class="section-title">Timeline de eventos clave</div>
<table>
  <thead><tr><th>Hora (UTC)</th><th>Nivel</th><th>Evento</th></tr></thead>
  <tbody>{timeline_rows}</tbody>
</table>
"""

    # Full log (collapsible)
    log_html = f"""
<details>
  <summary>Log completo ({len(lines)} líneas)</summary>
  <div class="log-block">{esc(raw_log[:200_000])}</div>
</details>
"""

    # Screenshots gallery
    ss_html = ""
    if screenshots:
        ss_html = '<div class="section-title">Screenshots</div>\n<div class="screenshots">\n'
        sorted_names = sort_screenshots(list(screenshots.keys()))
        for name in sorted_names:
            uri = screenshots[name]
            lbl = label_screenshot(name)
            is_highlight = any(re.search(p, name, re.IGNORECASE) for p in PRIORITY_PATTERNS[:4])
            highlight_cls = " highlight" if is_highlight else ""
            ss_html += (
                f'<div class="screenshot-card{highlight_cls}">'
                f'<img src="{uri}" alt="{esc(lbl)}" loading="lazy">'
                f'<div class="caption">{esc(name)}<br><b>{esc(lbl)}</b></div>'
                f'</div>\n'
            )
        ss_html += "</div>\n"

    title = f"Reporte Cochera {fecha}"
    created_fmt = created_at[:19].replace("T", " ") + " UTC" if created_at else ""

    html = f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{esc(title)}</title>
  <style>{CSS}</style>
</head>
<body>
  <div class="header">
    <h1>🚗 {esc(title)}</h1>
    <div class="meta">Run #{run_id} · {esc(created_fmt)} · Conclusión: <b>{esc(conclusion)}</b></div>
  </div>
  {stats_html}
  {steps_html}
  {waitlist_html}
  {diag_html}
  {timeline_html}
  {log_html}
  {ss_html}
  <script>{LIGHTBOX_JS}</script>
</body>
</html>"""
    return html


# ─── Main ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Genera reporte HTML del workflow de reserva de cochera.")
    parser.add_argument("--run-id", type=int, default=None, help="ID del run de GitHub Actions")
    parser.add_argument("--output", default=None, help="Archivo HTML de salida")
    parser.add_argument("--historial", type=int, default=10, help="Runs previos a revisar para el histórico de pre-reservas (0 = no)")
    parser.add_argument("--gh-token", default=None, help="GitHub token (o usa GH_TOKEN env var)")
    args = parser.parse_args()

    token = args.gh_token or os.environ.get("GH_TOKEN")

    print("Obteniendo info del run...")
    run_id = args.run_id or get_latest_run_id(token)
    run_info = get_run_info(run_id, token)
    fecha = (run_info.get("created_at") or "")[:10] or datetime.now(timezone.utc).strftime("%Y-%m-%d")

    output_path = args.output or f"reporte_{fecha}.html"

    print(f"Run ID: {run_id} | Conclusión: {run_info.get('conclusion')} | Fecha: {fecha}")

    # Get logs from "reservar" job
    print("Descargando logs...")
    jobs = get_jobs(run_id, token)
    reservar_job = next((j for j in jobs if "reserva" in j.get("name", "").lower()), None)
    if not reservar_job:
        reservar_job = jobs[0] if jobs else None

    raw_log = ""
    if reservar_job:
        raw_log = get_job_logs(reservar_job["id"], token)
    else:
        print("⚠️  No se encontró el job 'reservar'")

    lines = parse_log_lines(raw_log)
    summary = extract_summary(lines)

    # Download screenshots
    print("Descargando screenshots...")
    screenshots = {}
    try:
        artifacts = get_artifacts(run_id, token)
        ss_artifact = next(
            (a for a in artifacts if "screenshot" in a.get("name", "").lower()),
            None
        )
        if ss_artifact:
            zip_bytes = download_artifact_zip(ss_artifact["id"], token)
            with tempfile.TemporaryDirectory() as tmpdir:
                zip_path = Path(tmpdir) / "screenshots.zip"
                zip_path.write_bytes(zip_bytes)
                with zipfile.ZipFile(zip_path) as zf:
                    pngs = {Path(n).name: n for n in zf.namelist() if n.lower().endswith(".png")}
                    for name in select_key_screenshots(list(pngs)):
                        b64 = base64.b64encode(zf.read(pngs[name])).decode()
                        screenshots[name] = f"data:image/png;base64,{b64}"
            print(f"  {len(screenshots)} capturas clave de {len(pngs)}")
        else:
            print("  No se encontró artifact de screenshots")
    except Exception as e:
        print(f"  Error descargando screenshots: {e}")

    hist = []
    if args.historial > 0:
        print("Buscando histórico de pre-reservas...")
        hist = get_waitlist_history(run_id, token, args.historial)
        print(f"  {len(hist)} runs previos con snapshot")

    print("Generando HTML...")
    html = build_html(run_info, summary, lines, screenshots, raw_log, hist)
    Path(output_path).write_text(html, encoding="utf-8")

    print(f"\n{'='*60}")
    print(f"Run ID:     {run_id}")
    print(f"Conclusión: {run_info.get('conclusion', '?')}")
    print(f"Cochera:    {summary.get('cochera', 'no reservada')}")
    if summary.get("cochera"):
        print(f"Prioritaria:{summary.get('prioritaria', '?')}")
        print(f"Vía:        {summary.get('via', '?')}")
    wl = extract_waitlist(lines)
    if wl and "pre" in wl:
        print(f"Pre-reserv.:{wl['pre']}/{wl['total']} ({wl['rangos']})")
    print(f"Reporte:    {output_path}")
    print(f"{'='*60}")


if __name__ == "__main__":
    main()
