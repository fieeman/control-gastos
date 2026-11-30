"""Alerta de presupuesto: ciclo, sueldo, umbrales y mensaje."""
import re
from datetime import date, datetime
from decimal import Decimal

import pytest

from gastos_lib import presupuesto as p

D = Decimal


@pytest.mark.parametrize("anio, mes, esperado", [
    (2026, 11, date(2026, 11, 20)),   # viernes
    (2026, 12, date(2026, 12, 18)),   # domingo -> viernes
    (2027, 2, date(2027, 2, 19)),     # sábado -> viernes
])
def test_sueldo_cae_el_20_o_el_viernes_anterior(anio, mes, esperado):
    assert p.dia_de_sueldo(anio, mes) == esperado


def test_proximo_sueldo_salta_de_mes_y_de_anio():
    assert p.proximo_sueldo(date(2026, 11, 26)) == date(2026, 12, 18)
    assert p.proximo_sueldo(date(2026, 12, 18)) == date(2026, 12, 18)   # el mismo día cuenta
    assert p.proximo_sueldo(date(2026, 12, 19)) == date(2027, 1, 20)


def test_fin_de_ciclo_es_el_siguiente_25():
    assert p.fin_de_ciclo(date(2026, 11, 26)) == date(2026, 12, 25)
    assert p.fin_de_ciclo(date(2026, 11, 10)) == date(2026, 11, 25)
    assert p.fin_de_ciclo(date(2026, 12, 25)) == date(2027, 1, 25)      # pagó justo el 25


def test_ciclo_vigente_arranca_en_el_ultimo_pago_total():
    pago = datetime(2026, 11, 26, 11, 17)
    assert p.ciclo_vigente(pago, datetime(2026, 11, 26, 13, 0)) == (pago, date(2026, 12, 25))


def test_ciclo_vigente_se_renueva_si_pasa_el_25_sin_pagar():
    pago = datetime(2026, 11, 26, 11, 17)
    inicio, fin = p.ciclo_vigente(pago, datetime(2027, 1, 3, 9, 0))
    assert (inicio, fin) == (datetime(2026, 12, 25), date(2027, 1, 25))


def test_ciclo_vigente_sin_pagos_usa_el_ultimo_25():
    assert p.ciclo_vigente(None, datetime(2026, 11, 10, 9, 0)) == (datetime(2026, 10, 25), date(2026, 11, 25))
    assert p.ciclo_vigente(None, datetime(2026, 11, 28, 9, 0)) == (datetime(2026, 11, 25), date(2026, 12, 25))


def test_umbrales_avisa_una_vez_y_solo_el_mas_alto():
    assert p.umbrales_nuevos(D("4400"), D("6000"), set()) == []                 # 73 %
    assert p.umbrales_nuevos(D("4500"), D("6000"), set()) == [75]               # justo 75 %
    assert p.umbrales_nuevos(D("4600"), D("6000"), {75}) == []                  # ya avisado
    assert p.umbrales_nuevos(D("5500"), D("6000"), {75}) == [90]
    assert p.umbrales_nuevos(D("7000"), D("6000"), set()) == [100]              # saltó varios: un solo aviso
    assert p.umbrales_nuevos(D("9000"), D("6000"), {75, 90, 100}) == []


def test_mensaje_incluye_dias_al_25_y_sueldo():
    m = p.mensaje(75, D("4500"), D("6000"), date(2026, 12, 15), date(2026, 12, 25))
    assert "75%" in m and "S/ 1,500.00" in m and "10 días" in m and "S/ 150.00 al día" in m
    assert "Pagas la tarjeta el 25/12" in m and "sueldo llega el vie 18/12" in m
    assert "Te pasaste por S/ 250.00" in p.mensaje(100, D("6250"), D("6000"), date(2026, 12, 20), date(2026, 12, 25))
    assert "Te quedan" in p.mensaje(90, D("5400"), D("6000"), date(2026, 12, 25), date(2026, 12, 25))  # sin dividir por 0


@pytest.mark.parametrize("texto, es_fijo", [
    ("DINERS CLUB PERU SA Consumo en Diners Club Perú SA", True),
    (" Pago de tarjeta de crédito BANBIF", True),
    ("GARCIA HIDALGO DIEGO W Transferencia a Garcia Hidalgo Diego W.", True),
    ("REGUL NRO CUOTAS Capital de cuota 2/48 de REGUL NRO CUOTAS (14/10/2026)", True),
    (" Interés de cuota 2/48 de REGUL NRO CUOTAS (14/10/2026)", True),
    ("AUNA ONCO ONLINE 1 Compra en AUNA ONCO ONLINE 1", True),
    ("Guillermo (psicólogo) Yapeo a Guillermo Atu*", True),
    ("DLC*UBER RIDES Compra en DLC*UBER RIDES", False),
    ("Clotilde (sobrina) Yapeo a Clotilde Sif*", False),
    ("MP*KRISTALL Compra en MP*KRISTALL", False),
    ("PLUZ ANTES ENEL DISTRIBUCION LUZ Pago de luz", True),
    ("SEDAPAL Pago de agua", True),
    ("MOVISTAR APP HOGAR Pago de servicio", True),
    ("RIMAC USD2 RECURRENCIA Compra en Rimac", True),
    (" Tarjeta VISA: gasto mensual por seguro de desgravamen", True),
    ("EBN*NETFLIX Compra en Netflix", True),
    ("GOOGLE GOOGLE*ONE 05M Compra en Google", True),
    ("GOOGLE ONE Compra en Google One", True),
    ("ANTHROPIC* CLAUDE SUB Compra en Anthropic", True),
    ("DLC*PEDIDOSYA FOOD Compra en PedidosYa", False),
    ("HUAMBRA Compra en Huambra", False),
])
def test_fijos_se_reconocen_y_lo_variable_no(texto, es_fijo):
    assert bool(re.search(p.PATRON_FIJOS, texto, re.IGNORECASE)) is es_fijo


def test_uber_se_reconoce_y_el_mensaje_lo_nombra():
    for texto in ("DLC*UBER RIDES Servicio de Uber", "PYU*UBER Uso de Uber"):
        assert re.search(p.PATRON_UBER, texto, re.IGNORECASE)
    assert not re.search(p.PATRON_UBER, "DLC*PEDIDOSYA FOOD Compra en PedidosYa", re.IGNORECASE)
    m = p.mensaje(90, D("900"), D("1000"), date(2026, 12, 15), date(2026, 12, 25), "de Uber")
    assert m.startswith("⚠️ Llevas el 90% de tu presupuesto de Uber del ciclo") and "S/ 100.00" in m
