"""
### Estados de cuenta de BCP (PDF) → movimientos conciliados

Busca en Gmail los correos "Movimientos de tu Cuenta de Ahorros", "Estado de Cuenta de tu Tarjeta VISA" y los
estados de cuenta pedidos en la app ("Constancia de envío de Estado de Cuenta": ahorros, corriente o tarjeta),
descarga el PDF (clave en la Variable `pdf_password`), lo lee, lo valida contra sus propios totales y concilia
cada fila:

- si el movimiento ya llegó por correo (o lo registraste a mano), solo se enlaza;
- si no, se crea con `origen = 'estado_cuenta'`: yapeos sin notificación, sueldo, consumos con débito...
  Las reglas de `gastos_lib.estado_cuenta.clasificar` ponen tipo y categoría, y el LLM categoriza los comercios.
- tarjeta: consumos sin notificación, devoluciones, intereses, seguro de desgravamen y comisiones. De las cuotas
  del mes cuenta el interés; el capital, solo si la compra original no está registrada
  (ver `gastos_lib.estado_tarjeta`). Los pagos a la tarjeta no se registran: ya salen de la cuenta. También
  guarda lo que queda por pagar de las compras en cuotas (capital por facturar, detalle y plan de 6 meses).

Corre después de `control_gastos` (que ya trajo los correos del periodo), así que concilia contra ellos.
Cada estado de cuenta se carga una sola vez (por correo y por periodo); los de tarjeta cargados antes de que se
guardaran las cuotas se vuelven a leer solo para completarlas. Al final fija el saldo inicial con el
del primer estado de cuenta de ahorros (si no registraste uno a mano).
"""
from __future__ import annotations

import logging
from datetime import timedelta

import pendulum
from airflow.sdk import Param, Variable, dag, get_current_context, task

log = logging.getLogger(__name__)

REMITENTE = "from:(estadodecuenta@notificacionesbcp.com.pe)"
QUERY_AHORROS = f'{REMITENTE} subject:"Movimientos de tu Cuenta de Ahorros"'
QUERY_TARJETA = f'{REMITENTE} subject:"Estado de Cuenta de tu Tarjeta VISA"'
# Los que pides en la app de BCP (cualquier cuenta o tarjeta, cualquier mes): llegan de otro remitente
QUERY_PEDIDOS = 'from:(notificaciones@notificacionesbcp.com.pe) subject:"Constancia de envío de Estado de Cuenta"'
TOKEN_DEFAULT = "/opt/airflow/secrets/gmail_token.json"
OLLAMA_URL_DEFAULT = "http://host.docker.internal:11434"


@dag(
    dag_id="estados_cuenta",
    schedule="0 7 * * *",  # el PDF del mes llega una vez al mes, en fecha variable
    start_date=pendulum.datetime(2026, 1, 1, tz="America/Lima"),
    catchup=False,
    max_active_runs=1,
    default_args={"retries": 2, "retry_delay": timedelta(minutes=5)},
    params={"dias_atras": Param(200, type="integer", minimum=1, maximum=3650,
                                description="Correos de los últimos N días")},
    tags=["gastos", "gmail", "estado_cuenta"],
    doc_md=__doc__,
)
def estados_cuenta():
    @task
    def cargar_estados_cuenta() -> dict:
        from airflow.providers.postgres.hooks.postgres import PostgresHook

        from gastos_lib import estado_cuenta, estado_tarjeta, extraccion, gmail

        dias = get_current_context()["params"]["dias_atras"]
        clave = Variable.get("pdf_password", default=None)
        url = Variable.get("ollama_url", default=None) or OLLAMA_URL_DEFAULT
        modelo = Variable.get("ollama_model", default=None) or "qwen3:14b"
        svc = gmail.servicio(Variable.get("gmail_token_path", default=None) or TOKEN_DEFAULT)
        # (módulo lector, descripciones que el LLM debe categorizar) por cada tipo de estado de cuenta
        def de_cuenta(ec):
            return [f.descripcion for f in ec.filas if estado_cuenta.clasificar(f).categoria is None]

        def de_tarjeta(ec):
            return [f.descripcion for f in ec.filas if f.tipo == "CONSUMO"] + [c.descripcion for c in ec.cuotas]

        def leer_pedido(pdf: bytes):
            """Un estado de cuenta pedido puede ser de una cuenta o de la tarjeta: se prueba primero como cuenta."""
            try:
                return estado_cuenta, de_cuenta, estado_cuenta.leer(pdf, clave)
            except ValueError as e:
                if "reconocible" not in str(e):
                    raise
                return estado_tarjeta, de_tarjeta, estado_tarjeta.leer(pdf, clave)

        fuentes = [
            (QUERY_AHORROS, lambda pdf: (estado_cuenta, de_cuenta, estado_cuenta.leer(pdf, clave))),
            (QUERY_TARJETA, lambda pdf: (estado_tarjeta, de_tarjeta, estado_tarjeta.leer(pdf, clave))),
            (QUERY_PEDIDOS, leer_pedido),
        ]

        if (Variable.get("llm_provider", default=None) or "ollama").lower() == "gemini":
            from google import genai

            client = genai.Client(api_key=Variable.get("gemini_api_key"))
            modelo = Variable.get("gemini_model", default=None) or "gemini-flash-latest"

            def llamar_json(sistema: str, mensaje: str, esquema: dict) -> str:
                return extraccion.gemini_json(client, modelo, sistema, mensaje, esquema)
        else:
            def llamar_json(sistema: str, mensaje: str, esquema: dict) -> str:
                return extraccion.ollama_json(url, modelo, sistema, mensaje, esquema)

        categorias = [c.value for c in extraccion.Categoria]
        resumen: dict[str, int] = {"estados": 0, "conciliadas": 0, "creadas": 0, "repetidos": 0, "errores": 0}
        conn = PostgresHook(postgres_conn_id="gastos_db").get_conn()
        try:
            leidos = []
            for query, leer in fuentes:
                for msg_id in gmail.listar_ids(svc, f"{query} newer_than:{dias}d", 500):
                    if estado_cuenta.ya_cargado(conn, msg_id):
                        continue
                    for nombre, pdf in gmail.adjuntos_pdf(svc, msg_id):
                        if not nombre.upper().startswith("EECC"):  # p. ej. el cronograma de pagos de la tarjeta
                            continue
                        try:
                            leidos.append((msg_id, *leer(pdf)))
                        except Exception as e:  # noqa: BLE001 - un PDF ilegible no frena a los demás
                            log.error("No se pudo leer %s del correo %s: %s", nombre, msg_id, e)
                            resumen["errores"] += 1
            # Del más antiguo al más reciente (primero ahorros si coinciden), para conciliar en orden
            for msg_id, lector, por_categorizar, ec in sorted(leidos, key=lambda x: (x[3].desde, x[1] is estado_tarjeta)):
                descripciones = por_categorizar(ec)
                try:
                    cats = estado_cuenta.categorizar(descripciones, llamar_json, categorias) if descripciones else {}
                except Exception as e:  # noqa: BLE001 - sin LLM se cargan igual, con categoría 'otros'
                    log.warning("No se pudieron categorizar los comercios con el LLM (%s): quedan en 'otros'", e)
                    cats = {}
                r = lector.guardar_y_conciliar(conn, msg_id, ec, cats)
                log.info("%s *%s %s→%s: %s", lector.__name__.rsplit(".", 1)[-1], ec.ultimos_digitos, ec.desde, ec.hasta, r)
                resumen["estados"] += 1 - r.get("repetido", 0)
                resumen["repetidos"] += r.get("repetido", 0)
                resumen["conciliadas"] += r.get("conciliadas", 0)
                resumen["creadas"] += r.get("creadas", 0)
            estado_cuenta.actualizar_saldo_inicial(conn)
        finally:
            conn.close()
        log.info("Estados de cuenta: %s", resumen)
        if resumen["errores"] and not resumen["estados"]:
            raise RuntimeError(f"No se pudo leer ningún estado de cuenta: {resumen}. Revisa la clave del PDF.")
        return resumen

    cargar_estados_cuenta()


estados_cuenta()
