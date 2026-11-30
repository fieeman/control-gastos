"""
### Tipo de cambio USD → PEN (BCRP)

Descarga la serie diaria del BCRP (Variable `tc_serie_bcrp`, por defecto PD04640PD:
TC Sistema bancario SBS, venta) y la guarda en `tipo_cambio`. `v_movimientos` la usa para
convertir a soles los consumos en dólares cuyo correo no trae la conversión.

Cada corrida (re)descarga los últimos 190 días: cubre la ventana de 6 meses de `control_gastos`
y la carga es idempotente. Para un histórico más largo: *Trigger* con `{"dias_atras": 400}`.
"""
from __future__ import annotations

import logging
from datetime import timedelta

import pendulum
from airflow.sdk import Param, Variable, dag, get_current_context, task

log = logging.getLogger(__name__)


@dag(
    dag_id="tipo_cambio_bcrp",
    schedule="0 20 * * *",  # el BCRP publica el TC del día por la tarde
    start_date=pendulum.datetime(2026, 1, 1, tz="America/Lima"),
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 3, "retry_delay": timedelta(minutes=15)},
    params={"dias_atras": Param(190, type="integer", minimum=1, maximum=4000,
                                description="Días hacia atrás a (re)descargar")},
    tags=["gastos", "tipo_cambio"],
    doc_md=__doc__,
)
def tipo_cambio_bcrp():
    @task
    def actualizar_tipo_cambio() -> int:
        from airflow.providers.postgres.hooks.postgres import PostgresHook

        from gastos_lib import tipo_cambio

        serie = Variable.get("tc_serie_bcrp", default=None) or tipo_cambio.SERIE_DEFAULT
        hoy = pendulum.now("America/Lima").date()
        desde = hoy - timedelta(days=get_current_context()["params"]["dias_atras"])
        filas = tipo_cambio.descargar(serie, desde, hoy)
        if not filas:
            raise RuntimeError(f"El BCRP no devolvió datos de {serie} entre {desde} y {hoy}")

        conn = PostgresHook(postgres_conn_id="gastos_db").get_conn()
        try:
            n = tipo_cambio.guardar(conn, filas, moneda="USD", fuente=f"BCRP {serie}")
        finally:
            conn.close()
        ultimo = max(filas)
        log.info("Guardados %s días; último: %s = S/ %s", n, ultimo[0], ultimo[1])
        return n

    actualizar_tipo_cambio()


tipo_cambio_bcrp()
