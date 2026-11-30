"""Consulta tus gastos en lenguaje natural con el LLM local (Ollama), desde la terminal.

La lógica (prompt, SQL de solo lectura, respuesta) está en app/asistente.py, compartida con
la página de chat de la app.

Uso (en tu PC, con los contenedores levantados):

    uv run scripts/consultar.py                                  # modo conversación
    uv run scripts/consultar.py "¿cuánto gasté en comida este mes?"
    uv run scripts/consultar.py --sql "top 5 comercios del mes"  # muestra el SQL generado

Lee GASTOS_DB_*, OLLAMA_URL y OLLAMA_MODEL del .env. Postgres se publica en 127.0.0.1:5432.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import psycopg

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ / "app"))

from asistente import Asistente  # noqa: E402


def leer_env(ruta: Path) -> dict[str, str]:
    env = {}
    for linea in ruta.read_text(encoding="utf-8").splitlines():
        linea = linea.strip()
        if not linea or linea.startswith("#") or "=" not in linea:
            continue
        clave, valor = linea.split("=", 1)
        env[clave.strip()] = valor.strip().strip("'\"")
    return env


def main() -> None:
    ap = argparse.ArgumentParser(description="Consulta tus gastos en lenguaje natural")
    ap.add_argument("pregunta", nargs="*", help="si se omite, abre el modo conversación")
    ap.add_argument("--sql", action="store_true", help="muestra el SQL generado")
    args = ap.parse_args()

    env = leer_env(RAIZ / ".env")
    # Desde el host, Ollama está en localhost (host.docker.internal solo existe dentro de Docker)
    url = env.get("OLLAMA_URL", "").replace("host.docker.internal", "127.0.0.1") or "http://127.0.0.1:11434"
    modelo = env.get("OLLAMA_MODEL") or "qwen3:14b"
    conn = psycopg.connect(
        host="127.0.0.1", port=5432, dbname=env["GASTOS_DB_NAME"],
        user=env["GASTOS_DB_USER"], password=env["GASTOS_DB_PASSWORD"],
        autocommit=True,  # cada consulta abre su propia transacción de solo lectura en ejecutar()
    )
    mostrar_sql = (lambda sql: print(f"\n\033[2m{sql}\033[0m\n")) if args.sql else None
    asistente = Asistente(conn, url, modelo, al_generar_sql=mostrar_sql)

    if args.pregunta:
        print(asistente.preguntar(" ".join(args.pregunta)))
        return

    print(f"Consulta tus gastos ({modelo}). Escribe 'salir' para terminar.")
    while True:
        try:
            pregunta = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if pregunta.lower() in {"salir", "exit", "quit"}:
            break
        if not pregunta:
            continue
        try:
            print(asistente.preguntar(pregunta))
        except Exception as e:  # noqa: BLE001 - en modo conversación no se corta por una pregunta fallida
            print(f"No pude responder: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
