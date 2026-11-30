"""Estados de cuenta de la tarjeta VISA: validación y conciliación (sin PDFs reales: llevan datos personales)."""
import os
from datetime import date
from decimal import Decimal

import pytest

from conftest import RAIZ
from gastos_lib import estado_tarjeta as et
from gastos_lib.estado_tarjeta import Cuota, EstadoTarjeta, FilaTarjeta

D = Decimal


def _ec(filas, cuotas=(), anterior=None):
    anterior = anterior or {"PEN": D("100.00"), "USD": D("0.00")}
    total = {m: anterior[m] + sum((-f.monto if f.resta else f.monto for f in filas if f.moneda == m), D("0.00"))
             for m in ("PEN", "USD")}
    return EstadoTarjeta("5678", date(2026, 8, 26), date(2026, 9, 27), date(2026, 10, 20), anterior, total,
                         list(filas), list(cuotas))


def _f(linea, desc, tipo, monto, moneda="PEN", resta=False, fecha=date(2026, 9, 5)):
    return FilaTarjeta(linea, fecha, desc, tipo, moneda, D(monto), resta)


def test_fecha_con_mes_en_minusculas():
    assert et._fecha("31Ago", date(2026, 9, 27)) == date(2026, 8, 31)


def test_validar_detecta_descuadre_y_cuotas_que_no_suman():
    ec = _ec([_f(1, "UBER", "CONSUMO", "10.00")])
    ec.total_facturado["PEN"] += D("1.00")
    with pytest.raises(ValueError, match="no cuadra"):
        et.validar(ec)
    cuota = Cuota("PEN", date(2026, 6, 21), "MOVIL BUS", D("656.00"), 4, 4, D("175.45"), D("7.94"))
    with pytest.raises(ValueError, match="cuotas"):
        et.validar(_ec([_f(1, "CUOTA DEL MES", "CARGO", "183.00")], [cuota]))  # 175.45 + 7.94 = 183.39


DSN = os.environ.get("GASTOS_TEST_DSN")


@pytest.fixture
def conn():
    if not DSN:
        pytest.skip("define GASTOS_TEST_DSN para correr esta prueba")
    psycopg = pytest.importorskip("psycopg")
    c = psycopg.connect(DSN)
    with c.cursor() as cur:
        cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        cur.execute((RAIZ / "postgres" / "schema.sql").read_text(encoding="utf-8"))
        # Consumo notificado por correo en la tarjeta anterior (*9012) y en la actual (*5678)
        cur.execute("INSERT INTO correo_raw (message_id, remitente, texto, estado) VALUES "
                    "('m1', 'x@bcp', 't', 'cargado'), ('m2', 'x@bcp', 't', 'cargado'), ('m3', 'x@bcp', 't', 'cargado')")
        cur.execute("INSERT INTO medio_pago (entidad, tipo, ultimos_digitos) VALUES "
                    "('BCP', 'tarjeta_credito', '5678'), ('BCP', 'tarjeta_credito', '9012')")
        cur.execute("""INSERT INTO movimiento (message_id, medio_pago_id, tipo_operacion, direccion, monto, moneda,
                                               fecha_operacion, categoria_ia) VALUES
                       ('m1', 1, 'consumo_tarjeta', 'cargo', 19.90, 'PEN', '2026-09-04 20:00-05', 'transporte'),
                       ('m2', 2, 'consumo_tarjeta', 'cargo', 656.00, 'PEN', '2026-06-21 10:00-05', 'viajes'),
                       ('m3', 2, 'consumo_tarjeta', 'cargo', 59.90, 'PEN', '2026-09-06 13:00-05', 'alimentacion')""")
    c.commit()
    yield c
    c.close()


def test_guardar_y_conciliar_tarjeta(conn):
    filas = [
        _f(1, "PAGO BANCA MOVIL", "PAGO", "100.00", resta=True),                       # sale de la cuenta: nada
        _f(2, "DLC*UBER RIDES LIMA PE", "CONSUMO", "19.90", fecha=date(2026, 9, 4)),   # ya notificado
        _f(8, "OHASHI MAKI", "CONSUMO", "59.90", fecha=date(2026, 9, 6)),              # notificado con la *9012
        _f(3, "ANTHROPIC* CLAUDE SUB", "CONSUMO", "23.60", "USD"),                     # nuevo, en dólares
        _f(4, "PYU*UBER LIMA PE", "DEVOLUCION", "18.90", resta=True),                  # nuevo: extorno
        _f(5, "Gasto mensual por seguro de desgravamen", "CARGO_SIN_FECHA", "12.91"),  # comisión
        _f(6, "CUOTA DEL MES", "CARGO", "183.39"),
        _f(7, "CUOTA DEL MES", "CARGO", "73.72", "USD"),
    ]
    cuotas = [
        Cuota("PEN", date(2026, 6, 21), "MOVIL BUS ECOMMER", D("656.00"), 4, 4, D("175.45"), D("7.94")),  # compra registrada
        Cuota("USD", date(2026, 3, 1), "COMPRA ANTIGUA", D("200.00"), 3, 3, D("70.99"), D("2.73")),       # no registrada
    ]
    ec = _ec(filas, cuotas)
    r = et.guardar_y_conciliar(conn, "visa1", ec, {"ANTHROPIC* CLAUDE SUB": "suscripciones"})
    assert r == {"conciliadas": 2, "creadas": 6, "sin_movimiento": 3}
    assert et.guardar_y_conciliar(conn, "visa2", ec, {}) == {"repetido": 1}

    with conn.cursor() as cur:
        cur.execute("""SELECT tipo_operacion, direccion, moneda, monto::text AS monto_txt, categoria, excluir_balance
                       FROM v_movimientos WHERE origen = 'estado_cuenta' ORDER BY moneda, monto""")
        assert cur.fetchall() == [
            ("comision", "cargo", "PEN", "7.94", "comisiones_impuestos", False),     # interés de la cuota
            ("comision", "cargo", "PEN", "12.91", "comisiones_impuestos", False),    # desgravamen
            ("extorno", "abono", "PEN", "18.90", "otros", False),
            ("comision", "cargo", "USD", "2.73", "comisiones_impuestos", False),
            ("consumo_tarjeta", "cargo", "USD", "23.60", "suscripciones", False),
            ("consumo_tarjeta", "cargo", "USD", "70.99", "otros", False),            # capital: compra no registrada
        ]
        cur.execute("SELECT moneda, saldo_anterior::text, saldo_final::text FROM estado_cuenta ORDER BY moneda")
        assert cur.fetchall() == [("PEN", "100.00", "257.20"), ("USD", "0.00", "97.32")]


def _w(texto, x0):
    return {"text": texto, "x0": x0, "x1": x0 + 20, "top": 0}


def test_proyeccion_lee_meses_soles_y_dolares():
    meses = ["Ago-26", "Set-26", "Oct-26", "Nov-26", "Dic-26", "Ene-27"]
    lineas = [
        [_w(m, 100 + 42 * i) for i, m in enumerate(meses)] + [_w("MILLAS", 380)],
        [_w(t, 104 + 42 * i) for i, t in enumerate(["183.40", "183.40", "0.00", "0.00", "0.00", "0.00"])],
        [_w("En", 45), _w("soles", 54)],
        [_w("En", 45), _w("dólares", 54)]
        + [_w(t, 108 + 42 * i) for i, t in enumerate(["73.72", "73.72", "0.00", "0.00", "0.00", "0.00"])],
    ]
    plan = et._proyeccion(lineas)
    assert len(plan) == 12
    assert plan[:2] == [(date(2026, 8, 1), "PEN", D("183.40")), (date(2026, 9, 1), "PEN", D("183.40"))]
    assert plan[5] == (date(2027, 1, 1), "PEN", D("0.00"))
    assert plan[6:8] == [(date(2026, 8, 1), "USD", D("73.72")), (date(2026, 9, 1), "USD", D("73.72"))]
    assert et._proyeccion([[_w("Sin", 0), _w("plan", 30)]]) == []


def test_guarda_cuotas_pendientes_y_las_completa_en_los_ya_cargados(conn):
    from gastos_lib.estado_cuenta import ya_cargado

    filas = [_f(1, "CUOTA DEL MES", "CARGO", "183.40"), _f(2, "CUOTA DEL MES", "CARGO", "73.72", "USD")]
    cuotas = [
        Cuota("PEN", date(2026, 6, 21), "MOVIL BUS ECOMMER", D("656.00"), 2, 4, D("160.62"), D("22.78")),
        Cuota("USD", date(2026, 7, 9), "PASE CUOTAS BM", D("200.00"), 3, 3, D("70.99"), D("2.73")),
    ]
    ec = _ec(filas, cuotas)
    ec.deuda_cuotas = {"PEN": D("343.33"), "USD": D("0.00")}
    ec.proyeccion = [(date(2026, 10, 1), "PEN", D("183.40")), (date(2026, 11, 1), "PEN", D("183.40")),
                     (date(2026, 10, 1), "USD", D("0.00"))]
    et.guardar_y_conciliar(conn, "visa1", ec, {})
    assert ya_cargado(conn, "visa1")

    # Cargado con la versión anterior (sin el resumen de cuotas): se vuelve a leer y solo se completa el resumen
    with conn.cursor() as cur:
        cur.execute("UPDATE estado_cuenta SET deuda_cuotas = NULL")
        cur.execute("DELETE FROM estado_cuenta_cuota")
        cur.execute("SELECT count(*) FROM movimiento")
        movimientos = cur.fetchone()[0]
    conn.commit()
    assert not ya_cargado(conn, "visa1")
    assert et.guardar_y_conciliar(conn, "visa1", ec, {}) == {"repetido": 1}
    assert ya_cargado(conn, "visa1")

    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM movimiento")
        assert cur.fetchone()[0] == movimientos
        cur.execute("SELECT moneda, deuda_cuotas::text FROM estado_cuenta ORDER BY moneda")
        assert cur.fetchall() == [("PEN", "343.33"), ("USD", "0.00")]
        cur.execute("""SELECT moneda, descripcion, cuotas_restantes, cuota_mensual::text, por_pagar::text
                       FROM v_cuotas_por_pagar""")
        assert cur.fetchall() == [("PEN", "MOVIL BUS ECOMMER", 2, "183.40", "366.80")]  # la de USD ya terminó
        cur.execute("SELECT mes, moneda, monto_pen::text FROM v_cuotas_proximos_meses ORDER BY mes")
        assert cur.fetchall() == [(date(2026, 10, 1), "PEN", "183.40"), (date(2026, 11, 1), "PEN", "183.40")]
        cur.execute("SELECT mes, deuda_tarjetas_pen::text, deuda_cuotas_pen::text FROM v_saldo_mensual")
        assert cur.fetchall() == [(date(2026, 9, 1), "283.40", "343.33")]  # USD: sin tipo de cambio


def test_flujo_de_caja_cuenta_la_tarjeta_cuando_se_paga(conn):
    with conn.cursor() as cur:
        cur.execute("INSERT INTO medio_pago (entidad, tipo, ultimos_digitos) VALUES ('BCP', 'cuenta_bancaria', '5049') "
                    "RETURNING id")
        cuenta = cur.fetchone()[0]
        cur.execute("""INSERT INTO movimiento (origen, medio_pago_id, tipo_operacion, direccion, monto, moneda,
                                               fecha_operacion, categoria_ia, excluir_balance) VALUES
                       ('estado_cuenta', %(c)s, 'pago_servicio', 'cargo', 100, 'PEN', '2026-09-10 10:00-05',
                        'servicios_hogar', false),
                       ('estado_cuenta', %(c)s, 'pago_tarjeta_propia', 'cargo', 500, 'PEN', '2026-10-15 10:00-05',
                        'transferencias', true),
                       ('estado_cuenta', %(c)s, 'transferencia_propia', 'cargo', 50, 'PEN', '2026-10-16 10:00-05',
                        'transferencias', true)""", {"c": cuenta})
        cur.execute("SELECT vista, mes, gastos_pen::text FROM v_balance_por_vista ORDER BY vista, mes")
        assert cur.fetchall() == [
            ("caja", date(2026, 9, 1), "100.00"),        # solo lo que salió de la cuenta
            ("caja", date(2026, 10, 1), "500.00"),       # el pago de la tarjeta
            ("devengado", date(2026, 6, 1), "656.00"),   # consumos con tarjeta, el día de la compra
            ("devengado", date(2026, 9, 1), "179.80"),
        ]
        cur.execute("SELECT count(*) FROM v_balance_mensual")
        assert cur.fetchone()[0] == 2


def test_saldo_hoy_parte_del_ultimo_cierre(conn):
    et.guardar_y_conciliar(conn, "visa1", _ec([_f(1, "UBER", "CONSUMO", "19.90", fecha=date(2026, 9, 4))]), {})
    with conn.cursor() as cur:
        cur.execute("INSERT INTO medio_pago (entidad, tipo, ultimos_digitos) VALUES "
                    "('BCP', 'cuenta_bancaria', '5049'), ('BCP', 'cuenta_bancaria', '0022') RETURNING id")
        sueldo, boda = (r[0] for r in cur.fetchall())
        cur.execute("""INSERT INTO estado_cuenta (message_id, tipo, medio_pago_id, tipo_cuenta, desde, hasta,
                                                  saldo_anterior, total_cargos, total_abonos, saldo_final) VALUES
                       ('a9', 'ahorros', %s, 'CUENTA SUELDO', '2026-09-01', '2026-09-30', 900, 0, 100, 1000),
                       ('c9', 'corriente', %s, 'CUENTA CORRIENTE', '2026-09-01', '2026-09-30', 500, 0, 0, 500)""",
                    (sueldo, boda))
        cur.execute("INSERT INTO correo_raw (message_id, remitente, texto, estado) VALUES "
                    "('t1', 'x@bcp', 'Desde | Clasica **** 5049 Enviado a | Cuenta corriente **** 0022', 'cargado')")
        cur.execute("""INSERT INTO movimiento (origen, message_id, medio_pago_id, tipo_operacion, direccion, monto,
                                               moneda, fecha_operacion, categoria_ia, excluir_balance) VALUES
                       ('estado_cuenta', NULL, %(s)s, 'pago_tarjeta_propia', 'cargo', 50, 'PEN',
                        '2026-09-28 10:00-05', 'transferencias', true),        -- antes del cierre de la cuenta
                       ('estado_cuenta', NULL, %(s)s, 'pago_servicio', 'cargo', 30, 'PEN', '2026-10-05 10:00-05',
                        'servicios_hogar', false),
                       ('correo', 't1', %(s)s, 'transferencia_propia', 'cargo', 400, 'PEN', '2026-10-06 10:00-05',
                        'transferencias', true),                               -- pasa a la cuenta *0022
                       ('estado_cuenta', NULL, %(s)s, 'transferencia_propia', 'abono', 200, 'PEN',
                        '2026-10-07 10:00-05', 'transferencias', true),        -- retiro del wardadito: entra
                       ('estado_cuenta', NULL, 1, 'consumo_tarjeta', 'cargo', 70, 'PEN', '2026-10-08 10:00-05',
                        'otros', false)""", {"s": sueldo})
        cur.execute("SELECT cuenta, saldo_pen::text FROM v_saldo_hoy_cuentas ORDER BY cuenta")
        assert cur.fetchall() == [("CUENTA CORRIENTE *0022", "900.00"), ("CUENTA SUELDO *5049", "770.00")]
        cur.execute("""SELECT saldo_cuentas_pen::text, facturado_pen::text, pagado_pen::text, consumos_pen::text,
                              deuda_tarjeta_pen::text, neto_pen::text FROM v_saldo_hoy""")
        # tarjeta (cierre 27/09): 119.90 facturado - 50 pagado + 70 consumido
        assert cur.fetchone() == ("1670.00", "119.90", "50.00", "70.00", "139.90", "1530.10")

        # Pago total el 12/10 (lo dice el correo): queda solo lo consumido desde el día anterior (11/10)
        cur.execute("INSERT INTO correo_raw (message_id, remitente, texto, estado) VALUES "
                    "('p1', 'x@bcp', 'Tipo de pago | Pago total', 'cargado')")
        cur.execute("""INSERT INTO movimiento (message_id, medio_pago_id, tipo_operacion, direccion, monto, moneda,
                                               fecha_operacion, categoria_ia, excluir_balance) VALUES
                       ('p1', %(s)s, 'pago_tarjeta_propia', 'cargo', 140, 'PEN', '2026-10-12 09:00-05',
                        'transferencias', true)""", {"s": sueldo})
        cur.execute("""INSERT INTO movimiento (origen, medio_pago_id, tipo_operacion, direccion, monto, moneda,
                                               fecha_operacion, categoria_ia) VALUES
                       ('estado_cuenta', 1, 'consumo_tarjeta', 'cargo', 25, 'PEN', '2026-10-11 20:00-05', 'otros')""")
        cur.execute("SELECT pago_total_el, saldo_cuentas_pen::text, deuda_tarjeta_pen::text FROM v_saldo_hoy")
        assert cur.fetchone() == (date(2026, 10, 12), "1530.00", "25.00")
