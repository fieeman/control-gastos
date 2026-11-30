"""Preguntas en lenguaje natural sobre los gastos, con el LLM local (Ollama).

Flujo por pregunta:
    pregunta ──► LLM genera SQL ──► Postgres (solo lectura) ──► LLM redacta la respuesta
Si el SQL falla, se le devuelve el error al modelo para que lo corrija (hasta 2 veces).

Lo usan la página de chat de la app (app.py) y la terminal (scripts/consultar.py).
Solo depende de psycopg y de la librería estándar.
"""
from __future__ import annotations

import json
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import psycopg

TZ_LOCAL = ZoneInfo("America/Lima")
MAX_FILAS = 200
MAX_REINTENTOS = 2
HISTORIAL = 3  # preguntas anteriores que se le pasan al modelo para entender "¿y el mes pasado?"

ESQUEMA = """\
Vistas disponibles (usa SOLO estas ocho):

v_movimientos: un movimiento de dinero por fila
  fecha_local        timestamp   fecha y hora de la operación en hora de Lima (sin zona)
  tipo_operacion     text        consumo_tarjeta, yapeo_plin_enviado, transferencia_enviada, pago_servicio,
                                 retiro_efectivo, debito_automatico, comision, yapeo_plin_recibido,
                                 transferencia_recibida, abono, extorno, otro,
                                 pago_tarjeta_propia, transferencia_propia (estos dos siempre con excluir_balance)
  direccion          text        'cargo' (sale dinero) o 'abono' (entra dinero)
  monto              numeric     monto en la moneda original
  moneda             char(3)     'PEN' o 'USD'
  monto_pen          numeric     monto convertido a soles (puede ser NULL si falta el tipo de cambio)
  categoria          text        código de categoría (ver lista)
  entidad            text        banco o app: BCP, Yape...
  medio_pago         text        ej. 'BCP tarjeta_credito *5678', 'Yape billetera_digital *321'
  contraparte_tipo   text        'comercio', 'persona' u 'otro'
  contraparte        text        comercio o persona, en MAYÚSCULAS y a veces enmascarado: 'MOVISTAR APP MOVIL', 'MARIA PER*'
  numero_operacion   text
  descripcion        text        resumen corto
  nota               text        comentario del usuario con contexto (ej. 'cumpleaños de mamá', 'reembolso del trabajo')
  origen             text        'correo' (notificación bancaria), 'estado_cuenta' (del PDF mensual del banco)
                                 o 'manual' (registrado a mano: sueldo, efectivo...)
  excluir_balance    boolean     true = no es gasto ni ingreso real (transferencia entre sus cuentas, pago de tarjeta)
  cuenta_en_caja     boolean     true = cuenta en el flujo de caja (lo que sale de sus cuentas: lo de la tarjeta de
                                 crédito no cuenta y el pago de la tarjeta sí)
  medio_pago_tipo    text        'tarjeta_credito', 'tarjeta_debito', 'cuenta_bancaria', 'billetera_digital'...
  requiere_revision  boolean     true si la extracción tiene alertas

v_gastos_mensuales: gasto neto por mes y categoría
  mes                date        primer día del mes
  categoria          text
  n_cargos           bigint
  gasto_neto_pen     numeric     cargos menos extornos, en soles
  gasto_usd          numeric     parte del gasto que fue en dólares
  sin_tipo_cambio    bigint      movimientos en USD aún sin convertir
  (ya excluye los movimientos con excluir_balance)

v_balance_mensual: balance por mes (ya excluye los movimientos con excluir_balance)
  mes                date        primer día del mes
  ingresos_pen       numeric     abonos que no son extornos
  gastos_pen         numeric     cargos menos extornos
  balance_pen        numeric     ingresos_pen - gastos_pen
  sin_tipo_cambio    bigint
  saldo_final_pen    numeric     saldo acumulado al cierre del mes (saldo inicial + balances); NULL antes del saldo inicial

v_saldo_mensual: saldos REALES al cierre de cada mes según los estados de cuenta (NULL si no llegó)
  mes                date        primer día del mes
  saldo_cuentas_pen  numeric     dinero en sus cuentas BCP (sueldo *5049 + boda *0022)
  deuda_tarjetas_pen numeric     deuda facturada de la tarjeta VISA al cierre del ciclo (en soles)
  deuda_cuotas_pen   numeric     capital de compras en cuotas aún por facturar (también se debe)
  fecha_limite_pago  date        para pagar la deuda facturada
  neto_pen           numeric     saldo_cuentas_pen - deuda_tarjetas_pen - deuda_cuotas_pen

v_saldo_hoy: UNA fila con lo que tiene y debe HOY (estimado desde el último estado de cuenta)
  saldo_cuentas_pen  numeric     dinero en sus cuentas BCP hoy
  deuda_tarjeta_pen  numeric     deuda VISA hoy (facturado - pagado + consumido + cuotas por facturar)
  neto_pen           numeric     saldo_cuentas_pen - deuda_tarjeta_pen
  cuentas_al         date        fecha del último estado de cuenta de las cuentas
  tarjeta_al         date        fecha del último estado de cuenta de la tarjeta

v_saldo_hoy_cuentas: saldo HOY de cada cuenta (una fila por cuenta)
  cuenta             text        'Cuenta sueldo *5049', 'Cuenta boda *0022' (ahorro para la boda)
  saldo_pen          numeric     dinero en esa cuenta hoy
  al                 date        fecha de su último estado de cuenta

v_cuotas_por_pagar: compras en cuotas con cuotas pendientes, según cada estado de cuenta de la tarjeta
  cierre             date        día de cierre del estado de cuenta (usa el más reciente: max(cierre))
  moneda             char(3)
  descripcion        text        comercio de la compra
  fecha_compra       date
  monto_compra       numeric
  numero             int         cuota facturada en ese ciclo (n de total_cuotas)
  total_cuotas       int
  cuotas_restantes   int
  cuota_mensual      numeric     capital + interés
  por_pagar          numeric     aproximado: cuotas_restantes * cuota_mensual

v_cuotas_proximos_meses: cuánto de cuotas se factura cada mes según el plan del banco
  cierre             date        día de cierre del estado de cuenta (usa el más reciente: max(cierre))
  mes                date        primer día del mes en que se factura (se paga el mes siguiente)
  moneda             char(3)
  monto              numeric
  monto_pen          numeric
"""

REGLAS = """\
Reglas:
- "Gasto" = direccion = 'cargo'. Si te piden gasto neto, resta los extornos (tipo_operacion = 'extorno').
- "Ingreso" = direccion = 'abono' AND tipo_operacion <> 'extorno'.
- Al sumar gastos o ingresos en v_movimientos agrega siempre NOT excluir_balance, salvo que pregunten por
  transferencias entre cuentas o pagos de tarjeta. Para "balance", "ahorro" o "cuánto me sobró" usa v_balance_mensual. Para "saldo", "cuánto tengo" o "cuánto debo
  en la tarjeta" a fin de un mes usa v_saldo_mensual; "hoy", "ahora" o "cuánto tengo" sin mes, v_saldo_hoy. Para "cuotas", "cuánto me falta pagar de cuotas" usa v_cuotas_por_pagar
  o v_cuotas_proximos_meses con el cierre más reciente.
- Si la pregunta menciona un motivo o contexto (un viaje, un evento, una persona), busca también en nota con ILIKE.
- Suma montos con monto_pen (soles), salvo que pidan dólares explícitamente.
- Cada vista tiene sus columnas: v_movimientos usa monto_pen; v_gastos_mensuales usa gasto_neto_pen;
  v_balance_mensual usa ingresos_pen, gastos_pen y balance_pen. contraparte, nota, medio_pago y la fecha exacta
  solo existen en v_movimientos: si la pregunta es por comercio, persona o nota, usa v_movimientos.
- Fechas: compara contra fecha_local. "Este mes" = date_trunc('month', fecha_local) = date_trunc('month', {hoy}::date).
- Busca comercios o personas con ILIKE '%texto%' (los nombres están en mayúsculas y pueden estar cortados).
- "Comercio", "tienda" o "dónde compré" = contraparte_tipo = 'comercio'. "A quién", "persona" = contraparte_tipo = 'persona'.
- Solo una sentencia SELECT (o WITH ... SELECT). Nunca INSERT, UPDATE, DELETE, DDL ni varias sentencias.
- Agrega LIMIT {max_filas} si la consulta puede devolver muchas filas.
"""

PROMPT_SQL = """Eres un experto en PostgreSQL que traduce preguntas sobre gastos personales a SQL.
Hoy es {hoy} (hora de Lima). La moneda principal es el sol peruano (S/).

{esquema}
Categorías (código: nombre):
{categorias}

Medios de pago registrados: {medios}

{reglas}
Devuelve SOLO el JSON {{"sql": "..."}}."""

PROMPT_RESPUESTA = """Eres un asistente de finanzas personales. Responde en español, breve y directo,
usando SOLO los datos del resultado de la consulta. Montos en soles con formato S/ 1,234.50.
Si el resultado está vacío, dilo claramente. No inventes datos ni menciones SQL a menos que te lo pidan."""

FORMATO_SQL = {
    "type": "object",
    "properties": {"sql": {"type": "string"}},
    "required": ["sql"],
}


# --------------------------------------------------------------------- LLM
def _peticion(url: str, modelo: str, mensajes: list[dict], formato: dict | None, stream: bool):
    cuerpo = {
        "model": modelo,
        "messages": mensajes,
        "stream": stream,
        "think": False,
        "options": {"temperature": 0, "num_ctx": 8192},
    }
    if formato:
        cuerpo["format"] = formato
    req = urllib.request.Request(
        f"{url.rstrip('/')}/api/chat",
        data=json.dumps(cuerpo).encode(),
        headers={"Content-Type": "application/json"},
    )
    return urllib.request.urlopen(req, timeout=300)


def ollama_chat(url: str, modelo: str, mensajes: list[dict], formato: dict | None = None) -> str:
    with _peticion(url, modelo, mensajes, formato, stream=False) as resp:
        return json.load(resp)["message"]["content"]


def ollama_stream(url: str, modelo: str, mensajes: list[dict]) -> Iterator[str]:
    """Devuelve la respuesta por fragmentos a medida que el modelo la genera (NDJSON de Ollama)."""
    with _peticion(url, modelo, mensajes, None, stream=True) as resp:
        for linea in resp:
            if not linea.strip():
                continue
            evento = json.loads(linea)
            if fragmento := evento.get("message", {}).get("content"):
                yield fragmento
            if evento.get("done"):
                break


# --------------------------------------------------------------------- BD
def ejecutar(conn: psycopg.Connection, sql: str) -> tuple[list[str], list[tuple]]:
    """Ejecuta en una transacción de solo lectura; descarta cualquier cambio.

    `conn` tiene que estar en autocommit para que la transacción sea real y no un savepoint.
    """
    sql = sql.strip().rstrip(";").strip()
    if not sql.lower().startswith(("select", "with")):
        raise ValueError("Solo se permiten consultas SELECT")
    with conn.transaction(force_rollback=True), conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("SET LOCAL statement_timeout = '15s'")
        # params=() fuerza el protocolo extendido de Postgres: una sola sentencia por llamada.
        # Con parámetros, psycopg lee '%' como marcador; se escapa para que ILIKE '%x%' funcione.
        cur.execute(sql.replace("%", "%%"), ())
        columnas = [d.name for d in cur.description or []]
        return columnas, cur.fetchmany(MAX_FILAS)


def contexto_bd(conn: psycopg.Connection) -> tuple[str, str]:
    with conn.cursor() as cur:
        cur.execute("SELECT codigo, nombre FROM categoria ORDER BY codigo")
        categorias = "\n".join(f"  {c}: {n}" for c, n in cur.fetchall())
        cur.execute("SELECT DISTINCT medio_pago FROM v_movimientos ORDER BY 1")
        medios = ", ".join(r[0] for r in cur.fetchall()) or "(ninguno)"
    return categorias, medios


def _jsonable(valor):
    if isinstance(valor, Decimal):
        return float(valor)
    if isinstance(valor, datetime):
        return valor.strftime("%Y-%m-%d %H:%M")
    if isinstance(valor, date):
        return valor.isoformat()
    return valor if isinstance(valor, (str, int, float, bool, type(None))) else str(valor)


# --------------------------------------------------------------------- consulta
@dataclass
class Consulta:
    sql: str
    columnas: list[str]
    filas: list[tuple]


class Asistente:
    def __init__(self, conn: psycopg.Connection, url: str, modelo: str,
                 al_generar_sql: Callable[[str], None] | None = None):
        self.conn, self.url, self.modelo = conn, url, modelo
        self.al_generar_sql = al_generar_sql  # p. ej. la terminal lo imprime con --sql
        self.historial: list[tuple[str, str]] = []  # (pregunta, sql)
        categorias, medios = contexto_bd(conn)
        hoy = datetime.now(TZ_LOCAL).strftime("%Y-%m-%d")
        self.sistema_sql = PROMPT_SQL.format(
            hoy=hoy, esquema=ESQUEMA, categorias=categorias, medios=medios,
            reglas=REGLAS.format(hoy=f"'{hoy}'", max_filas=MAX_FILAS),
        )

    def consultar(self, pregunta: str) -> Consulta:
        """Genera el SQL, lo ejecuta (corrigiéndolo si falla) y lo guarda en el historial."""
        mensajes = [{"role": "system", "content": self.sistema_sql}]
        for p, s in self.historial[-HISTORIAL:]:
            mensajes += [{"role": "user", "content": p}, {"role": "assistant", "content": json.dumps({"sql": s})}]
        mensajes.append({"role": "user", "content": pregunta})

        for intento in range(MAX_REINTENTOS + 1):
            sql = json.loads(ollama_chat(self.url, self.modelo, mensajes, FORMATO_SQL))["sql"]
            if self.al_generar_sql:
                self.al_generar_sql(sql)
            try:
                columnas, filas = ejecutar(self.conn, sql)
                self.historial.append((pregunta, sql))
                return Consulta(sql, columnas, filas)
            except (psycopg.Error, ValueError) as e:
                if intento == MAX_REINTENTOS:
                    raise
                error = str(e).strip().splitlines()[0]
                mensajes += [
                    {"role": "assistant", "content": json.dumps({"sql": sql})},
                    {"role": "user", "content": f"Esa consulta falló con: {error}\nCorrígela."},
                ]
        raise AssertionError("inalcanzable")

    def _mensajes_respuesta(self, pregunta: str, consulta: Consulta) -> list[dict]:
        resultado = {
            "columnas": consulta.columnas,
            "filas": [[_jsonable(v) for v in f] for f in consulta.filas],
            "truncado": len(consulta.filas) == MAX_FILAS,
        }
        return [
            {"role": "system", "content": PROMPT_RESPUESTA},
            {"role": "user", "content": f"Pregunta: {pregunta}\n\nResultado:\n"
                                        f"{json.dumps(resultado, ensure_ascii=False)}"},
        ]

    def redactar(self, pregunta: str, consulta: Consulta) -> str:
        return ollama_chat(self.url, self.modelo, self._mensajes_respuesta(pregunta, consulta))

    def redactar_stream(self, pregunta: str, consulta: Consulta) -> Iterator[str]:
        return ollama_stream(self.url, self.modelo, self._mensajes_respuesta(pregunta, consulta))

    def preguntar(self, pregunta: str) -> str:
        return self.redactar(pregunta, self.consultar(pregunta))
