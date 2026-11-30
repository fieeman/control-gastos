"""
### Control de gastos: Gmail → LLM (Ollama local o Gemini) → PostgreSQL

1. **ingestar_correos**: lista en Gmail los correos de la Variable `gmail_query` de los últimos `dias_atras`
   días, descarta los que ya están en `correo_raw` y descarga hasta `max_correos` nuevos (estado `pendiente`).
2. **extraer_con_llm**: manda cada correo pendiente al LLM de la Variable `llm_provider`
   (`ollama` o `gemini`) con un esquema JSON estricto, valida el resultado y lo guarda en `correo_raw.extraccion` (estado `extraido`/`descartado`/`error`).
3. **cargar_movimientos**: SQL set-based que llena `medio_pago`, `contraparte` y `movimiento`.

**Carga histórica:** cada corrida revisa los últimos 6 meses (`dias_atras` = 180) y avanza por tandas de
`max_correos`, así que el histórico se completa solo en unas cuantas corridas. Los correos ya procesados se
saltan: no se llama al LLM dos veces por el mismo correo.

**Una sola corrida a la vez** (`max_active_runs=1`): si una corrida tarda más de 15 min, la siguiente espera
en cola; un *Trigger* manual también espera a que termine la que está en curso.
"""
from __future__ import annotations

import logging
import time
from collections import Counter
from datetime import timedelta

import pendulum
from airflow.sdk import Param, TriggerRule, Variable, dag, get_current_context, task

log = logging.getLogger(__name__)

CONN_ID = "gastos_db"
MAX_INTENTOS = 3
QUERY_DEFAULT = "from:(notificaciones@yape.pe OR notificaciones@notificacionesbcp.com.pe)"
TOKEN_DEFAULT = "/opt/airflow/secrets/gmail_token.json"
DIAS_HISTORICO = 180  # ventana de búsqueda en Gmail de cada corrida (6 meses)
MAX_LISTADO = 20_000  # tope de ids a listar por corrida (solo ids: 500 por llamada a la API)
OLLAMA_URL_DEFAULT = "http://host.docker.internal:11434"


def _conexion():
    from airflow.providers.postgres.hooks.postgres import PostgresHook

    return PostgresHook(postgres_conn_id=CONN_ID).get_conn()


@dag(
    dag_id="control_gastos",
    schedule="*/15 * * * *",
    start_date=pendulum.datetime(2026, 1, 1, tz="America/Lima"),
    catchup=False,
    max_active_runs=1,  # nunca dos corridas en paralelo: evita descargar o extraer el mismo correo dos veces
    default_args={"retries": 2, "retry_delay": timedelta(minutes=2)},
    params={
        "dias_atras": Param(DIAS_HISTORICO, type="integer", minimum=1, maximum=3650,
                            description="Ventana de búsqueda en Gmail (días hacia atrás)"),
        "max_correos": Param(200, type="integer", minimum=1, maximum=5000,
                             description="Máximo de correos nuevos a descargar y a extraer en esta corrida"),
    },
    tags=["gastos", "gmail", "llm"],
    doc_md=__doc__,
)
def control_gastos():
    @task
    def ingestar_correos() -> dict:
        from gastos_lib import db, gmail, parsing

        p = get_current_context()["params"]
        query = Variable.get("gmail_query", default=None) or QUERY_DEFAULT
        desde = int((pendulum.now("UTC") - timedelta(days=p["dias_atras"])).timestamp())
        svc = gmail.servicio(Variable.get("gmail_token_path", default=None) or TOKEN_DEFAULT)
        # Se listan todos los ids de la ventana y se descargan solo los nuevos, por tandas. Si se listaran
        # solo los max_correos más recientes, los correos más antiguos de la ventana nunca se alcanzarían.
        # Los estados de cuenta pedidos en la app llegan del mismo remitente: los procesa el DAG estados_cuenta
        ids = gmail.listar_ids(svc, f'({query}) -subject:"Estado de Cuenta" after:{desde}', MAX_LISTADO)

        conn = _conexion()
        try:
            existentes = db.ids_existentes(conn, ids)
            sin_descargar = [i for i in ids if i not in existentes]
            nuevos = sin_descargar[: p["max_correos"]]
            filas = []
            for msg_id, thread_id, raw in gmail.descargar(svc, nuevos):
                c = parsing.parsear_correo(raw)
                filas.append({
                    "message_id": msg_id, "thread_id": thread_id,
                    "rfc822_message_id": c.rfc822_message_id, "remitente": c.remitente,
                    "remitente_nombre": c.remitente_nombre, "asunto": c.asunto,
                    "fecha_correo": c.fecha_correo, "texto": c.texto,
                })
            insertados = db.insertar_correos(conn, filas)
        finally:
            conn.close()
        restantes = len(sin_descargar) - len(nuevos)
        log.info("Gmail: %s en la ventana, %s nuevos insertados, %s quedan para la siguiente corrida",
                 len(ids), insertados, restantes)
        return {"encontrados": len(ids), "insertados": insertados, "restantes": restantes}

    @task(trigger_rule=TriggerRule.ALL_DONE)  # procesa lo ya descargado aunque Gmail falle
    def extraer_con_llm() -> dict:
        from pydantic import ValidationError

        from gastos_lib import db, extraccion

        p = get_current_context()["params"]
        proveedor = (Variable.get("llm_provider", default=None) or "ollama").lower()
        if proveedor == "gemini":
            from google import genai
            from google.genai import errors

            modelo = Variable.get("gemini_model", default=None) or "gemini-flash-latest"
            pausa = float(Variable.get("gemini_pausa_seg", default=None) or 4)
            client = genai.Client(api_key=Variable.get("gemini_api_key"))

            def llamar(mensaje: str) -> str:
                return extraccion.llamar_gemini(client, modelo, mensaje)

            errores_api: tuple[type[Exception], ...] = (errors.APIError,)

            def no_disponible(e: Exception) -> bool:  # cuota agotada: reintentar en otra corrida
                return e.code == 429
        elif proveedor == "ollama":
            import requests

            modelo = Variable.get("ollama_model", default=None) or "qwen3:14b"
            url = Variable.get("ollama_url", default=None) or OLLAMA_URL_DEFAULT
            pausa = 0.0  # local: sin rate limit

            def llamar(mensaje: str) -> str:
                return extraccion.llamar_ollama(url, modelo, mensaje)

            errores_api = (requests.RequestException,)

            def no_disponible(e: Exception) -> bool:  # Ollama apagado o inalcanzable
                return isinstance(e, requests.ConnectionError)
        else:
            raise ValueError(f"llm_provider desconocido: {proveedor!r} (usa 'ollama' o 'gemini')")

        stats: Counter[str] = Counter()
        conn = _conexion()
        try:
            pendientes = db.correos_por_extraer(conn, p["max_correos"], MAX_INTENTOS)
            for i, c in enumerate(pendientes):
                if i:
                    time.sleep(pausa)  # respeta el rate limit del plan gratuito de Gemini
                mid = c["message_id"]
                respuesta = None
                try:
                    respuesta = llamar(
                        extraccion.armar_mensaje(c["remitente"], c["asunto"], c["fecha_correo"], c["texto"]))
                    ext = extraccion.Extraccion.model_validate_json(respuesta)
                except errores_api as e:
                    if no_disponible(e):
                        log.warning("%s no disponible; el resto queda pendiente: %s", proveedor, e)
                        stats["no_disponible"] += 1
                        break
                    db.guardar_resultado(conn, mid, estado="error", modelo=modelo, error=str(e)[:2000])
                    stats["error"] += 1
                    continue
                except (ValidationError, ValueError) as e:
                    db.guardar_resultado(conn, mid, estado="error", modelo=modelo,
                                         respuesta_ia=respuesta, error=str(e)[:2000])
                    stats["error"] += 1
                    continue

                try:
                    registro = extraccion.normalizar(
                        ext, remitente=c["remitente"], fecha_correo=c["fecha_correo"], texto=c["texto"],
                        asunto=c["asunto"] or "")
                except ValueError as e:
                    db.guardar_resultado(conn, mid, estado="descartado", modelo=modelo,
                                         respuesta_ia=respuesta, error=str(e)[:2000])
                    stats["descartado"] += 1
                    log.info("Descartado %s (%s): %s", mid, c["asunto"], e)
                    continue

                db.guardar_resultado(conn, mid, estado="extraido", modelo=modelo,
                                     respuesta_ia=respuesta, extraccion=registro)
                stats["extraido"] += 1
                if registro["alertas"]:
                    log.warning("Revisar %s: %s", mid, registro["alertas"])
        finally:
            conn.close()

        log.info("Extracción: %s de %s pendientes -> %s", sum(stats.values()), len(pendientes), dict(stats))
        procesados = stats["extraido"] + stats["descartado"]
        if pendientes and procesados == 0 and (stats["error"] or stats["no_disponible"]):
            raise RuntimeError(f"Ningún correo se pudo extraer con {proveedor}/{modelo}: {dict(stats)}.")
        return dict(stats)

    @task(trigger_rule=TriggerRule.ALL_DONE)  # carga lo extraído aunque la tarea anterior falle
    def cargar_movimientos() -> dict:
        from gastos_lib import db

        conn = _conexion()
        try:
            resultado = db.cargar_movimientos(conn)
        finally:
            conn.close()
        log.info("Carga: %s", resultado)
        return resultado

    @task
    def verificar() -> None:
        """Sin esta tarea la corrida queda en verde aunque falle Gmail: las anteriores corren igual (ALL_DONE)."""

    ingesta, extraccion = ingestar_correos(), extraer_con_llm()
    carga = cargar_movimientos()
    ingesta >> extraccion >> carga
    [ingesta, extraccion, carga] >> verificar()


control_gastos()
