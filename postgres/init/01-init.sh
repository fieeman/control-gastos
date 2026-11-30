#!/bin/bash
# Se ejecuta solo la primera vez (cuando el volumen pg_data está vacío).
# POSTGRES_DB (= airflow) ya lo crea la imagen; aquí se crea la BD de gastos con su propio usuario.
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-EOSQL
  CREATE ROLE ${GASTOS_DB_USER} LOGIN PASSWORD '${GASTOS_DB_PASSWORD}';
  CREATE DATABASE ${GASTOS_DB_NAME} OWNER ${GASTOS_DB_USER};
EOSQL

# Las tablas se crean como el usuario de la app para que sea dueño de los objetos
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$GASTOS_DB_NAME" \
  -c "SET ROLE ${GASTOS_DB_USER};" -f /schema/gastos.sql
