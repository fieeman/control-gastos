"""Estados de cuenta: reglas, validación y conciliación (sin PDFs reales: llevan datos personales).

La conciliación contra Postgres se prueba con GASTOS_TEST_DSN, igual que test_carga_postgres.py.
"""
import os
from datetime import date
from decimal import Decimal

import pytest

from conftest import RAIZ
from gastos_lib import estado_cuenta as ecm
from gastos_lib.estado_cuenta import EstadoCuenta, Fila


def _fila(desc, monto, direccion="cargo", fecha=date(2026, 9, 10), linea=1):
    return Fila(linea, fecha, desc, Decimal(monto), direccion)


def _ec(filas, saldo_anterior="1000.00"):
    cargos = sum((f.monto for f in filas if f.direccion == "cargo"), Decimal("0.00"))
    abonos = sum((f.monto for f in filas if f.direccion == "abono"), Decimal("0.00"))
    ant = Decimal(saldo_anterior)
    return EstadoCuenta("CUENTA SUELDO BCP", "193-33047735-0-49", "PEN", date(2026, 9, 1), date(2026, 9, 30),
                        ant, cargos, abonos, ant - cargos + abonos, filas)


@pytest.mark.parametrize("dia_mes, esperado", [
    ("31AGO", date(2026, 8, 31)),   # movimiento del mes anterior en el estado de septiembre
    ("15SET", date(2026, 9, 15)),
])
def test_fecha_toma_el_anio_del_periodo(dia_mes, esperado):
    assert ecm._fecha(dia_mes, date(2026, 9, 1), date(2026, 9, 30)) == esperado


def test_fecha_de_diciembre_en_el_estado_de_enero():
    assert ecm._fecha("31DIC", date(2027, 1, 1), date(2027, 1, 31)) == date(2026, 12, 31)


def test_ultimos_digitos_como_en_las_notificaciones():
    assert _ec([]).ultimos_digitos == "5049"


def test_validar_detecta_un_estado_que_no_cuadra():
    ec = _ec([_fila("CHIFA GUO", "22.00")])
    ec.saldo_final += Decimal("1.00")
    with pytest.raises(ValueError, match="no cuadra"):
        ecm.validar(ec)


@pytest.mark.parametrize("desc, direccion, tipo, categoria, excluir", [
    ("TRAN.CTAS.PROP.BM", "cargo", "transferencia_propia", "transferencias", True),
    ("WARDA", "cargo", "transferencia_propia", "transferencias", True),
    ("S.CPDADM0006186323", "cargo", "transferencia_propia", "transferencias", True),  # ahorro en Tyba
    ("PAG.T.PROP.VISA.BM", "cargo", "pago_tarjeta_propia", "transferencias", True),
    ("HABERES 5TA.CCE", "abono", "abono", "ingresos", False),
    ("DE DINERS CLUB PER", "abono", "abono", "prestamos", True),      # préstamo recibido: no es ingreso
    ("DINERS CLUB PERU S", "cargo", "pago_servicio", "otros", False),  # pago de la tarjeta Diners: sí es gasto
    ("PAGO.TC.", "cargo", "pago_servicio", "prestamos", False),
    ("Yape Maria Per", "cargo", "yapeo_plin_enviado", "transferencias", False),
    ("Yape Adela Ren", "abono", "yapeo_plin_recibido", "ingresos", False),
    ("PLIN-GERMAN ATUNCA", "cargo", "yapeo_plin_enviado", "transferencias", False),
    ("EXT PLIN-GERMAN AT", "abono", "extorno", "otros", False),
    ("TRAN.CTAS.TERC.BM", "cargo", "transferencia_enviada", "transferencias", False),
    ("TRANSF.BCO.INTERBA", "abono", "transferencia_recibida", "ingresos", False),
    ("IMPUESTO ITF", "cargo", "comision", "comisiones_impuestos", False),
    ("PLUZ000001818736", "cargo", "pago_servicio", "servicios_hogar", False),
    ("CHIFA GUO", "cargo", "consumo_tarjeta", None, False),             # comercio: la categoría la pone el LLM
])
def test_clasificar(desc, direccion, tipo, categoria, excluir):
    c = ecm.clasificar(_fila(desc, "10.00", direccion))
    assert (c.tipo_operacion, c.categoria, c.excluir_balance) == (tipo, categoria, excluir)


def test_clasificar_yape_guarda_la_contraparte():
    c = ecm.clasificar(_fila("Yape Maria Per", "26.00"))
    assert (c.contraparte_tipo, c.contraparte) == ("persona", "MARIA PER")


def test_categorizar_valida_las_categorias_del_llm():
    def llm(sistema, mensaje, esquema):
        assert mensaje.splitlines() == ["CHIFA GUO", "EBN*NETFLIX", "RARO"]  # únicas y ordenadas
        return ('{"items": [{"descripcion": "CHIFA GUO", "categoria": "alimentacion"},'
                ' {"descripcion": "EBN*NETFLIX", "categoria": "inventada"}]}')
    r = ecm.categorizar(["EBN*NETFLIX", "CHIFA GUO", "RARO", "CHIFA GUO"], llm, ["alimentacion", "otros"])
    assert r == {"CHIFA GUO": "alimentacion", "EBN*NETFLIX": "otros", "RARO": "otros"}


def test_emparejar_exacto_y_con_comision():
    f = _fila("PAGO.TC.", "961.06", fecha=date(2026, 8, 8))
    candidatos = [
        {"id": 1, "fecha": date(2026, 8, 8), "direccion": "cargo", "monto_pen": Decimal("957.06"), "tipo": "pago_servicio"},
        {"id": 2, "fecha": date(2026, 8, 20), "direccion": "cargo", "monto_pen": Decimal("961.06"), "tipo": "pago_servicio"},
    ]
    assert ecm._emparejar(f, candidatos, set()) == 1       # el del 20/08 está fuera de la ventana de fechas
    yape = _fila("Yape Maria Per", "26.00")
    otro = {"id": 3, "fecha": date(2026, 9, 10), "direccion": "cargo", "monto_pen": Decimal("25.00"), "tipo": "yapeo_plin_enviado"}
    assert ecm._emparejar(yape, [otro], set()) is None    # 1 sol de diferencia en un monto chico: es otro
    bbva = _fila("TRANSF.BCO.BBVA", "13263.97")
    grande = {"id": 6, "fecha": date(2026, 9, 10), "direccion": "cargo", "monto_pen": Decimal("13194.00"),
              "tipo": "transferencia_enviada"}
    assert ecm._emparejar(bbva, [grande], set()) == 6       # interbancaria: S/ 69.97 (0.5 %) de comisión
    interbank = _fila("TRAN.CEL.BM.INTERB", "544.80")
    yapeo = {"id": 4, "fecha": date(2026, 9, 10), "direccion": "cargo", "monto_pen": Decimal("540.00"), "tipo": "yapeo_plin_enviado"}
    assert ecm._emparejar(interbank, [yapeo], set()) == 4   # envío a otro banco: S/ 4.80 de comisión


# ------------------------------------------------------------------ integración con Postgres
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
        # Un yapeo que ya llegó por correo, con la billetera Yape
        cur.execute("INSERT INTO correo_raw (message_id, remitente, texto, estado) VALUES ('m1', 'x@yape.pe', 't', 'cargado')")
        cur.execute("INSERT INTO medio_pago (entidad, tipo, ultimos_digitos) VALUES ('Yape', 'billetera_digital', '321')")
        cur.execute("""INSERT INTO movimiento (message_id, medio_pago_id, tipo_operacion, direccion, monto, moneda,
                                               fecha_operacion, categoria_ia)
                       VALUES ('m1', 1, 'yapeo_plin_enviado', 'cargo', 26.00, 'PEN', '2026-09-10 12:29-05', 'transferencias')""")
    c.commit()
    yield c
    c.close()


def test_guardar_y_conciliar(conn):
    ec = _ec([
        _fila("Yape Maria Per", "26.00", linea=1),                          # ya existe: se concilia
        _fila("HABERES 5TA.CCE", "8059.21", "abono", linea=2),                 # no llegó por correo: se crea
        _fila("CHIFA GUO", "22.00", linea=3),
        _fila("TRAN.CTAS.PROP.BM", "500.00", linea=4),
    ])
    r = ecm.guardar_y_conciliar(conn, "eecc1", ec, {"CHIFA GUO": "alimentacion"})
    assert r == {"conciliadas": 1, "creadas": 3}
    assert ecm.guardar_y_conciliar(conn, "eecc2", ec, {}) == {"repetido": 1}  # mismo periodo en otro correo
    assert ecm.ya_cargado(conn, "eecc1") and not ecm.ya_cargado(conn, "eecc2")

    with conn.cursor() as cur:
        cur.execute("SELECT descripcion, categoria, monto_pen, excluir_balance FROM v_movimientos "
                    "WHERE origen = 'estado_cuenta' ORDER BY monto_pen")
        assert cur.fetchall() == [
            ("Compra en CHIFA GUO", "alimentacion", Decimal("22.00"), False),
            ("Transferencia entre mis cuentas", "transferencias", Decimal("500.00"), True),
            ("Sueldo", "ingresos", Decimal("8059.21"), False),
        ]
        cur.execute("SELECT count(*) FROM movimiento")
        assert cur.fetchone()[0] == 4  # el yapeo no se duplicó


def test_emparejar_registro_manual_aproximado():
    sueldo = _fila("HABERES 5TA.CCE", "8059.21", "abono", fecha=date(2026, 9, 18))
    manual = {"id": 5, "fecha": date(2026, 9, 20), "direccion": "abono", "monto_pen": Decimal("8059.20"),
              "tipo": "abono", "origen": "manual"}
    assert ecm._emparejar(sueldo, [manual], set()) == 5
    de_correo = {**manual, "origen": "correo"}
    assert ecm._emparejar(sueldo, [de_correo], set()) is None  # a lo que llega por correo no se le tolera


def test_saldo_inicial_automatico_y_prioridad_del_manual(conn):
    ecm.guardar_y_conciliar(conn, "eecc1", _ec([_fila("CHIFA GUO", "22.00")], saldo_anterior="3175.66"), {})
    ecm.actualizar_saldo_inicial(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT mes, monto_pen, origen FROM saldo_inicial")
        assert cur.fetchall() == [(date(2026, 9, 1), Decimal("3175.66"), "estado_cuenta")]
        cur.execute("SELECT saldo_cuentas_pen FROM v_saldo_mensual WHERE mes = '2026-09-01'")
        assert cur.fetchone()[0] == Decimal("3153.66")
        cur.execute("DELETE FROM saldo_inicial; INSERT INTO saldo_inicial (mes, monto_pen) VALUES ('2026-09-01', 5000)")
    conn.commit()
    ecm.actualizar_saldo_inicial(conn)  # no pisa el manual
    with conn.cursor() as cur:
        cur.execute("SELECT monto_pen, origen FROM saldo_inicial")
        assert cur.fetchall() == [(Decimal("5000.00"), "manual")]


def test_limpiar_pdf_quita_las_marcas_de_impresion():
    assert ecm.limpiar_pdf(b"$BOP$%PDF-1.5\n...\n%%EOF$EOP$$BOP$$EOP$") == b"%PDF-1.5\n...\n%%EOF"
    with pytest.raises(ValueError):
        ecm.limpiar_pdf(b"<html>no es un pdf</html>")


class _PaginaFalsa:
    def __init__(self, texto):
        self.texto = texto

    def extract_text(self):
        return self.texto


class _PdfFalso:
    def __init__(self, texto):
        self.pages = [_PaginaFalsa(texto)]


CORRIENTE = """ESTADO DE CUENTA CORRIENTE
PAGINA 1 DE 1
DEL 01/08/2026 AL31/08/2026
CALLE FALSA 123 SOLES 515-7884400-0-22
RESUMEN DEL MES
01/08/2026 EFECTIVO OTROS CHEQUES OTROS ACREEDORESDEUDORES 31/08/2026
1,000.00 0.00 500.00 0.00 300.10 0.00 0.00 1,199.90 900.00
ACTIVIDADES
DESCRIPCION LUGAR HORA NUM OPER CARGO / ABONO SALDO
13-08 TRAN.CEL.BM. BPI 17:53 393264 300.00- 700.00
20-08 IMPUESTO ITF INT .10- 699.90
29-08 TRAN.CTAS.PROP.BM ¥ BPI 10:27 749597 500.00 1,199.90
-----------------------------------------------------------------
"""


def test_leer_cuenta_corriente():
    ec = ecm._leer_corriente(_PdfFalso(CORRIENTE))
    assert (ec.tipo, ec.ultimos_digitos, ec.desde, ec.hasta) == ("corriente", "0022", date(2026, 8, 1), date(2026, 8, 31))
    assert (ec.saldo_anterior, ec.total_cargos, ec.total_abonos, ec.saldo_final) == (
        Decimal("1000.00"), Decimal("300.10"), Decimal("500.00"), Decimal("1199.90"))
    assert [(f.fecha.day, f.descripcion, f.monto, f.direccion) for f in ec.filas] == [
        (13, "TRAN.CEL.BM.", Decimal("300.00"), "cargo"),
        (20, "IMPUESTO ITF", Decimal("0.10"), "cargo"),
        (29, "TRAN.CTAS.PROP.BM", Decimal("500.00"), "abono"),
    ]


def test_leer_cuenta_corriente_valida_el_saldo_de_cada_fila():
    with pytest.raises(ValueError, match="fila 1"):
        ecm._leer_corriente(_PdfFalso(CORRIENTE.replace("300.00- 700.00", "300.00- 710.00")))



def test_conciliar_con_comision_la_registra_como_gasto(conn):
    with conn.cursor() as cur:  # el movimiento de la fixture pasa a ser un envío interbancario de S/ 540
        cur.execute("UPDATE movimiento SET monto = 540.00, tipo_operacion = 'transferencia_enviada' WHERE message_id = 'm1'")
    conn.commit()
    r = ecm.guardar_y_conciliar(conn, "eecc1", _ec([_fila("TRAN.CEL.BM.INTERB", "544.80", fecha=date(2026, 9, 11))]), {})
    assert r == {"conciliadas": 1, "creadas": 0, "comisiones": 1}
    with conn.cursor() as cur:
        cur.execute("SELECT tipo_operacion, monto_pen, categoria FROM v_movimientos WHERE origen = 'estado_cuenta'")
        assert cur.fetchall() == [("comision", Decimal("4.80"), "comisiones_impuestos")]



def test_emparejar_todas_prioriza_las_coincidencias_exactas():
    # El yapeo de 140 (primero en el estado) no debe quedarse con la transferencia de 135 que es de otra fila
    filas = [_fila("Yape Clotilde Sif", "140.00", fecha=date(2026, 7, 21), linea=1),
             _fila("TRAN.CTAS.TERC.BM", "135.00", fecha=date(2026, 7, 22), linea=2)]
    transferencia = {"id": 9, "fecha": date(2026, 7, 22), "direccion": "cargo", "monto_pen": Decimal("135.00"),
                     "tipo": "transferencia_enviada"}
    assert ecm.emparejar_todas(filas, [transferencia]) == {2: 9}
    # y un yapeo nunca se empareja por "comisión"
    assert ecm._emparejar(filas[0], [{**transferencia, "monto_pen": Decimal("136.00"), "fecha": date(2026, 7, 21)}],
                          set()) is None
