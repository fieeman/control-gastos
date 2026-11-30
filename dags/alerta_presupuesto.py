"""
### Alerta de presupuesto mensual (Telegram)

Cada hora suma el gasto VARIABLE del ciclo (como el Balance "cuando compras", sin la categoría Boda ni las
obligaciones fijas de `presupuesto.FIJOS`: cuota VISA, Diners, BANBIF, alquiler, Auna, psicólogo, luz, agua,
internet, seguros y suscripciones) y, aparte,
lo gastado en Uber (Variable `presupuesto_uber`, por defecto S/ 1,000) y en gastos hormiga: cada gasto variable
de hasta S/ 30, sin Uber (Variable `presupuesto_hormiga`, por defecto S/ 1,000). Avisa de cada uno por
Telegram al llegar al 75 %, 90 % y 100 % de `presupuesto_mensual` (Variable, por defecto S/ 6,000). El ciclo empieza
al pagar la tarjeta en su totalidad (el correo dice "Pago total") y termina el siguiente día 25, cuando el sueldo
del 20 paga la tarjeta. Cada umbral se avisa una sola vez por ciclo y presupuesto (tabla `alerta_presupuesto`).

Necesita las Variables `telegram_bot_token` y `telegram_chat_id` (ver README). Sin ellas la tarea falla a propósito:
una alerta que no puede enviarse no debe parecer que funciona.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal

import pendulum
from airflow.sdk import Variable, dag, task

log = logging.getLogger(__name__)


@dag(
    dag_id="alerta_presupuesto",
    schedule="10 * * * *",
    start_date=pendulum.datetime(2026, 1, 1, tz="America/Lima"),
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 2, "retry_delay": timedelta(minutes=5)},
    tags=["gastos", "alerta"],
    doc_md=__doc__,
)
def alerta_presupuesto():
    @task
    def revisar() -> dict:
        from airflow.providers.postgres.hooks.postgres import PostgresHook

        from gastos_lib import presupuesto

        token = Variable.get("telegram_bot_token", default=None)
        chat_id = Variable.get("telegram_chat_id", default=None)
        if not token or not chat_id:
            raise RuntimeError("Faltan TELEGRAM_CRED y TELEGRAM_CHAT_ID en el .env (ver README).")
        # (nombre, etiqueta del mensaje, límite, condición sobre v_movimientos, sus parámetros)
        texto = "concat_ws(' ', contraparte, descripcion)"
        presupuestos = [
            ("variable", "variable", Decimal(Variable.get("presupuesto_mensual", default=None) or "6000"),
             f"NOT ({texto} ~* %s)", (presupuesto.PATRON_FIJOS,)),
            ("uber", "de Uber", Decimal(Variable.get("presupuesto_uber", default=None) or "1000"),
             f"{texto} ~* %s", (presupuesto.PATRON_UBER,)),
            ("hormiga", "de gastos hormiga", Decimal(Variable.get("presupuesto_hormiga", default=None) or "1000"),
             f"monto_pen <= %s AND NOT ({texto} ~* %s) AND NOT ({texto} ~* %s)",
             (presupuesto.HORMIGA_MAXIMO, presupuesto.PATRON_FIJOS, presupuesto.PATRON_UBER)),
        ]
        hoy = pendulum.now("America/Lima")

        conn = PostgresHook(postgres_conn_id="gastos_db").get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("""SELECT max(m.fecha_operacion) FROM movimiento m
                               JOIN correo_raw r ON r.message_id = m.message_id
                               WHERE m.tipo_operacion = 'pago_tarjeta_propia'
                                 AND r.texto ~* 'tipo de pago\\s*\\|\\s*pago total'""")
                ultimo = cur.fetchone()[0]
                inicio, fin = presupuesto.ciclo_vigente(ultimo.astimezone(hoy.timezone) if ultimo else None, hoy)
                ciclo = inicio.date()
                resultado = {}
                for nombre, etiqueta, limite, condicion, params in presupuestos:
                    cur.execute(f"""SELECT COALESCE(sum(CASE WHEN direccion = 'cargo' THEN monto_pen
                                                         ELSE -monto_pen END), 0)
                                    FROM v_movimientos
                                    WHERE (direccion = 'cargo' OR tipo_operacion = 'extorno') AND NOT excluir_balance
                                      AND categoria <> ALL(%s) AND fecha_operacion >= %s AND {condicion}""",
                                (list(presupuesto.CATEGORIAS_EXCLUIDAS), inicio, *params))
                    gastado = cur.fetchone()[0]
                    cur.execute("SELECT umbral FROM alerta_presupuesto WHERE ciclo = %s AND presupuesto = %s",
                                (ciclo, nombre))
                    enviados = {r[0] for r in cur.fetchall()}
                    nuevos = presupuesto.umbrales_nuevos(gastado, limite, enviados)
                    for umbral in nuevos:
                        presupuesto.enviar_telegram(token, chat_id, presupuesto.mensaje(
                            umbral, gastado, limite, hoy.date(), fin, etiqueta))
                        # Los umbrales ya superados de golpe se marcan también: no se avisan después
                        for u in (u for u in presupuesto.UMBRALES if u <= umbral):
                            cur.execute("INSERT INTO alerta_presupuesto (ciclo, presupuesto, umbral) "
                                        "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING", (ciclo, nombre, u))
                        conn.commit()
                    log.info("Ciclo %s..%s, %s: gastado S/ %s de S/ %s; avisos enviados: %s",
                             inicio, fin, nombre, gastado, limite, nuevos)
                    resultado[nombre] = {"gastado": float(gastado), "avisos": nuevos}
        finally:
            conn.close()
        return resultado

    revisar()


alerta_presupuesto()
