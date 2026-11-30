"""Acceso a la BD de gastos.

Recibe cualquier conexión DB-API de Postgres: PostgresHook (provider >= 6) entrega
psycopg 3 si está instalado y psycopg2 si no, así que aquí solo se usa la API común
(placeholders %s, executemany, JSON enviado como texto con ::jsonb).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

SQL_DIR = Path(__file__).resolve().parent.parent / "sql"


def _json(valor) -> str | None:
    return None if valor is None else json.dumps(valor, ensure_ascii=False)


def ids_existentes(conn, ids: list[str]) -> set[str]:
    if not ids:
        return set()
    with conn.cursor() as cur:
        cur.execute("SELECT message_id FROM correo_raw WHERE message_id = ANY(%s)", (list(ids),))
        return {r[0] for r in cur.fetchall()}


_COLS_CORREO = ["message_id", "thread_id", "rfc822_message_id", "remitente", "remitente_nombre",
                "asunto", "fecha_correo", "texto"]


def insertar_correos(conn, filas: list[dict]) -> int:
    if not filas:
        return 0
    antes = len(ids_existentes(conn, [f["message_id"] for f in filas]))
    with conn.cursor() as cur:
        cur.executemany(
            f"INSERT INTO correo_raw ({', '.join(_COLS_CORREO)}) "
            f"VALUES ({', '.join(['%s'] * len(_COLS_CORREO))}) ON CONFLICT (message_id) DO NOTHING",
            [tuple(f[c] for c in _COLS_CORREO) for f in filas],
        )
    conn.commit()
    return len(filas) - antes


def correos_por_extraer(conn, limite: int, max_intentos: int) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            """SELECT message_id, remitente, asunto, fecha_correo, texto
               FROM correo_raw
               WHERE estado IN ('pendiente', 'error') AND intentos < %s
               ORDER BY fecha_correo NULLS LAST
               LIMIT %s""",
            (max_intentos, limite),
        )
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def guardar_resultado(conn, message_id: str, *, estado: str, modelo: str | None,
                      respuesta_ia: str | None = None, extraccion: dict | None = None,
                      error: str | None = None) -> None:
    try:
        respuesta = json.loads(respuesta_ia) if respuesta_ia else None
    except json.JSONDecodeError:
        respuesta = {"texto_no_json": respuesta_ia}
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE correo_raw
               SET estado = %s, modelo_ia = %s, respuesta_ia = %s::jsonb, extraccion = %s::jsonb,
                   ultimo_error = %s, intentos = intentos + 1, extraido_en = now()
               WHERE message_id = %s""",
            (estado, modelo, _json(respuesta), _json(extraccion), error, message_id),
        )
    conn.commit()


def _sentencias(sql: str) -> list[str]:
    """Separa un script en sentencias (el archivo no usa ';' dentro de literales)."""
    sin_comentarios = re.sub(r"--[^\n]*", "", sql)
    return [s.strip() for s in sin_comentarios.split(";") if s.strip()]


def cargar_movimientos(conn) -> dict[str, int]:
    """Pasa los correos 'extraido' a medio_pago / contraparte / movimiento en una transacción."""
    sentencias = _sentencias((SQL_DIR / "cargar_movimientos.sql").read_text(encoding="utf-8"))
    try:
        with conn.cursor() as cur:
            for s in sentencias:
                cur.execute(s)
            resultado = {estado: n for estado, n in cur.fetchall()}  # la última es el SELECT de conteo
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return resultado
