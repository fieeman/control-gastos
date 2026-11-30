"""Lectura de los estados de cuenta de tarjeta de crédito VISA de BCP (EECC_VISA.PDF) y su conciliación.

Cada fila tiene fecha de proceso, fecha de consumo, descripción, tipo (CONSUMO, PAGO, CARGO, DEVOLUCION) y el
monto en la columna Soles o Dólares (con '-' si resta). Hay además cargos sin fecha (seguro de desgravamen,
intereses, comisiones) y el detalle de los planes de cuotas (capital + interés de la cuota del mes).
Se valida por moneda: saldo anterior + cargos - abonos = monto total facturado.

Qué se convierte en movimiento:
- CONSUMO no notificado por correo -> consumo_tarjeta (la categoría la pone el LLM); DEVOLUCION -> extorno.
- Cargos sin fecha -> comision (son costo real de la tarjeta).
- CUOTA DEL MES -> el interés siempre es costo (comision). El capital solo cuenta si la compra original no está
  registrada (compras anteriores a los datos); si está, ya se contó entera el día de la compra.
- PAGO -> nada: es el mismo dinero que sale de la cuenta (pago_tarjeta_propia, excluido del balance).
- PREPAGO de cuotas -> se registra excluido y marcado para revisar.

Además se guarda lo que queda por pagar de las compras en cuotas (no son movimientos: la compra ya contó):
- el capital aún por facturar ("¿Cómo está compuesta su deuda?" -> Compras Cuotas), que suma a la deuda;
- el detalle de cada plan (cuota n de N) y el "Plan de cuotas de los próximos 6 meses" del banco.
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from gastos_lib.estado_cuenta import MESES, _contraparte, _decimal, limpiar_pdf

TZ = ZoneInfo("America/Lima")
_FECHA = re.compile(r"^(\d{2})(Ene|Feb|Mar|Abr|May|Jun|Jul|Ago|Set|Sep|Oct|Nov|Dic)$", re.IGNORECASE)
_MONTO = re.compile(r"^\d{1,3}(?:,\d{3})*\.\d{2}-?$")
_CABECERA = re.compile(r"\d{4}-\d{2}XX-XXXX-(\d{4})\s+(\d{2})/(\d{2})/(\d{2})\s+(\d{2})/(\d{2})/(\d{2})")
_LIMITE = re.compile(r"Fecha l[ií]mite de pago\s*\n\s*(\d{2})/(\d{2})/(\d{2})")
_PLAN = re.compile(r"^(\d{2}\w{3}) (\d{2}\w{3}) (.+?) ([\d,]+\.\d{2}) (\d{2})/(\d{2}) [\d.]+ % "
                   r"([\d,]+\.\d{2}) ([\d,]+\.\d{2}) ([\d,]+\.\d{2})$")
_DEUDA_CUOTAS = re.compile(r"^Compras Cuotas ([\d,]+\.\d{2}) \(\*\*\) ([\d,]+\.\d{2}) \(\*\*\)", re.MULTILINE)
_MES_PLAN = re.compile(r"^(Ene|Feb|Mar|Abr|May|Jun|Jul|Ago|Set|Sep|Oct|Nov|Dic)-(\d{2})$")
TIPOS = {"CONSUMO", "PAGO", "CARGO", "DEVOLUCION"}
# Cargos sin fecha que pueden aparecer (con monto solo cuando no son cero)
CARGOS_SIN_FECHA = ("INTERESES", "COMISION POR USO DE CANALES", "ENVIO FISICO DE ESTADO DE CUENTA",
                    "GASTO MENSUAL POR SEGURO DE DESGRAVAMEN", "COMISION ANUAL POR MEMBRESIA")


@dataclass
class FilaTarjeta:
    linea: int
    fecha: date                 # fecha de consumo (la de proceso puede ser días después)
    descripcion: str
    tipo: str                   # CONSUMO | PAGO | CARGO | DEVOLUCION | CARGO_SIN_FECHA | OTRO
    moneda: str                 # PEN | USD
    monto: Decimal              # siempre positivo
    resta: bool                 # True: pago o devolución (baja la deuda)


@dataclass
class Cuota:
    moneda: str
    fecha_compra: date
    descripcion: str
    monto_compra: Decimal
    numero: int
    total_cuotas: int
    capital: Decimal
    interes: Decimal


@dataclass
class EstadoTarjeta:
    ultimos_digitos: str
    desde: date
    hasta: date                 # día de cierre
    fecha_limite: date | None
    saldo_anterior: dict[str, Decimal]
    total_facturado: dict[str, Decimal]
    filas: list[FilaTarjeta] = field(default_factory=list)
    cuotas: list[Cuota] = field(default_factory=list)
    deuda_cuotas: dict[str, Decimal] = field(default_factory=dict)  # capital de cuotas aún por facturar
    proyeccion: list[tuple[date, str, Decimal]] = field(default_factory=list)  # (mes en que se factura, moneda, monto)


def _fecha(texto: str, hasta: date) -> date:
    m = _FECHA.match(texto)
    f = date(hasta.year, MESES[m[2].upper()], int(m[1]))
    return f.replace(year=hasta.year - 1) if f > hasta + timedelta(days=31) else f


def _lineas(pagina) -> list[list[dict]]:
    lineas: list[list[dict]] = []
    for w in sorted(pagina.extract_words(), key=lambda w: (round(w["top"]), w["x0"])):
        if lineas and abs(lineas[-1][0]["top"] - w["top"]) < 3:
            lineas[-1].append(w)
        else:
            lineas.append([w])
    return [sorted(l, key=lambda w: w["x0"]) for l in lineas]


def _proyeccion(lineas: list[list[dict]]) -> list[tuple[date, str, Decimal]]:
    """Plan de cuotas de los próximos 6 meses: una fila de meses ('Oct-26 ... Mar-27'), debajo los montos en soles
    y luego 'En dólares' con los de dólares. Se lee por palabras: en el texto plano la fila de dólares sale cortada."""
    for k, l in enumerate(lineas):
        meses = [m for w in l if (m := _MES_PLAN.match(w["text"]))]
        if len(meses) != 6:
            continue
        meses = [date(2000 + int(m[2]), MESES[m[1].upper()], 1) for m in meses]
        plan: list[tuple[date, str, Decimal]] = []
        for siguiente in lineas[k + 1:k + 4]:
            textos = [w["text"] for w in siguiente]
            montos = [_decimal(t) for t in textos if _MONTO.match(t)]
            if len(montos) != 6:
                continue
            if textos[:2] == ["En", "dólares"]:
                plan += [(mes, "USD", monto) for mes, monto in zip(meses, montos)]
            elif len(textos) == 6 and not plan:
                plan += [(mes, "PEN", monto) for mes, monto in zip(meses, montos)]
        return plan
    return []


def leer(pdf_bytes: bytes, clave: str | None) -> EstadoTarjeta:
    import pdfplumber

    with pdfplumber.open(io.BytesIO(limpiar_pdf(pdf_bytes)), password=clave or "") as pdf:
        texto = "\n".join(p.extract_text() or "" for p in pdf.pages)
        cab = _CABECERA.search(texto)
        if not cab or "Estado de Cuenta Tarjeta" not in texto:
            raise ValueError("No es un estado de cuenta de tarjeta BCP reconocible")
        d1, m1, a1, d2, m2, a2 = (int(x) for x in cab.groups()[1:])
        desde, hasta = date(2000 + a1, m1, d1), date(2000 + a2, m2, d2)
        lim = _LIMITE.search(texto)
        fecha_limite = date(2000 + int(lim[3]), int(lim[2]), int(lim[1])) if lim else None

        saldo_anterior: dict[str, Decimal] = {}
        total: dict[str, Decimal] = {}
        filas: list[FilaTarjeta] = []
        proyeccion: list[tuple[date, str, Decimal]] = []
        fin = False  # después del total facturado vienen el detalle de cuotas y resúmenes (a veces en otra página)
        for pagina in pdf.pages:
            proyeccion = proyeccion or _proyeccion(_lineas(pagina))
            dolares = next((w for w in pagina.extract_words() if w["text"] == "Dólares"), None)
            if not dolares:
                continue
            corte = dolares["x0"]

            def moneda(w):
                return "USD" if w["x1"] > corte else "PEN"

            for l in _lineas(pagina):
                if l[0]["top"] <= dolares["top"] + 2 or fin:
                    continue
                textos = [w["text"] for w in l]
                montos = [w for w in l if _MONTO.match(w["text"])]
                sin_montos = " ".join(w["text"] for w in l if not _MONTO.match(w["text"]))
                if sin_montos == "SALDO ANTERIOR":
                    saldo_anterior.update({moneda(w): _decimal(w["text"].rstrip("-")) for w in montos})
                elif sin_montos == "MONTO TOTAL FACTURADO":
                    total.update({moneda(w): _decimal(w["text"].rstrip("-")) for w in montos})
                    fin = True
                elif sin_montos in CARGOS_SIN_FECHA and montos:
                    for w in montos:
                        filas.append(FilaTarjeta(len(filas) + 1, hasta, sin_montos.capitalize(), "CARGO_SIN_FECHA",
                                                 moneda(w), _decimal(w["text"].rstrip("-")), w["text"].endswith("-")))
                elif len(textos) >= 4 and _FECHA.match(textos[0]) and _FECHA.match(textos[1]) \
                        and _MONTO.match(textos[-1]) and "%" not in textos:
                    tipo = textos[-2] if textos[-2] in TIPOS else "OTRO"
                    desc = " ".join(textos[2:-2] if tipo != "OTRO" else textos[2:-1])
                    filas.append(FilaTarjeta(len(filas) + 1, _fecha(textos[1], hasta), desc, tipo, moneda(l[-1]),
                                             _decimal(textos[-1].rstrip("-")), textos[-1].endswith("-")))

        cuotas: list[Cuota] = []
        moneda_plan = None
        for linea in texto.splitlines():
            if linea.startswith("DETALLE PLAN CUOTAS"):
                moneda_plan = "USD" if "DOLARES" in linea else "PEN"
            elif moneda_plan and (m := _PLAN.match(linea)):
                cuotas.append(Cuota(moneda_plan, _fecha(m[2], hasta), m[3], _decimal(m[4]), int(m[5]), int(m[6]),
                                    _decimal(m[7]), _decimal(m[8])))

        deuda = _DEUDA_CUOTAS.search(texto)
        if not deuda:
            raise ValueError("No se encontró la composición de la deuda (Compras Cuotas) en el estado de cuenta")
        deuda_cuotas = {"PEN": _decimal(deuda[1]), "USD": _decimal(deuda[2])}

    ec = EstadoTarjeta(cab[1], desde, hasta, fecha_limite, saldo_anterior, total, filas, cuotas, deuda_cuotas,
                       proyeccion)
    validar(ec)
    return ec


def validar(ec: EstadoTarjeta) -> None:
    errores = []
    for moneda in ("PEN", "USD"):
        movido = sum((-f.monto if f.resta else f.monto for f in ec.filas if f.moneda == moneda), Decimal("0.00"))
        anterior = ec.saldo_anterior.get(moneda, Decimal("0.00"))
        facturado = ec.total_facturado.get(moneda, Decimal("0.00"))
        if anterior + movido != facturado:
            errores.append(f"{moneda}: {anterior} + {movido} != facturado {facturado}")
    cuotas_mes = {m: sum((c.capital + c.interes for c in ec.cuotas if c.moneda == m), Decimal("0.00"))
                  for m in ("PEN", "USD")}
    cargos_cuota = {m: sum((f.monto for f in ec.filas if f.tipo == "CARGO" and f.moneda == m), Decimal("0.00"))
                    for m in ("PEN", "USD")}
    if cuotas_mes != cargos_cuota:
        errores.append(f"las cuotas del detalle {cuotas_mes} no suman los cargos del mes {cargos_cuota}")
    if errores:
        raise ValueError("El estado de cuenta de la tarjeta no cuadra: " + "; ".join(errores))


# ------------------------------------------------------------------ carga y conciliación
DIAS_CONSUMO = 3  # la fecha de consumo del PDF y la del correo pueden diferir un par de días


def _medio_pago(cur, ec: EstadoTarjeta) -> int:
    cur.execute("INSERT INTO medio_pago (entidad, tipo, ultimos_digitos) VALUES ('BCP', 'tarjeta_credito', %s) "
                "ON CONFLICT DO NOTHING", (ec.ultimos_digitos,))
    cur.execute("SELECT id FROM medio_pago WHERE entidad = 'BCP' AND tipo = 'tarjeta_credito' AND ultimos_digitos = %s",
                (ec.ultimos_digitos,))
    return cur.fetchone()[0]


def _candidatos(cur, ec: EstadoTarjeta) -> list[dict]:
    """Movimientos de cualquier tarjeta de crédito BCP: al renovarla cambia el número y las notificaciones pueden
    seguir llegando con el anterior mientras el estado de cuenta ya usa el nuevo."""
    cur.execute(
        """SELECT m.id, (m.fecha_operacion AT TIME ZONE 'America/Lima')::date, m.direccion, m.moneda, m.monto,
                  m.tipo_operacion
           FROM movimiento m JOIN medio_pago mp ON mp.id = m.medio_pago_id
           WHERE mp.entidad = 'BCP' AND mp.tipo = 'tarjeta_credito' AND m.origen <> 'estado_cuenta'
             AND (m.fecha_operacion AT TIME ZONE 'America/Lima')::date BETWEEN %s AND %s
             AND NOT EXISTS (SELECT 1 FROM estado_cuenta_fila f WHERE f.movimiento_id = m.id)""",
        (ec.desde - timedelta(days=DIAS_CONSUMO), ec.hasta + timedelta(days=DIAS_CONSUMO)))
    return [{"id": r[0], "fecha": r[1], "direccion": r[2], "moneda": r[3], "monto": r[4], "tipo": r[5]}
            for r in cur.fetchall()]


def _emparejar(fecha: date, moneda: str, monto: Decimal, direccion: str, candidatos: list[dict],
               usados: set[int], dias: int = DIAS_CONSUMO) -> int | None:
    libres = [c for c in candidatos if c["id"] not in usados and c["direccion"] == direccion
              and c["moneda"] == moneda and c["monto"] == monto and abs((fecha - c["fecha"]).days) <= dias]
    return min(libres, key=lambda c: abs((fecha - c["fecha"]).days))["id"] if libres else None


def _compra_registrada(cur, c: Cuota) -> bool:
    """¿Ya está la compra original de este plan de cuotas? Por correo o creada desde un estado de cuenta, y en
    cualquier tarjeta BCP (al renovarla cambia el número)."""
    cur.execute(
        """SELECT 1 FROM movimiento m JOIN medio_pago mp ON mp.id = m.medio_pago_id
           WHERE mp.entidad = 'BCP' AND mp.tipo = 'tarjeta_credito' AND m.tipo_operacion = 'consumo_tarjeta'
             AND m.moneda = %s AND m.monto = %s AND COALESCE(m.descripcion, '') NOT LIKE 'Capital de cuota%%'
             AND (m.fecha_operacion AT TIME ZONE 'America/Lima')::date BETWEEN %s AND %s
           LIMIT 1""",
        (c.moneda, c.monto_compra, c.fecha_compra - timedelta(days=5), c.fecha_compra + timedelta(days=5)))
    return cur.fetchone() is not None


def _guardar_cuotas(cur, ids: dict[str, int], ec: EstadoTarjeta) -> None:
    """Lo que queda por pagar de las compras en cuotas. Se reemplaza entero: así también se completa en estados de
    cuenta cargados antes de que se guardara."""
    for moneda, ec_id in ids.items():
        cur.execute("UPDATE estado_cuenta SET deuda_cuotas = %s WHERE id = %s",
                    (ec.deuda_cuotas.get(moneda, Decimal("0.00")), ec_id))
        cur.execute("DELETE FROM estado_cuenta_cuota WHERE estado_cuenta_id = %s", (ec_id,))
        cur.execute("DELETE FROM estado_cuenta_proyeccion WHERE estado_cuenta_id = %s", (ec_id,))
    for n, c in enumerate(ec.cuotas, 1):
        cur.execute(
            """INSERT INTO estado_cuenta_cuota (estado_cuenta_id, linea, fecha_compra, descripcion, monto_compra,
                                                numero, total_cuotas, capital, interes)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (ids[c.moneda], n, c.fecha_compra, c.descripcion, c.monto_compra, c.numero, c.total_cuotas, c.capital,
             c.interes))
    for mes, moneda, monto in ec.proyeccion:
        cur.execute("INSERT INTO estado_cuenta_proyeccion (estado_cuenta_id, mes, monto) VALUES (%s, %s, %s)",
                    (ids[moneda], mes, monto))


def guardar_y_conciliar(conn, message_id: str, ec: EstadoTarjeta, categorias_llm: dict[str, str]) -> dict[str, int]:
    conteo = {"conciliadas": 0, "creadas": 0, "sin_movimiento": 0}

    def insertar_mov(cur, mp_id, tipo, direccion, moneda, monto, fecha, categoria, descripcion,
                     excluir=False, revisar=False, contraparte=None) -> int:
        cur.execute(
            """INSERT INTO movimiento (origen, medio_pago_id, contraparte_id, tipo_operacion, direccion, monto, moneda,
                                       fecha_operacion, categoria_ia, descripcion, excluir_balance, requiere_revision)
               VALUES ('estado_cuenta', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (mp_id, _contraparte(cur, "comercio", contraparte), tipo, direccion, monto, moneda,
             datetime.combine(fecha, time(12, 0), tzinfo=TZ), categoria, descripcion, excluir, revisar))
        conteo["creadas"] += 1
        return cur.fetchone()[0]

    try:
        with conn.cursor() as cur:
            mp_id = _medio_pago(cur, ec)
            ids: dict[str, int] = {}
            repetido = False
            for moneda in ("PEN", "USD"):
                cur.execute(
                    """INSERT INTO estado_cuenta (message_id, tipo, moneda, medio_pago_id, tipo_cuenta, desde, hasta,
                                                  fecha_limite_pago, saldo_anterior, total_cargos, total_abonos,
                                                  saldo_final)
                       VALUES (%s, 'tarjeta', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (medio_pago_id, moneda, desde, hasta) DO NOTHING RETURNING id""",
                    (message_id, moneda, mp_id, f"TARJETA VISA *{ec.ultimos_digitos}", ec.desde, ec.hasta,
                     ec.fecha_limite, ec.saldo_anterior.get(moneda, Decimal("0.00")),
                     sum((f.monto for f in ec.filas if f.moneda == moneda and not f.resta), Decimal("0.00")),
                     sum((f.monto for f in ec.filas if f.moneda == moneda and f.resta), Decimal("0.00")),
                     ec.total_facturado.get(moneda, Decimal("0.00"))))
                fila = cur.fetchone()
                if fila is None:
                    cur.execute("SELECT id FROM estado_cuenta WHERE medio_pago_id = %s AND moneda = %s AND desde = %s "
                                "AND hasta = %s", (mp_id, moneda, ec.desde, ec.hasta))
                    fila, repetido = cur.fetchone(), True
                ids[moneda] = fila[0]
            _guardar_cuotas(cur, ids, ec)
            if repetido:  # las filas ya se conciliaron al cargarlo: solo se actualiza lo de las cuotas
                conn.commit()
                return {"repetido": 1}

            candidatos = _candidatos(cur, ec)
            usados: set[int] = set()
            for f in ec.filas:
                mov_id, conciliado = None, False
                if f.tipo in ("CONSUMO", "DEVOLUCION", "OTRO") and not f.descripcion.upper().startswith("PREPAGO"):
                    direccion = "abono" if f.resta else "cargo"
                    mov_id = _emparejar(f.fecha, f.moneda, f.monto, direccion, candidatos, usados)
                    if mov_id:
                        usados.add(mov_id)
                        conciliado = True
                        conteo["conciliadas"] += 1
                    elif f.resta:
                        mov_id = insertar_mov(cur, mp_id, "extorno", "abono", f.moneda, f.monto, f.fecha, "otros",
                                              f"Devolución: {f.descripcion}")
                    else:
                        mov_id = insertar_mov(cur, mp_id, "consumo_tarjeta", "cargo", f.moneda, f.monto, f.fecha,
                                              categorias_llm.get(f.descripcion, "otros"),
                                              f"Compra en {f.descripcion}", contraparte=f.descripcion.upper())
                elif f.descripcion.upper().startswith("PREPAGO"):
                    mov_id = insertar_mov(cur, mp_id, "otro", "cargo", f.moneda, f.monto, f.fecha, "prestamos",
                                          "Prepago de compra en cuotas", excluir=True, revisar=True)
                elif f.tipo == "CARGO_SIN_FECHA" and not f.resta:
                    mov_id = insertar_mov(cur, mp_id, "comision", "cargo", f.moneda, f.monto, f.fecha,
                                          "comisiones_impuestos", f"Tarjeta VISA: {f.descripcion.lower()}")
                else:  # PAGO (sale de la cuenta) y CARGO (cuota del mes: se desglosa abajo)
                    conteo["sin_movimiento"] += 1
                cur.execute(
                    """INSERT INTO estado_cuenta_fila (estado_cuenta_id, linea, fecha, descripcion, monto, direccion,
                                                       movimiento_id, conciliado)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                    (ids[f.moneda], f.linea, f.fecha, f"{f.tipo}: {f.descripcion}", f.monto,
                     "abono" if f.resta else "cargo", mov_id, conciliado))

            # Cuotas del mes: interés = costo; capital = solo si la compra original no está registrada
            for c in ec.cuotas:
                etiqueta = f"cuota {c.numero}/{c.total_cuotas} de {c.descripcion} ({c.fecha_compra:%d/%m/%Y})"
                if c.interes > 0:
                    insertar_mov(cur, mp_id, "comision", "cargo", c.moneda, c.interes, ec.hasta,
                                 "comisiones_impuestos", f"Interés de {etiqueta}")
                if not _compra_registrada(cur, c):
                    insertar_mov(cur, mp_id, "consumo_tarjeta", "cargo", c.moneda, c.capital, ec.hasta,
                                 categorias_llm.get(c.descripcion, "otros"), f"Capital de {etiqueta}",
                                 contraparte=c.descripcion.upper())
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return conteo
