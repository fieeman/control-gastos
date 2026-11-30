"""Prueba de integración contra un Postgres real.

    GASTOS_TEST_DSN=postgresql://gastos_app:...@localhost:5432/gastos_test pytest tests/test_carga_postgres.py

Usa una BD vacía y desechable: recrea el esquema completo.
"""
import os

import pytest

from conftest import RAIZ
from gastos_lib import db
from gastos_lib.extraccion import Extraccion, normalizar
from gastos_lib.parsing import parsear_correo

DSN = os.environ.get("GASTOS_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="define GASTOS_TEST_DSN para correr esta prueba")


@pytest.fixture(params=["psycopg2", "psycopg"])  # PostgresHook puede entregar cualquiera de los dos
def conn(request):
    driver = pytest.importorskip(request.param)
    c = driver.connect(DSN)
    with c.cursor() as cur:
        cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        cur.execute((RAIZ / "postgres" / "schema.sql").read_text(encoding="utf-8"))
    c.commit()
    yield c
    c.close()


def _ingestar_y_extraer(conn, raw, respuesta, nombre, message_id):
    c = parsear_correo(raw(nombre))
    db.insertar_correos(conn, [{
        "message_id": message_id, "thread_id": "t", "rfc822_message_id": c.rfc822_message_id,
        "remitente": c.remitente, "remitente_nombre": c.remitente_nombre, "asunto": c.asunto,
        "fecha_correo": c.fecha_correo, "texto": c.texto,
    }])
    (pend,) = [p for p in db.correos_por_extraer(conn, 10, 3) if p["message_id"] == message_id]
    resp = respuesta(nombre)
    reg = normalizar(Extraccion.model_validate_json(resp), remitente=pend["remitente"],
                     fecha_correo=pend["fecha_correo"], texto=pend["texto"])
    db.guardar_resultado(conn, message_id, estado="extraido", modelo="test", respuesta_ia=resp, extraccion=reg)


def test_carga_completa(conn, raw, respuesta):
    assert db.ids_existentes(conn, ["m1"]) == set()
    _ingestar_y_extraer(conn, raw, respuesta, "yape_yapeo_enviado", "m1")
    _ingestar_y_extraer(conn, raw, respuesta, "bcp_consumo_debito", "m2")
    assert db.ids_existentes(conn, ["m1", "m2", "m3"]) == {"m1", "m2"}

    assert db.cargar_movimientos(conn) == {"cargado": 2}
    assert db.cargar_movimientos(conn) == {}  # idempotente

    # el mismo correo reenviado (otro message_id, misma operación) no duplica
    _ingestar_y_extraer(conn, raw, respuesta, "bcp_consumo_debito", "m3")
    assert db.cargar_movimientos(conn) == {"duplicado": 1}

    with conn.cursor() as cur:
        cur.execute("SELECT entidad, medio_pago, contraparte, monto, categoria, fecha_local::text "
                    "FROM v_movimientos ORDER BY fecha_operacion")
        filas = cur.fetchall()
        assert [(f[0], f[1], f[2], str(f[3]), f[4], f[5]) for f in filas] == [
            ("Yape", "Yape billetera_digital *321", "MARIA PER*", "26.00", "transferencias", "2026-10-15 12:29:00"),
            ("BCP", "BCP tarjeta_debito *1234", "MOVISTAR APP MOVIL", "2.95", "telefonia_internet", "2026-10-16 11:33:00"),
        ]

        # override por contraparte: aplica también a movimientos ya cargados
        cur.execute("UPDATE contraparte SET categoria = 'alimentacion' WHERE nombre = 'MARIA PER*'")
        cur.execute("SELECT mes::text, categoria, gasto_neto_pen::text FROM v_gastos_mensuales ORDER BY categoria")
        assert cur.fetchall() == [("2026-10-01", "alimentacion", "26.00"), ("2026-10-01", "telefonia_internet", "2.95")]
    conn.commit()


def _cargar_usd(conn, message_id, texto, **cambios):
    from datetime import datetime, timezone

    fecha = datetime(2026, 10, 10, 3, 2, tzinfo=timezone.utc)   # 9 oct 22:02 en Lima (viernes)
    db.insertar_correos(conn, [{
        "message_id": message_id, "thread_id": "t", "rfc822_message_id": None,
        "remitente": "notificaciones@notificacionesbcp.com.pe", "remitente_nombre": "BCP",
        "asunto": "Consumo", "fecha_correo": fecha, "texto": texto,
    }])
    base = {
        "es_movimiento": True, "motivo_descarte": None, "tipo_operacion": "consumo_tarjeta",
        "monto": 15.99, "moneda": "USD", "monto_cargado": None, "moneda_cargo": None, "tipo_cambio": None,
        "fecha_hora_operacion": "2026-10-09T22:02", "numero_operacion": None,
        "medio_pago": {"tipo": "tarjeta_credito", "entidad": "BCP", "ultimos_digitos": "5555"},
        "contraparte": {"tipo": "comercio", "nombre": "NETFLIX.COM", "identificador": None},
        "categoria": "suscripciones", "descripcion": "Netflix",
    }
    reg = normalizar(Extraccion.model_validate({**base, **cambios}),
                     remitente="notificaciones@notificacionesbcp.com.pe", fecha_correo=fecha, texto=texto)
    db.guardar_resultado(conn, message_id, estado="extraido", modelo="test", extraccion=reg)


def test_dolares_consolidados_en_soles(conn):
    from datetime import date
    from decimal import Decimal

    from gastos_lib import tipo_cambio

    texto = "Realizaste un consumo de US$ 15.99 con tu Tarjeta de Crédito BCP ************5555 en NETFLIX.COM"
    _cargar_usd(conn, "usd-sin-tc", texto)
    _cargar_usd(conn, "usd-correo", texto.replace("15.99", "20.00") + " | Monto cargado | S/ 75.40",
                monto=20.0, monto_cargado=75.4, moneda_cargo="PEN")
    assert db.cargar_movimientos(conn) == {"cargado": 2}

    def filas():
        with conn.cursor() as cur:
            cur.execute("SELECT message_id, moneda, monto::text, monto_pen::text, tipo_cambio::text, "
                        "fuente_tipo_cambio FROM v_movimientos ORDER BY message_id")
            return cur.fetchall()

    # sin TC del BCRP todavía: el que no trae conversión queda sin monto_pen
    assert filas() == [("usd-correo", "USD", "20.00", "75.40", "3.7700", "correo"),
                       ("usd-sin-tc", "USD", "15.99", None, None, None)]

    # TC del jueves 8 (el viernes 9 no hay dato): se usa el último publicado
    tipo_cambio.guardar(conn, [(date(2026, 10, 8), Decimal("3.391"))], fuente="BCRP PD04640PD")
    assert filas()[1] == ("usd-sin-tc", "USD", "15.99", "54.22", "3.3910", "BCRP PD04640PD 2026-10-08")

    with conn.cursor() as cur:
        cur.execute("SELECT categoria, n_cargos, gasto_neto_pen::text, gasto_usd::text, sin_tipo_cambio "
                    "FROM v_gastos_mensuales")
        assert cur.fetchall() == [("suscripciones", 2, "129.62", "35.99", 0)]
