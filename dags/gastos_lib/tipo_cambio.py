"""Tipo de cambio diario USD -> PEN desde la API pública del BCRP (sin API key).

Serie por defecto: PD04640PD, "TC Sistema bancario SBS (S/ por US$) - Venta". Es la referencia
más cercana a lo que te cuesta un consumo en dólares (el banco te vende los dólares).
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

log = logging.getLogger(__name__)

SERIE_DEFAULT = "PD04640PD"
URL = "https://estadisticas.bcrp.gob.pe/estadisticas/series/api/{serie}/json/{desde}/{hasta}"

_MESES = {"ene": 1, "jan": 1, "feb": 2, "mar": 3, "abr": 4, "apr": 4, "may": 5, "jun": 6,
          "jul": 7, "ago": 8, "aug": 8, "set": 9, "sep": 9, "oct": 10, "nov": 11, "dic": 12, "dec": 12}


def parsear_fecha(nombre: str) -> date:
    """'16.Oct.26' / '16.Set.2026' / '2026-10-16' -> date."""
    nombre = nombre.strip()
    if "-" in nombre:
        return date.fromisoformat(nombre)
    dia, mes, anio = nombre.replace(" ", ".").split(".")
    anio_n = int(anio)
    return date(anio_n + 2000 if anio_n < 100 else anio_n, _MESES[mes[:3].lower()], int(dia))


def parsear_respuesta(data: dict) -> list[tuple[date, Decimal]]:
    filas = []
    for periodo in data.get("periods", []):
        valores = periodo.get("values") or []
        try:
            valor = Decimal(str(valores[0]).replace(",", "."))
            filas.append((parsear_fecha(periodo["name"]), valor))
        except (IndexError, InvalidOperation, KeyError, ValueError):
            continue  # "n.d." (sin dato) u otro formato inesperado
    return filas


def _get_json(url: str, timeout: int, intentos: int = 10, pausa: float = 3) -> dict:
    """El WAF del BCRP (Incapsula) devuelve al azar una página HTML de verificación en vez del JSON;
    reintentar la misma URL basta."""
    import time

    import requests

    for i in range(intentos):
        r = requests.get(url, timeout=timeout)
        r.raise_for_status()
        try:
            return r.json()
        except ValueError:
            if i == intentos - 1:
                raise RuntimeError(f"BCRP no devolvió JSON tras {intentos} intentos para {url}: {r.text[:200]!r}")
            time.sleep(pausa)


def descargar(serie: str, desde: date, hasta: date, timeout: int = 30) -> list[tuple[date, Decimal]]:
    """Descarga en tramos de 180 días para no pedir rangos enormes de golpe."""
    filas: list[tuple[date, Decimal]] = []
    inicio = desde
    while inicio <= hasta:
        fin = min(inicio + timedelta(days=179), hasta)
        url = URL.format(serie=serie, desde=inicio.isoformat(), hasta=fin.isoformat())
        tramo = parsear_respuesta(_get_json(url, timeout))
        log.info("BCRP %s %s..%s: %s días con dato", serie, inicio, fin, len(tramo))
        filas.extend(tramo)
        inicio = fin + timedelta(days=1)
    return filas


def guardar(conn, filas: list[tuple[date, Decimal]], *, moneda: str = "USD", fuente: str) -> int:
    if not filas:
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO tipo_cambio (fecha, moneda, pen_por_unidad, fuente)
               VALUES (%s, %s, %s, %s)
               ON CONFLICT (moneda, fecha) DO UPDATE
                 SET pen_por_unidad = EXCLUDED.pen_por_unidad, fuente = EXCLUDED.fuente,
                     actualizado_en = now()""",
            [(f, moneda, v, fuente) for f, v in filas],
        )
    conn.commit()
    return len(filas)
