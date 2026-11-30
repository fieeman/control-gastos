"""Alerta de presupuesto por ciclo: del último pago total de la tarjeta al siguiente día 25.

El presupuesto es de gasto VARIABLE: no cuenta las obligaciones fijas (ver FIJOS), que se pagan aparte.

El sueldo llega el 20 (el viernes anterior si cae en fin de semana) y el día 25 se paga la tarjeta con él. Lo que
gastas desde que pagas la tarjeta hasta el próximo 25 es lo que debe caber en el presupuesto.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

UMBRALES = (75, 90, 100)
# Lo que sale de tu sueldo: la boda se paga de otra cuenta y no entra en el presupuesto
CATEGORIAS_EXCLUIDAS = ("boda",)
# Obligaciones fijas que no cuentan: se buscan (sin distinguir mayúsculas) en "contraparte descripción" de
# v_movimientos. Para sumar otra, agrega su nombre aquí.
FIJOS = (
    "REGUL NRO CUOTAS",        # plan de 48 cuotas de la VISA (capital e interés)
    "DINERS",                  # tarjeta Diners (convenio, sin interés)
    "BANBIF",                  # préstamo
    "GARCIA HIDALGO",          # alquiler
    "AUNA|ONCOSALUD",          # plan de salud
    "psicólogo",               # alias de Guillermo
    "PLUZ|ENEL|SEDAPAL",       # luz y agua
    "MOVISTAR",                # internet y teléfono
    "RIMAC|SEGURO",            # seguro vehicular y desgravamen de la tarjeta
    "NETFLIX|YOUTUBE|GOOGLE.{0,2}ONE|HBOMAX|ANTHROPIC|MICROSOFT",  # suscripciones
)
PATRON_FIJOS = "|".join(FIJOS)
# Sublímite de Uber (viajes; el comercio aparece como DLC*UBER RIDES o PYU*UBER). También cuenta en el variable.
PATRON_UBER = "UBER"
# Gastos hormiga: cada compra o yapeo variable de hasta este monto, sin Uber (tiene su propio límite)
HORMIGA_MAXIMO = 30
DIA_PAGO_TARJETA = 25
DIA_SUELDO = 20
DIAS_SEMANA = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")


def dia_de_sueldo(anio: int, mes: int) -> date:
    d = date(anio, mes, DIA_SUELDO)
    return d - timedelta(days=max(d.weekday() - 4, 0))  # sábado -> viernes, domingo -> viernes


def proximo_sueldo(hoy: date) -> date:
    actual = dia_de_sueldo(hoy.year, hoy.month)
    return actual if actual >= hoy else dia_de_sueldo(*((hoy.year + (hoy.month == 12), hoy.month % 12 + 1)))


def fin_de_ciclo(inicio: date) -> date:
    """Primer día 25 posterior al inicio (si pagaste el 25 o después, el del mes siguiente)."""
    if inicio.day < DIA_PAGO_TARJETA:
        return date(inicio.year, inicio.month, DIA_PAGO_TARJETA)
    return date(inicio.year + (inicio.month == 12), inicio.month % 12 + 1, DIA_PAGO_TARJETA)


def ciclo_vigente(ultimo_pago_total: datetime | None, ahora: datetime) -> tuple[datetime, date]:
    """(inicio, fin) del ciclo en curso. Si pasó el día 25 sin un pago total nuevo, el ciclo se renueva ese día.
    Sin ningún pago total registrado, arranca en el último día 25."""
    if ultimo_pago_total is None:
        mes_pasado = ahora.date().replace(day=1) - timedelta(days=1)
        corte = ahora.date().replace(day=DIA_PAGO_TARJETA) if ahora.day >= DIA_PAGO_TARJETA \
            else mes_pasado.replace(day=DIA_PAGO_TARJETA)
        inicio = ahora.replace(year=corte.year, month=corte.month, day=corte.day, hour=0, minute=0, second=0,
                               microsecond=0)
    else:
        inicio = ultimo_pago_total
    fin = fin_de_ciclo(inicio.date())
    while ahora.date() > fin:
        inicio = inicio.replace(year=fin.year, month=fin.month, day=fin.day, hour=0, minute=0, second=0,
                                microsecond=0)
        fin = fin_de_ciclo(fin)
    return inicio, fin


def umbrales_nuevos(gastado: Decimal, presupuesto: Decimal, enviados: set[int]) -> list[int]:
    """Umbrales cruzados que aún no se avisaron. Si se cruzaron varios de golpe, solo el más alto."""
    cruzados = [u for u in UMBRALES if gastado * 100 >= presupuesto * u and u not in enviados]
    return cruzados[-1:]


def mensaje(umbral: int, gastado: Decimal, presupuesto: Decimal, hoy: date, fin: date,
            etiqueta: str = "variable") -> str:
    restante = presupuesto - gastado
    dias = max((fin - hoy).days, 1)
    sueldo = proximo_sueldo(hoy)
    if umbral >= 100:
        cabecera = f"🚨 Superaste tu presupuesto {etiqueta} del ciclo"
        detalle = f"Te pasaste por S/ {-restante:,.2f}."
    else:
        cabecera = f"⚠️ Llevas el {umbral}% de tu presupuesto {etiqueta} del ciclo"
        detalle = f"Te quedan S/ {restante:,.2f} para {dias} días (unos S/ {restante / dias:,.2f} al día)."
    return (f"{cabecera}\nGastado: S/ {gastado:,.2f} de S/ {presupuesto:,.2f}\n{detalle}\n"
            f"Pagas la tarjeta el {fin:%d/%m} y tu sueldo llega el {DIAS_SEMANA[sueldo.weekday()]} {sueldo:%d/%m}.")


def enviar_telegram(token: str, chat_id: str, texto: str, timeout: int = 20) -> None:
    import requests

    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": chat_id, "text": texto}, timeout=timeout)
    if not r.ok:  # sin mostrar la URL: lleva el token
        raise RuntimeError(f"Telegram respondió {r.status_code}: {r.text[:200]}")
