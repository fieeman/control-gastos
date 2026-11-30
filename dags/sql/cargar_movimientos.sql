-- Silver -> Gold: convierte los correos con estado 'extraido' en movimientos.
-- Se ejecuta en una sola transacción y es idempotente (se puede correr N veces).

-- 1) Dimensión medio de pago
INSERT INTO medio_pago (entidad, tipo, ultimos_digitos)
SELECT DISTINCT
       extraccion->>'mp_entidad',
       extraccion->>'mp_tipo',
       COALESCE(extraccion->>'mp_ultimos_digitos', '')
FROM correo_raw
WHERE estado = 'extraido'
ON CONFLICT DO NOTHING;

-- 2) Dimensión contraparte (la categoría la defines tú después, si quieres)
INSERT INTO contraparte (tipo, nombre, identificador)
SELECT DISTINCT
       extraccion->>'cp_tipo',
       extraccion->>'cp_nombre',
       COALESCE(extraccion->>'cp_identificador', '')
FROM correo_raw
WHERE estado = 'extraido'
  AND extraccion->>'cp_nombre' IS NOT NULL
ON CONFLICT DO NOTHING;

-- 3) Hechos. ON CONFLICT sin columna: ignora tanto el mismo correo (message_id) como
--    la misma operación llegada en otro correo (medio_pago_id + numero_operacion).
INSERT INTO movimiento (
    message_id, medio_pago_id, contraparte_id, tipo_operacion, direccion, monto, moneda,
    monto_cargado, moneda_cargo, tipo_cambio_correo, fecha_operacion, numero_operacion, categoria_ia, descripcion,
    excluir_balance, requiere_revision, alertas
)
SELECT r.message_id,
       mp.id,
       cp.id,
       e->>'tipo_operacion',
       e->>'direccion',
       (e->>'monto')::numeric,
       e->>'moneda',
       (e->>'monto_cargado')::numeric,
       e->>'moneda_cargo',
       (e->>'tipo_cambio')::numeric,
       (e->>'fecha_operacion')::timestamptz,
       e->>'numero_operacion',
       e->>'categoria',
       e->>'descripcion',
       COALESCE((e->>'excluir_balance')::boolean, false),
       jsonb_array_length(COALESCE(e->'alertas', '[]')) > 0,
       COALESCE(e->'alertas', '[]')
FROM correo_raw r
CROSS JOIN LATERAL (SELECT r.extraccion AS e) x
JOIN medio_pago mp
  ON  mp.entidad = e->>'mp_entidad'
  AND mp.tipo = e->>'mp_tipo'
  AND mp.ultimos_digitos = COALESCE(e->>'mp_ultimos_digitos', '')
LEFT JOIN contraparte cp
  ON  cp.tipo = e->>'cp_tipo'
  AND cp.nombre = e->>'cp_nombre'
  AND cp.identificador = COALESCE(e->>'cp_identificador', '')
WHERE r.estado = 'extraido'
ORDER BY r.fecha_correo
ON CONFLICT DO NOTHING;

-- 4) Marca los correos procesados y devuelve el conteo por estado
WITH upd AS (
    UPDATE correo_raw r
    SET estado = CASE WHEN EXISTS (SELECT 1 FROM movimiento m WHERE m.message_id = r.message_id)
                      THEN 'cargado' ELSE 'duplicado' END
    WHERE r.estado = 'extraido'
    RETURNING r.estado
)
SELECT estado, count(*)::int FROM upd GROUP BY estado;
