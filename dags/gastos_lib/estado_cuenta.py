"""Lectura de los estados de cuenta de BCP de cuentas en soles: ahorros ("Movimientos de tu Cuenta de Ahorros",
EECC_AHORRO.PDF) y cuenta corriente (los que se piden en la app y llegan como "Constancia de envío de Estado de
Cuenta"). Ver `leer`.

El PDF viene protegido con clave. Cada página tiene la tabla
    FECHA PROC. | FECHA VALOR | DESCRIPCION | CARGOS / DEBE | ABONOS / HABER
y el texto plano no distingue cargo de abono: lo decide la columna en la que está impreso el monto, así que
se leen las palabras con su posición. El resultado se valida con el propio PDF:
    saldo anterior - total cargos + total abonos = saldo final, y la suma de las filas = los totales.
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

MESES = {"ENE": 1, "FEB": 2, "MAR": 3, "ABR": 4, "MAY": 5, "JUN": 6,
         "JUL": 7, "AGO": 8, "SET": 9, "SEP": 9, "OCT": 10, "NOV": 11, "DIC": 12}
_FECHA = re.compile(r"^(\d{2})(ENE|FEB|MAR|ABR|MAY|JUN|JUL|AGO|SET|SEP|OCT|NOV|DIC)$")
_MONTO = re.compile(r"^\d{1,3}(?:,\d{3})*\.\d{2}$")
_PERIODO = re.compile(r"DEL (\d{2})/(\d{2})/(\d{2}) AL (\d{2})/(\d{2})/(\d{2})")
_CUENTA = re.compile(r"(\d{3}-\d{8}-\d-\d{2})\s+(SOLES|DOLARES|DÓLARES)")


@dataclass
class Fila:
    linea: int
    fecha: date
    descripcion: str
    monto: Decimal
    direccion: str  # 'cargo' | 'abono'


@dataclass
class EstadoCuenta:
    tipo_cuenta: str          # "CUENTA SUELDO BCP"
    codigo_cuenta: str        # "193-33047735-0-49"
    moneda: str               # PEN | USD
    desde: date
    hasta: date
    saldo_anterior: Decimal
    total_cargos: Decimal
    total_abonos: Decimal
    saldo_final: Decimal
    filas: list[Fila] = field(default_factory=list)
    tipo: str = "ahorros"     # ahorros | corriente

    @property
    def ultimos_digitos(self) -> str:
        """Los 4 últimos dígitos, como los muestran las notificaciones ("**** 5049")."""
        return re.sub(r"\D", "", self.codigo_cuenta)[-4:]


def _decimal(texto: str) -> Decimal:
    return Decimal(texto.replace(",", ""))


def _fecha(dia_mes: str, desde: date, hasta: date) -> date:
    """'31AGO' en el estado del 01/09/26 al 30/09/26 -> 2026-08-31 (el año sale del periodo)."""
    m = _FECHA.match(dia_mes)
    fecha = date(hasta.year, MESES[m[2]], int(m[1]))
    if fecha > hasta + timedelta(days=31):  # p. ej. 31DIC en el estado de enero
        fecha = fecha.replace(year=hasta.year - 1)
    return fecha


def _lineas(pagina) -> list[list[dict]]:
    """Agrupa las palabras de la página en líneas (misma altura, con tolerancia)."""
    lineas: list[list[dict]] = []
    for w in sorted(pagina.extract_words(keep_blank_chars=False), key=lambda w: (round(w["top"]), w["x0"])):
        if lineas and abs(lineas[-1][0]["top"] - w["top"]) < 3:
            lineas[-1].append(w)
        else:
            lineas.append([w])
    return [sorted(l, key=lambda w: w["x0"]) for l in lineas]


def limpiar_pdf(pdf_bytes: bytes) -> bytes:
    """Los PDF que BCP envía a pedido vienen envueltos en marcas de impresión ('$BOP$%PDF-1.5 ... %%EOF$EOP$'):
    sin quitarlas no se pueden abrir. Las referencias internas del PDF cuentan desde '%PDF', así que basta recortar."""
    inicio, fin = pdf_bytes.find(b"%PDF"), pdf_bytes.rfind(b"%%EOF")
    if inicio < 0:
        raise ValueError("El adjunto no es un PDF")
    return pdf_bytes[inicio:fin + 5 if fin >= 0 else None]


def leer(pdf_bytes: bytes, clave: str | None) -> EstadoCuenta:
    """Estado de cuenta de ahorros o de cuenta corriente (lo detecta por el título)."""
    import pdfplumber

    with pdfplumber.open(io.BytesIO(limpiar_pdf(pdf_bytes)), password=clave or "") as pdf:
        texto_p1 = pdf.pages[0].extract_text() or ""
        if "ESTADO DE CUENTA CORRIENTE" in texto_p1.upper():
            return _leer_corriente(pdf)
        periodo = _PERIODO.search(texto_p1)
        cuenta = _CUENTA.search(texto_p1)
        if not periodo or not cuenta:
            raise ValueError("No es un estado de cuenta de ahorros BCP reconocible (sin periodo o código de cuenta)")
        d1, m1, a1, d2, m2, a2 = (int(x) for x in periodo.groups())
        desde, hasta = date(2000 + a1, m1, d1), date(2000 + a2, m2, d2)
        tipo_cuenta = texto_p1.splitlines()[0].replace("Estado de Cuenta de Ahorros", "").strip()

        filas: list[Fila] = []
        saldo_anterior = total_cargos = total_abonos = saldo_final = None
        for pagina in pdf.pages:
            # Los montos van alineados a la derecha: un cargo termina antes de donde empieza "ABONOS"
            palabras = pagina.extract_words()
            abonos = next((w for w in palabras if w["text"] == "ABONOS"), None)
            if not abonos:
                continue
            corte = abonos["x0"]
            encabezado = abonos["top"]

            lineas = _lineas(pagina)
            for i, l in enumerate(lineas):
                if l[0]["top"] <= encabezado + 2:
                    continue
                textos = [w["text"] for w in l]
                if textos[:2] == ["SALDO", "ANTERIOR"] and _MONTO.match(textos[-1]):
                    saldo_anterior = _decimal(textos[-1])
                elif textos[0] == "TOTAL" and textos[1:2] == ["MOVIMIENTO"]:
                    # Los totales de cargos y abonos van en la línea anterior; el saldo final, en la siguiente
                    previa = [w for w in lineas[i - 1] if _MONTO.match(w["text"])]
                    for w in previa:
                        if w["x1"] < corte:
                            total_cargos = _decimal(w["text"])
                        else:
                            total_abonos = _decimal(w["text"])
                    siguiente = [w for w in lineas[i + 1] if _MONTO.match(w["text"])] if i + 1 < len(lineas) else []
                    if siguiente:
                        saldo_final = _decimal(siguiente[-1]["text"])
                elif len(textos) >= 4 and _FECHA.match(textos[0]) and _FECHA.match(textos[1]) \
                        and _MONTO.match(textos[-1]):
                    monto_w = l[-1]
                    descripcion = " ".join(t for t in textos[2:-1] if t != "*").strip()
                    filas.append(Fila(
                        linea=len(filas) + 1,
                        fecha=_fecha(textos[0], desde, hasta),
                        descripcion=descripcion,
                        monto=_decimal(monto_w["text"]),
                        direccion="cargo" if monto_w["x1"] < corte else "abono",
                    ))

    if None in (saldo_anterior, saldo_final):
        raise ValueError("No se encontró el saldo anterior o el saldo final")
    # Un mes sin cargos o sin abonos no imprime ese total
    total_cargos = total_cargos or Decimal("0.00")
    total_abonos = total_abonos or Decimal("0.00")
    ec = EstadoCuenta(tipo_cuenta, cuenta[1], "PEN" if cuenta[2] == "SOLES" else "USD", desde, hasta,
                      saldo_anterior, total_cargos, total_abonos, saldo_final, filas)
    validar(ec)
    return ec


_PERIODO_CTE = re.compile(r"DEL (\d{2})/(\d{2})/(\d{4}) AL ?(\d{2})/(\d{2})/(\d{4})")
_CUENTA_CTE = re.compile(r"(SOLES|DOLARES)\s+(\d{3}-\d{7}-\d-\d{2})")
_MONTO_CTE = re.compile(r"^\d{0,3}(?:,\d{3})*\.\d{2}-?$")   # ".05-" (ITF) o "1,000.00-" (cargo)
_FECHA_CTE = re.compile(r"^(\d{2})-(\d{2})$")
_MEDIOS_CTE = {"VEN", "CAJ", "POS", "TLC", "INT", "BPT", "BPI"}


def _leer_corriente(pdf) -> EstadoCuenta:
    """Cuenta corriente: un resumen del mes (saldo anterior, abonos, cargos, saldo final) y la tabla
        FECHA PROC. | FECHA VALOR | DESCRIPCION | LUGAR | MED.AT | HORA | NUM OPER | CARGO / ABONO | SALDO
    donde el monto lleva '-' si es cargo y SALDO es el saldo después de cada operación (se valida fila a fila)."""
    texto = "\n".join(p.extract_text() or "" for p in pdf.pages)
    periodo, cuenta = _PERIODO_CTE.search(texto), _CUENTA_CTE.search(texto)
    if not periodo or not cuenta:
        raise ValueError("No es un estado de cuenta corriente BCP reconocible (sin periodo o código de cuenta)")
    d1, m1, a1, d2, m2, a2 = (int(x) for x in periodo.groups())
    desde, hasta = date(a1, m1, d1), date(a2, m2, d2)

    lineas = texto.splitlines()
    # Resumen: A saldo anterior, B y C abonos, D y E cargos, F intereses acreedores, G deudores, H saldo final
    i = next(i for i, l in enumerate(lineas) if l.startswith("RESUMEN DEL MES"))
    resumen = next(l for l in lineas[i:] if len(l.split()) >= 8 and all(_MONTO_CTE.match(x) for x in l.split()))
    a, b, c, d, e, f_, g, h = (_decimal(x) for x in resumen.split()[:8])

    filas: list[Fila] = []
    saldo = a
    errores = []
    for l in lineas[lineas.index("ACTIVIDADES"):] if "ACTIVIDADES" in lineas else []:
        tokens = l.split()
        if len(tokens) < 4 or not _FECHA_CTE.match(tokens[0]) or not _MONTO_CTE.match(tokens[-2]):
            continue
        monto_txt, saldo_txt = tokens[-2], tokens[-1]
        medio = [t for t in tokens[1:-2] if t != "¥"]
        # Al final de la descripción van el medio de atención, la hora y el número de operación
        while medio and (medio[-1] in _MEDIOS_CTE or re.fullmatch(r"\d{2}:\d{2}|\d{4,}", medio[-1])):
            medio.pop()
        dia, mes = _FECHA_CTE.match(tokens[0]).groups()
        fecha = date(hasta.year, int(mes), int(dia))
        if fecha > hasta + timedelta(days=31):
            fecha = fecha.replace(year=hasta.year - 1)
        monto = _decimal(monto_txt.rstrip("-"))
        direccion = "cargo" if monto_txt.endswith("-") else "abono"
        saldo += -monto if direccion == "cargo" else monto
        if saldo != _decimal(saldo_txt.rstrip("-")) * (-1 if saldo_txt.endswith("-") else 1):
            errores.append(f"fila {len(filas) + 1}: saldo {saldo} != {saldo_txt}")
        filas.append(Fila(len(filas) + 1, fecha, " ".join(medio), monto, direccion))
    if errores:
        raise ValueError("El estado de cuenta corriente no cuadra: " + "; ".join(errores[:3]))

    ec = EstadoCuenta("CUENTA CORRIENTE BCP", cuenta[2], "PEN" if cuenta[1] == "SOLES" else "USD", desde, hasta,
                      a, d + e + g, b + c + f_, h, filas, tipo="corriente")
    validar(ec)
    return ec


def validar(ec: EstadoCuenta) -> None:
    cargos = sum((f.monto for f in ec.filas if f.direccion == "cargo"), Decimal("0.00"))
    abonos = sum((f.monto for f in ec.filas if f.direccion == "abono"), Decimal("0.00"))
    errores = []
    if cargos != ec.total_cargos:
        errores.append(f"cargos leídos {cargos} != total del PDF {ec.total_cargos}")
    if abonos != ec.total_abonos:
        errores.append(f"abonos leídos {abonos} != total del PDF {ec.total_abonos}")
    if ec.saldo_anterior - ec.total_cargos + ec.total_abonos != ec.saldo_final:
        errores.append(f"{ec.saldo_anterior} - {ec.total_cargos} + {ec.total_abonos} != saldo final {ec.saldo_final}")
    if errores:
        raise ValueError("El estado de cuenta no cuadra: " + "; ".join(errores))


# ------------------------------------------------------------------ clasificación por descripción
@dataclass
class Clasificacion:
    tipo_operacion: str
    categoria: str | None          # None: la decide el LLM (consumos con descripción de comercio)
    descripcion: str
    excluir_balance: bool = False
    contraparte_tipo: str | None = None
    contraparte: str | None = None


_PERSONA = re.compile(r"^(?:Yape|Pago YAPE (?:a|de)|PLIN-|EXT PLIN-)\s*(.+)$", re.IGNORECASE)


def clasificar(f: Fila) -> Clasificacion:
    """Reglas para las descripciones de BCP. El orden importa: la primera que coincide gana."""
    d = f.descripcion.upper()
    cargo = f.direccion == "cargo"
    persona = _PERSONA.match(f.descripcion)
    nombre = re.sub(r"\s+", " ", persona[1]).strip().upper() if persona else None

    if d.startswith("TRAN.CTAS.PROP"):
        return Clasificacion("transferencia_propia", "transferencias", "Transferencia entre mis cuentas", True)
    # Ahorro: el dinero sale de tus cuentas BCP (no es gasto, pero sí baja el saldo de las cuentas)
    if d.startswith("WARDA"):
        return Clasificacion("transferencia_propia", "transferencias", "Ahorro en wardadito", True)
    if d.startswith("S.CPDADM") and cargo:
        return Clasificacion("transferencia_propia", "transferencias", "Ahorro en Tyba", True)
    if d.startswith("PAG.T.PROP"):
        return Clasificacion("pago_tarjeta_propia", "transferencias", "Pago de tarjeta de crédito propia", True)
    if d.startswith("HABERES") and not cargo:
        return Clasificacion("abono", "ingresos", "Sueldo")
    if d.startswith("DE DINERS") and not cargo:
        # Préstamo recibido: es deuda, no ingreso
        return Clasificacion("abono", "prestamos", "Préstamo de Diners Club", True)
    if d.startswith("DINERS CLUB") and cargo:
        return Clasificacion("pago_servicio", "otros", "Pago de tarjeta Diners (sin detalle de consumos)")
    if d.startswith("PAGO.TC.") and cargo:
        return Clasificacion("pago_servicio", "prestamos", "Pago de tarjeta de otro banco")
    if d.startswith(("EXT ", "EXT.")) and not cargo:
        return Clasificacion("extorno", "otros", f"Extorno: {f.descripcion[4:].strip()}",
                             contraparte_tipo="persona" if nombre else None, contraparte=nombre)
    if persona:
        app = "Plin" if "PLIN" in d else "Yape"
        if cargo:
            return Clasificacion("yapeo_plin_enviado", "transferencias", f"{app} a {nombre.title()}",
                                 contraparte_tipo="persona", contraparte=nombre)
        return Clasificacion("yapeo_plin_recibido", "ingresos", f"{app} de {nombre.title()}",
                             contraparte_tipo="persona", contraparte=nombre)
    if d.startswith(("TRAN.", "TRANSF.")):
        if cargo:
            return Clasificacion("transferencia_enviada", "transferencias", "Transferencia enviada")
        return Clasificacion("transferencia_recibida", "ingresos", "Transferencia recibida")
    if d.startswith("DEPOSITO") and not cargo:
        return Clasificacion("abono", "ingresos", "Depósito")
    if d.startswith(("IMPUESTO ITF", "COM.", "COMISION", "MANTENIM")):
        return Clasificacion("comision", "comisiones_impuestos", f.descripcion.title())
    if d.startswith(("SEDA", "PLUZ", "LUZ DEL SUR", "CALIDDA")):
        return Clasificacion("pago_servicio", "servicios_hogar", f"Pago de servicio {f.descripcion.split()[0].title()}")
    if cargo:  # el resto de cargos son consumos con la tarjeta de débito: la categoría la pone el LLM
        return Clasificacion("consumo_tarjeta", None, f"Compra en {f.descripcion}",
                             contraparte_tipo="comercio", contraparte=f.descripcion.upper())
    return Clasificacion("abono", "ingresos", f"Abono: {f.descripcion}")


PROMPT_CATEGORIAS = """Clasifica comercios de Perú según la descripción que aparece en un estado de cuenta bancario.
Las descripciones vienen truncadas o con prefijos de pasarelas de pago (YQ-, IZI*, CULQI, EBN*, DLC*, PAYU*).
Usa SOLO estas categorías: {categorias}.
Si no estás seguro, usa "otros". Devuelve una entrada por cada descripción, con el mismo texto."""


def categorizar(descripciones: list[str], llamar_json, categorias: list[str], tanda: int = 40) -> dict[str, str]:
    """Pide al LLM la categoría de cada descripción de comercio, por tandas.

    `llamar_json(sistema, mensaje, esquema) -> str` es la llamada al LLM (Ollama o Gemini) con salida estructurada.
    Lo que no vuelva o venga con una categoría inválida queda como 'otros'.
    """
    import json

    esquema = {
        "type": "object",
        "properties": {"items": {"type": "array", "items": {
            "type": "object",
            "properties": {"descripcion": {"type": "string"}, "categoria": {"type": "string", "enum": categorias}},
            "required": ["descripcion", "categoria"],
        }}},
        "required": ["items"],
    }
    sistema = PROMPT_CATEGORIAS.format(categorias=", ".join(categorias))
    resultado: dict[str, str] = {}
    unicas = sorted(set(descripciones))
    for i in range(0, len(unicas), tanda):
        grupo = unicas[i:i + tanda]
        respuesta = json.loads(llamar_json(sistema, "\n".join(grupo), esquema))
        for item in respuesta.get("items", []):
            if item.get("descripcion") in grupo and item.get("categoria") in categorias:
                resultado[item["descripcion"]] = item["categoria"]
    return {d: resultado.get(d, "otros") for d in unicas}


# ------------------------------------------------------------------ carga y conciliación
# El correo de una transferencia o pago a otro banco muestra el monto sin la comisión: S/ 4 por pagar una tarjeta
# de otro banco, ~0.5 % en una transferencia interbancaria grande. La diferencia se registra como comisión.
TOLERANCIA_COMISION = Decimal("5.00")
TOLERANCIA_COMISION_PCT = Decimal("0.01")
# Solo estas operaciones cobran comisión (interbancarias y pagos a otros bancos); un yapeo o una transferencia
# dentro de BCP no, así que una diferencia ahí significa que es otro movimiento.
COBRA_COMISION = re.compile(r"INTERB|BCO\.|PAGO\.TC", re.IGNORECASE)
MINIMO_CON_COMISION = Decimal("50.00")
DIAS_CONCILIACION = 2
# Lo registrado a mano es aproximado (S/ 8,059.20 por 8,059.21, el día que lo anotaste y no el del abono)
DIAS_MANUAL = 5


def actualizar_saldo_inicial(conn) -> None:
    """Saldo inicial = saldo anterior del primer estado de cuenta de ahorros, salvo que haya uno manual."""
    with conn.cursor() as cur:
        cur.execute("SELECT saldo_inicial_automatico()")
    conn.commit()


def ya_cargado(conn, message_id: str) -> bool:
    with conn.cursor() as cur:
        # Los de tarjeta cargados antes de guardar las cuotas pendientes se vuelven a leer para completarlas
        cur.execute("SELECT 1 FROM estado_cuenta WHERE message_id = %s "
                    "AND (tipo <> 'tarjeta' OR deuda_cuotas IS NOT NULL)", (message_id,))
        return cur.fetchone() is not None


def _medio_pago(cur, ec: EstadoCuenta) -> int:
    cur.execute(
        "INSERT INTO medio_pago (entidad, tipo, ultimos_digitos) VALUES ('BCP', 'cuenta_bancaria', %s) "
        "ON CONFLICT DO NOTHING", (ec.ultimos_digitos,))
    cur.execute("SELECT id FROM medio_pago WHERE entidad = 'BCP' AND tipo = 'cuenta_bancaria' AND ultimos_digitos = %s",
                (ec.ultimos_digitos,))
    return cur.fetchone()[0]


def _contraparte(cur, tipo: str | None, nombre: str | None) -> int | None:
    if not tipo or not nombre:
        return None
    cur.execute("INSERT INTO contraparte (tipo, nombre, identificador) VALUES (%s, %s, '') ON CONFLICT DO NOTHING",
                (tipo, nombre))
    cur.execute("SELECT id FROM contraparte WHERE tipo = %s AND nombre = %s AND identificador = ''", (tipo, nombre))
    return cur.fetchone()[0]


def _candidatos(cur, medio_pago_id: int, ec: EstadoCuenta) -> list[dict]:
    """Movimientos que pueden aparecer en el estado de cuenta: los de la propia cuenta y los de la billetera y
    la tarjeta de débito (se debitan de ella). Excluye los que ya se conciliaron con otro estado de cuenta."""
    cur.execute(
        """SELECT m.id, (m.fecha_operacion AT TIME ZONE 'America/Lima')::date, m.direccion,
                  CASE WHEN m.moneda = 'PEN' THEN m.monto WHEN m.moneda_cargo = 'PEN' THEN m.monto_cargado END,
                  m.tipo_operacion, m.origen
           FROM movimiento m
           LEFT JOIN medio_pago mp ON mp.id = m.medio_pago_id
           WHERE (m.medio_pago_id = %s OR mp.tipo IN ('billetera_digital', 'tarjeta_debito')
                  OR (m.origen = 'manual' AND m.medio_pago_id IS NULL))
             AND m.origen <> 'estado_cuenta'
             AND (m.fecha_operacion AT TIME ZONE 'America/Lima')::date BETWEEN %s AND %s
             AND NOT EXISTS (SELECT 1 FROM estado_cuenta_fila f WHERE f.movimiento_id = m.id)""",
        (medio_pago_id, ec.desde - timedelta(days=DIAS_MANUAL), ec.hasta + timedelta(days=DIAS_MANUAL)))
    return [{"id": r[0], "fecha": r[1], "direccion": r[2], "monto_pen": r[3], "tipo": r[4], "origen": r[5]}
            for r in cur.fetchall()]


def _emparejar(f: Fila, candidatos: list[dict], usados: set[int], solo_exactos: bool = False) -> int | None:
    def dias(c: dict) -> int:
        return abs((f.fecha - c["fecha"]).days)

    libres = [c for c in candidatos if c["id"] not in usados and c["direccion"] == f.direccion
              and c["monto_pen"] is not None
              and dias(c) <= (DIAS_MANUAL if c.get("origen") == "manual" else DIAS_CONCILIACION)]
    exactos = [c for c in libres if c["monto_pen"] == f.monto]
    if solo_exactos:
        return min(exactos, key=dias)["id"] if exactos else None
    # Con comisión: el correo de una transferencia o un pago a otro banco muestra el monto sin la comisión.
    # Solo desde S/ 50: en montos chicos, 5 soles de diferencia ya puede ser otro movimiento.
    con_comision = [c for c in libres if f.direccion == "cargo" and c["monto_pen"] >= MINIMO_CON_COMISION
                    and COBRA_COMISION.search(f.descripcion)
                    and c["tipo"] in ("pago_servicio", "transferencia_enviada", "yapeo_plin_enviado")
                    and Decimal("0") < f.monto - c["monto_pen"]
                    <= max(TOLERANCIA_COMISION, c["monto_pen"] * TOLERANCIA_COMISION_PCT)]
    manuales = [c for c in libres if c.get("origen") == "manual"
                and abs(f.monto - c["monto_pen"]) <= max(Decimal("1.00"), f.monto * Decimal("0.005"))]
    for grupo in (exactos, con_comision, manuales):
        if grupo:
            return min(grupo, key=dias)["id"]
    return None


def emparejar_todas(filas: list[Fila], candidatos: list[dict]) -> dict[int, int]:
    """{linea: id de movimiento}. Primero todas las coincidencias exactas y después las aproximadas (comisión,
    registros manuales): así una fila no se queda con el movimiento que le corresponde exactamente a otra."""
    usados: set[int] = set()
    pares: dict[int, int] = {}
    for solo_exactos in (True, False):
        for f in filas:
            if f.linea not in pares and (mov_id := _emparejar(f, candidatos, usados, solo_exactos)):
                pares[f.linea] = mov_id
                usados.add(mov_id)
    return pares


def guardar_y_conciliar(conn, message_id: str, ec: EstadoCuenta, categorias_llm: dict[str, str]) -> dict[str, int]:
    """Guarda el estado de cuenta, concilia cada fila y crea los movimientos que faltan. Una transacción."""
    from zoneinfo import ZoneInfo
    from datetime import datetime, time

    tz = ZoneInfo("America/Lima")
    conteo = {"conciliadas": 0, "creadas": 0}
    try:
        with conn.cursor() as cur:
            mp_id = _medio_pago(cur, ec)
            cur.execute(
                """INSERT INTO estado_cuenta (message_id, tipo, moneda, medio_pago_id, tipo_cuenta, desde, hasta,
                                              saldo_anterior, total_cargos, total_abonos, saldo_final)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (medio_pago_id, moneda, desde, hasta) DO NOTHING RETURNING id""",
                (message_id, ec.tipo, ec.moneda, mp_id, ec.tipo_cuenta, ec.desde, ec.hasta, ec.saldo_anterior, ec.total_cargos,
                 ec.total_abonos, ec.saldo_final))
            fila_ec = cur.fetchone()
            if fila_ec is None:  # el mismo periodo llegó en otro correo
                conn.rollback()
                return {"repetido": 1}
            ec_id = fila_ec[0]

            candidatos = _candidatos(cur, mp_id, ec)
            por_id = {c["id"]: c for c in candidatos}
            pares = emparejar_todas(ec.filas, candidatos)
            for f in ec.filas:
                mov_id = pares.get(f.linea)
                conciliado = mov_id is not None
                if conciliado:
                    conteo["conciliadas"] += 1
                    original = por_id[mov_id]
                    comision = f.monto - original["monto_pen"]
                    if f.direccion == "cargo" and comision > 0 and original.get("origen") != "manual":
                        cur.execute(
                            """INSERT INTO movimiento (origen, medio_pago_id, tipo_operacion, direccion, monto, moneda,
                                                       fecha_operacion, categoria_ia, descripcion)
                               VALUES ('estado_cuenta', %s, 'comision', 'cargo', %s, 'PEN', %s, 'comisiones_impuestos',
                                       %s)""",
                            (mp_id, comision, datetime.combine(f.fecha, time(12, 0), tzinfo=tz),
                             f"Comisión de {f.descripcion} (S/ {f.monto} cobrados, S/ {original['monto_pen']} en el correo)"))
                        conteo["comisiones"] = conteo.get("comisiones", 0) + 1
                else:
                    c = clasificar(f)
                    categoria = c.categoria or categorias_llm.get(f.descripcion, "otros")
                    cur.execute(
                        """INSERT INTO movimiento (origen, medio_pago_id, contraparte_id, tipo_operacion, direccion,
                                                   monto, moneda, fecha_operacion, categoria_ia, descripcion,
                                                   excluir_balance)
                           VALUES ('estado_cuenta', %s, %s, %s, %s, %s, 'PEN', %s, %s, %s, %s) RETURNING id""",
                        (mp_id, _contraparte(cur, c.contraparte_tipo, c.contraparte), c.tipo_operacion, f.direccion,
                         f.monto, datetime.combine(f.fecha, time(12, 0), tzinfo=tz), categoria, c.descripcion,
                         c.excluir_balance))
                    mov_id = cur.fetchone()[0]
                    conteo["creadas"] += 1
                cur.execute(
                    """INSERT INTO estado_cuenta_fila (estado_cuenta_id, linea, fecha, descripcion, monto, direccion,
                                                       movimiento_id, conciliado)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                    (ec_id, f.linea, f.fecha, f.descripcion, f.monto, f.direccion, mov_id, conciliado))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return conteo
