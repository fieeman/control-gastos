-- =====================================================================
-- BD de gastos. Se aplica en el primer arranque (postgres/init/01-init.sh).
-- Reaplicar a mano (es idempotente):
--   docker compose exec postgres psql -U postgres -d gastos -c "SET ROLE gastos_app;" -f /schema/gastos.sql
--
--   correo_raw  (bronze/silver)  texto limpio + JSON de Gemini + estado
--   medio_pago, contraparte, categoria  (dimensiones)
--   movimiento  (hechos: los de los correos + los que registras a mano en la app)
--   tipo_cambio (USD -> PEN diario del BCRP, lo llena el DAG tipo_cambio_bcrp)
--   saldo_inicial (saldo con el que empiezas; lo registras en la app)
--   estado_cuenta, estado_cuenta_fila (PDFs mensuales de ahorros y tarjeta, conciliados con movimiento)
--   v_movimientos, v_gastos_mensuales, v_balance_mensual  (consumo / BI, todo consolidado en soles)
-- =====================================================================

CREATE TABLE IF NOT EXISTS categoria (
    codigo  TEXT PRIMARY KEY,
    nombre  TEXT NOT NULL
);

-- Debe coincidir con el enum Categoria de dags/gastos_lib/extraccion.py
INSERT INTO categoria (codigo, nombre) VALUES
    ('alimentacion',         'Alimentación y restaurantes'),
    ('supermercado',         'Supermercado'),
    ('transporte',           'Transporte (taxi, apps, pasajes)'),
    ('combustible',          'Combustible'),
    ('telefonia_internet',   'Telefonía e internet'),
    ('servicios_hogar',      'Servicios del hogar (luz, agua, gas)'),
    ('vivienda',             'Vivienda (alquiler, mantenimiento)'),
    ('salud',                'Salud y farmacia'),
    ('educacion',            'Educación'),
    ('entretenimiento',      'Entretenimiento'),
    ('suscripciones',        'Suscripciones (streaming, software)'),
    ('compras',              'Compras y tiendas'),
    ('ropa',                 'Ropa y calzado'),
    ('viajes',               'Viajes'),
    ('mascotas',             'Mascotas'),
    ('transferencias',       'Transferencias a personas'),
    ('comisiones_impuestos', 'Comisiones, intereses e impuestos'),
    ('prestamos',            'Préstamos y deudas'),
    ('ingresos',             'Ingresos'),
    ('otros',                'Otros'),
    ('boda',                 'Boda')  -- solo a mano: el LLM no sabe qué compra es para la boda
ON CONFLICT (codigo) DO NOTHING;

-- ---------------------------------------------------------------- bronze / silver
CREATE TABLE IF NOT EXISTS correo_raw (
    message_id         TEXT PRIMARY KEY,                 -- id de Gmail
    thread_id          TEXT,
    rfc822_message_id  TEXT,
    remitente          TEXT NOT NULL,
    remitente_nombre   TEXT,
    asunto             TEXT,
    fecha_correo       TIMESTAMPTZ,
    texto              TEXT NOT NULL,                    -- cuerpo limpio (lo que ve Gemini)
    estado             TEXT NOT NULL DEFAULT 'pendiente'
                       CHECK (estado IN ('pendiente', 'extraido', 'descartado', 'error', 'cargado', 'duplicado')),
    intentos           SMALLINT NOT NULL DEFAULT 0,
    ultimo_error       TEXT,                             -- error o motivo de descarte
    modelo_ia          TEXT,
    respuesta_ia       JSONB,                            -- respuesta cruda de Gemini (auditoría)
    extraccion         JSONB,                            -- registro normalizado y validado
    ingestado_en       TIMESTAMPTZ NOT NULL DEFAULT now(),
    extraido_en        TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_correo_raw_estado ON correo_raw (estado);

-- ---------------------------------------------------------------- dimensiones
CREATE TABLE IF NOT EXISTS medio_pago (
    id               SERIAL PRIMARY KEY,
    entidad          TEXT NOT NULL,                      -- BCP, Yape, Interbank...
    tipo             TEXT NOT NULL
                     CHECK (tipo IN ('tarjeta_debito', 'tarjeta_credito', 'billetera_digital', 'cuenta_bancaria', 'otro')),
    ultimos_digitos  TEXT NOT NULL DEFAULT '',           -- '1234', '321' (nunca el número completo)
    alias            TEXT,                               -- opcional: "Débito sueldo"
    creado_en        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (entidad, tipo, ultimos_digitos)
);

CREATE TABLE IF NOT EXISTS contraparte (
    id             SERIAL PRIMARY KEY,
    tipo           TEXT NOT NULL CHECK (tipo IN ('comercio', 'persona', 'otro')),
    nombre         TEXT NOT NULL,                        -- normalizado: 'MOVISTAR APP MOVIL', 'MARIA PER*'
    identificador  TEXT NOT NULL DEFAULT '',             -- dígitos visibles del celular/cuenta: '654'
    alias          TEXT,                                 -- opcional: nombre amigable
    categoria      TEXT REFERENCES categoria (codigo),   -- opcional: fuerza la categoría de todos sus movimientos
    creado_en      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tipo, nombre, identificador)
);

-- ---------------------------------------------------------------- hechos
CREATE TABLE IF NOT EXISTS movimiento (
    id                 BIGSERIAL PRIMARY KEY,
    origen             TEXT NOT NULL DEFAULT 'correo',       -- correo | manual | estado_cuenta
    message_id         TEXT UNIQUE REFERENCES correo_raw (message_id),   -- NULL si es manual
    medio_pago_id      INT  REFERENCES medio_pago (id),                  -- opcional si es manual
    contraparte_id     INT  REFERENCES contraparte (id),
    tipo_operacion     TEXT NOT NULL,
    direccion          TEXT NOT NULL CHECK (direccion IN ('cargo', 'abono')),
    monto              NUMERIC(12, 2) NOT NULL CHECK (monto > 0),   -- en la moneda de la operación
    moneda             CHAR(3) NOT NULL CHECK (moneda IN ('PEN', 'USD')),
    monto_cargado      NUMERIC(12, 2),                              -- si el correo muestra la conversión
    moneda_cargo       CHAR(3) CHECK (moneda_cargo IN ('PEN', 'USD')),
    tipo_cambio_correo NUMERIC(10, 4),
    fecha_operacion    TIMESTAMPTZ NOT NULL,
    numero_operacion   TEXT,
    categoria_ia       TEXT REFERENCES categoria (codigo),   -- NULL si es manual
    categoria_manual   TEXT REFERENCES categoria (codigo),   -- override puntual (o la categoría del manual)
    descripcion        TEXT,
    requiere_revision  BOOLEAN NOT NULL DEFAULT false,
    alertas            JSONB NOT NULL DEFAULT '[]',
    nota               TEXT,                                 -- tu comentario (lo ve también el LLM al consultar)
    excluir_balance    BOOLEAN NOT NULL DEFAULT false,       -- movimientos entre tus cuentas, pagos de tarjeta...
    creado_en          TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- La misma operación no se registra dos veces aunque llegue en dos correos
CREATE UNIQUE INDEX IF NOT EXISTS ux_movimiento_operacion
    ON movimiento (medio_pago_id, numero_operacion) WHERE numero_operacion IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_movimiento_fecha ON movimiento (fecha_operacion);

-- Para instalaciones creadas antes de soportar dólares
ALTER TABLE movimiento ADD COLUMN IF NOT EXISTS monto_cargado      NUMERIC(12, 2);
ALTER TABLE movimiento ADD COLUMN IF NOT EXISTS moneda_cargo       CHAR(3);
ALTER TABLE movimiento ADD COLUMN IF NOT EXISTS tipo_cambio_correo NUMERIC(10, 4);

-- Para instalaciones creadas antes de la app (movimientos manuales y exclusiones)
ALTER TABLE movimiento ADD COLUMN IF NOT EXISTS origen TEXT NOT NULL DEFAULT 'correo';
ALTER TABLE movimiento ADD COLUMN IF NOT EXISTS excluir_balance BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE movimiento ALTER COLUMN message_id DROP NOT NULL;
ALTER TABLE movimiento ALTER COLUMN medio_pago_id DROP NOT NULL;
ALTER TABLE movimiento ALTER COLUMN categoria_ia DROP NOT NULL;
-- Un movimiento de correo trae todo lo que extrajo el LLM; uno del estado de cuenta, su cuenta y la categoría
-- sugerida; uno manual necesita al menos su categoría.
ALTER TABLE movimiento DROP CONSTRAINT IF EXISTS movimiento_origen_check;
ALTER TABLE movimiento DROP CONSTRAINT IF EXISTS ck_movimiento_origen;
ALTER TABLE movimiento ADD CONSTRAINT ck_movimiento_origen CHECK (
    (origen = 'correo' AND message_id IS NOT NULL AND medio_pago_id IS NOT NULL AND categoria_ia IS NOT NULL)
    OR (origen = 'estado_cuenta' AND message_id IS NULL AND medio_pago_id IS NOT NULL AND categoria_ia IS NOT NULL)
    OR (origen = 'manual' AND message_id IS NULL AND categoria_manual IS NOT NULL)
);

-- Tipo de cambio diario (S/ por unidad de moneda extranjera). Fuente por defecto:
-- BCRP serie PD04640PD "TC Sistema bancario SBS (S/ por US$) - Venta".
CREATE TABLE IF NOT EXISTS tipo_cambio (
    fecha           DATE NOT NULL,
    moneda          CHAR(3) NOT NULL,
    pen_por_unidad  NUMERIC(10, 4) NOT NULL CHECK (pen_por_unidad > 0),
    fuente          TEXT NOT NULL,
    actualizado_en  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (moneda, fecha)
);

-- Saldo (suma de tus cuentas) al inicio de un mes. El balance acumula desde el mes más reciente registrado
-- aquí; la app solo muestra ese mes y los siguientes.
CREATE TABLE IF NOT EXISTS saldo_inicial (
    mes             DATE PRIMARY KEY CHECK (mes = date_trunc('month', mes)::date),
    monto_pen       NUMERIC(12, 2) NOT NULL,
    nota            TEXT,
    origen          TEXT NOT NULL DEFAULT 'manual' CHECK (origen IN ('manual', 'estado_cuenta')),
    actualizado_en  TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE saldo_inicial ADD COLUMN IF NOT EXISTS origen TEXT NOT NULL DEFAULT 'manual';

-- Estados de cuenta (PDF mensual de BCP): de la cuenta de ahorros y de la tarjeta (uno por moneda). Cada fila
-- queda enlazada al movimiento con el que se concilió (llegó también por correo) o al que se creó a partir de ella
-- (origen = 'estado_cuenta'). En la tarjeta, saldo = deuda: saldo_final = anterior + cargos - abonos.
CREATE TABLE IF NOT EXISTS estado_cuenta (
    id              SERIAL PRIMARY KEY,
    message_id      TEXT NOT NULL,                        -- correo de Gmail con el PDF
    tipo            TEXT NOT NULL DEFAULT 'ahorros' CHECK (tipo IN ('ahorros', 'corriente', 'tarjeta')),
    moneda          CHAR(3) NOT NULL DEFAULT 'PEN',
    medio_pago_id   INT  NOT NULL REFERENCES medio_pago (id),
    tipo_cuenta     TEXT NOT NULL,                        -- 'CUENTA SUELDO BCP'
    desde           DATE NOT NULL,
    hasta           DATE NOT NULL,
    saldo_anterior  NUMERIC(12, 2) NOT NULL,
    total_cargos    NUMERIC(12, 2) NOT NULL,
    total_abonos    NUMERIC(12, 2) NOT NULL,
    saldo_final     NUMERIC(12, 2) NOT NULL,
    fecha_limite_pago DATE,                               -- solo tarjeta
    deuda_cuotas    NUMERIC(12, 2),                       -- solo tarjeta: capital de compras en cuotas por facturar
    cargado_en      TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Para instalaciones con la versión solo de ahorros
ALTER TABLE estado_cuenta ADD COLUMN IF NOT EXISTS tipo TEXT NOT NULL DEFAULT 'ahorros';
ALTER TABLE estado_cuenta DROP CONSTRAINT IF EXISTS estado_cuenta_tipo_check;
ALTER TABLE estado_cuenta ADD CONSTRAINT estado_cuenta_tipo_check CHECK (tipo IN ('ahorros', 'corriente', 'tarjeta'));
ALTER TABLE estado_cuenta ADD COLUMN IF NOT EXISTS moneda CHAR(3) NOT NULL DEFAULT 'PEN';
ALTER TABLE estado_cuenta ADD COLUMN IF NOT EXISTS fecha_limite_pago DATE;
ALTER TABLE estado_cuenta ADD COLUMN IF NOT EXISTS deuda_cuotas NUMERIC(12, 2);
ALTER TABLE estado_cuenta DROP CONSTRAINT IF EXISTS estado_cuenta_message_id_key;
ALTER TABLE estado_cuenta DROP CONSTRAINT IF EXISTS estado_cuenta_medio_pago_id_desde_hasta_key;
CREATE UNIQUE INDEX IF NOT EXISTS ux_estado_cuenta_correo ON estado_cuenta (message_id, moneda);
CREATE UNIQUE INDEX IF NOT EXISTS ux_estado_cuenta_periodo ON estado_cuenta (medio_pago_id, moneda, desde, hasta);

CREATE TABLE IF NOT EXISTS estado_cuenta_fila (
    estado_cuenta_id  INT  NOT NULL REFERENCES estado_cuenta (id) ON DELETE CASCADE,
    linea             INT  NOT NULL,
    fecha             DATE NOT NULL,
    descripcion       TEXT NOT NULL,
    monto             NUMERIC(12, 2) NOT NULL CHECK (monto > 0),
    direccion         TEXT NOT NULL CHECK (direccion IN ('cargo', 'abono')),
    movimiento_id     BIGINT REFERENCES movimiento (id) ON DELETE SET NULL,
    conciliado        BOOLEAN NOT NULL,                   -- true: ya existía (correo/manual); false: se creó
    PRIMARY KEY (estado_cuenta_id, linea)
);
CREATE INDEX IF NOT EXISTS ix_estado_cuenta_fila_mov ON estado_cuenta_fila (movimiento_id);

-- Umbrales de presupuesto ya avisados por Telegram (DAG alerta_presupuesto): uno por ciclo (día en que empezó,
-- al pagar la tarjeta), presupuesto ('variable', 'uber') y umbral
CREATE TABLE IF NOT EXISTS alerta_presupuesto (
    ciclo       DATE NOT NULL,
    presupuesto TEXT NOT NULL DEFAULT 'variable',
    umbral      INT  NOT NULL,
    enviado_en  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (ciclo, presupuesto, umbral)
);
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'alerta_presupuesto' AND column_name = 'mes') THEN
        ALTER TABLE alerta_presupuesto RENAME COLUMN mes TO ciclo;
    END IF;
END $$;
ALTER TABLE alerta_presupuesto ADD COLUMN IF NOT EXISTS presupuesto TEXT NOT NULL DEFAULT 'variable';
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey)
                   WHERE i.indrelid = 'alerta_presupuesto'::regclass AND i.indisprimary AND a.attname = 'presupuesto') THEN
        ALTER TABLE alerta_presupuesto DROP CONSTRAINT alerta_presupuesto_pkey,
                                       ADD PRIMARY KEY (ciclo, presupuesto, umbral);
    END IF;
END $$;

-- Tarjeta: planes de cuotas facturados en el ciclo (la cuota n de N de cada compra) y el "Plan de cuotas de los
-- próximos 6 meses" del banco (mes = en el que se factura; se paga hasta la fecha límite del mes siguiente).
CREATE TABLE IF NOT EXISTS estado_cuenta_cuota (
    estado_cuenta_id  INT  NOT NULL REFERENCES estado_cuenta (id) ON DELETE CASCADE,
    linea             INT  NOT NULL,
    fecha_compra      DATE NOT NULL,
    descripcion       TEXT NOT NULL,
    monto_compra      NUMERIC(12, 2) NOT NULL,
    numero            INT  NOT NULL,
    total_cuotas      INT  NOT NULL,
    capital           NUMERIC(12, 2) NOT NULL,
    interes           NUMERIC(12, 2) NOT NULL,
    PRIMARY KEY (estado_cuenta_id, linea)
);

CREATE TABLE IF NOT EXISTS estado_cuenta_proyeccion (
    estado_cuenta_id  INT  NOT NULL REFERENCES estado_cuenta (id) ON DELETE CASCADE,
    mes               DATE NOT NULL,
    monto             NUMERIC(12, 2) NOT NULL,
    PRIMARY KEY (estado_cuenta_id, mes)
);

-- Meses (por fecha de inicio) que tienen estado de cuenta de TODAS las cuentas en soles: solo en esos el
-- saldo total es real. Si una cuenta no envió su estado ese mes, sumar las demás daría un total engañoso.
CREATE OR REPLACE VIEW v_meses_cuentas_completas AS
SELECT e.desde, sum(e.saldo_anterior) AS saldo_anterior, sum(e.saldo_final) AS saldo_final,
       string_agg(e.tipo_cuenta || ' *' || mp.ultimos_digitos, ' + ' ORDER BY mp.ultimos_digitos) AS cuentas,
       max(e.hasta) AS hasta
FROM estado_cuenta e
JOIN medio_pago mp ON mp.id = e.medio_pago_id
WHERE e.tipo IN ('ahorros', 'corriente') AND e.moneda = 'PEN'
GROUP BY e.desde
HAVING count(DISTINCT medio_pago_id) = (SELECT count(DISTINCT medio_pago_id) FROM estado_cuenta
                                         WHERE tipo IN ('ahorros', 'corriente') AND moneda = 'PEN');

-- Saldo inicial automático: la suma de los saldos anteriores del primer mes con estado de cuenta de todas tus
-- cuentas. Lo llama el DAG estados_cuenta después de cada carga (y la app al volver al automático). Uno manual
-- tiene prioridad.
CREATE OR REPLACE FUNCTION saldo_inicial_automatico() RETURNS void LANGUAGE sql AS $$
    DELETE FROM saldo_inicial WHERE origen = 'estado_cuenta';
    INSERT INTO saldo_inicial (mes, monto_pen, nota, origen)
    SELECT date_trunc('month', desde)::date, saldo_anterior,
           'Automático: suma de tus cuentas según los estados de cuenta', 'estado_cuenta'
    FROM v_meses_cuentas_completas
    WHERE NOT EXISTS (SELECT 1 FROM saldo_inicial WHERE origen = 'manual')
    ORDER BY desde
    LIMIT 1;
$$;

-- ---------------------------------------------------------------- vistas
DROP VIEW IF EXISTS v_saldo_hoy;
DROP VIEW IF EXISTS v_saldo_hoy_cuentas;
DROP VIEW IF EXISTS v_cuotas_proximos_meses;
DROP VIEW IF EXISTS v_cuotas_por_pagar;
DROP VIEW IF EXISTS v_saldo_mensual;
DROP VIEW IF EXISTS v_balance_mensual;
DROP VIEW IF EXISTS v_balance_por_vista;
DROP VIEW IF EXISTS v_gastos_mensuales;
DROP VIEW IF EXISTS v_movimientos;

-- monto_pen: lo que te costó en soles.
--   1) operación en soles                         -> monto
--   2) el correo muestra lo cargado en soles      -> monto_cargado
--   3) si no, tipo de cambio BCRP del día (o el último publicado en los 7 días previos:
--      fines de semana y feriados no hay publicación)
-- Categoría final: override del movimiento > categoría de la contraparte > sugerencia de Gemini
CREATE VIEW v_movimientos AS
SELECT m.id,
       m.origen,
       m.fecha_operacion AT TIME ZONE 'America/Lima'             AS fecha_local,
       m.fecha_operacion,
       m.tipo_operacion,
       m.direccion,
       m.monto,
       m.moneda,
       CASE WHEN m.moneda = 'PEN' THEN m.monto
            WHEN m.moneda_cargo = 'PEN' THEN m.monto_cargado
            ELSE round(m.monto * tc.pen_por_unidad, 2) END       AS monto_pen,
       CASE WHEN m.moneda = 'PEN' THEN NULL
            WHEN m.moneda_cargo = 'PEN' THEN m.tipo_cambio_correo
            ELSE tc.pen_por_unidad END                           AS tipo_cambio,
       CASE WHEN m.moneda = 'PEN' THEN NULL
            WHEN m.moneda_cargo = 'PEN' THEN 'correo'
            WHEN tc.pen_por_unidad IS NOT NULL THEN tc.fuente || ' ' || tc.fecha
            END                                                  AS fuente_tipo_cambio,
       COALESCE(m.categoria_manual, cp.categoria, m.categoria_ia) AS categoria,
       mp.entidad,
       COALESCE(mp.alias, mp.entidad || ' ' || mp.tipo
                || CASE WHEN mp.ultimos_digitos <> '' THEN ' *' || mp.ultimos_digitos ELSE '' END,
                'Sin medio de pago')                             AS medio_pago,
       cp.tipo                                                   AS contraparte_tipo,
       COALESCE(cp.alias, cp.nombre)                             AS contraparte,
       m.numero_operacion,
       m.descripcion,
       m.nota,
       m.excluir_balance,
       -- Flujo de caja: solo lo que entra y sale de tus cuentas. Lo de la tarjeta de crédito (consumos, intereses,
       -- devoluciones) no cuenta cuando ocurre sino cuando la pagas: el pago a la tarjeta sí cuenta como gasto.
       CASE WHEN m.tipo_operacion = 'pago_tarjeta_propia'
                 THEN m.direccion = 'cargo' AND mp.tipo IS DISTINCT FROM 'tarjeta_credito'
            WHEN mp.tipo = 'tarjeta_credito' THEN false
            ELSE NOT m.excluir_balance END                       AS cuenta_en_caja,
       mp.tipo                                                   AS medio_pago_tipo,
       m.requiere_revision,
       m.alertas,
       r.asunto,
       m.message_id
FROM movimiento m
LEFT JOIN medio_pago mp  ON mp.id = m.medio_pago_id
LEFT JOIN contraparte cp ON cp.id = m.contraparte_id
LEFT JOIN correo_raw r   ON r.message_id = m.message_id
LEFT JOIN LATERAL (
    SELECT t.pen_por_unidad, t.fuente, t.fecha
    FROM tipo_cambio t
    WHERE m.moneda <> 'PEN'
      AND t.moneda = m.moneda
      AND t.fecha <= (m.fecha_operacion AT TIME ZONE 'America/Lima')::date
      AND t.fecha >  (m.fecha_operacion AT TIME ZONE 'America/Lima')::date - 7
    ORDER BY t.fecha DESC
    LIMIT 1
) tc ON true;

-- Gasto neto en soles = cargos - extornos (los demás abonos son ingresos y no se restan).
-- gasto_usd muestra cuánto de ese gasto fue originalmente en dólares.
-- sin_tipo_cambio > 0 => hay movimientos en USD sin conversión todavía (gasto_neto_pen incompleto).
CREATE VIEW v_gastos_mensuales AS
SELECT date_trunc('month', fecha_local)::date AS mes,
       categoria,
       count(*) FILTER (WHERE direccion = 'cargo') AS n_cargos,
       COALESCE(sum(monto_pen) FILTER (WHERE direccion = 'cargo'), 0)
         - COALESCE(sum(monto_pen) FILTER (WHERE tipo_operacion = 'extorno'), 0) AS gasto_neto_pen,
       COALESCE(sum(monto) FILTER (WHERE moneda = 'USD' AND direccion = 'cargo'), 0)
         - COALESCE(sum(monto) FILTER (WHERE moneda = 'USD' AND tipo_operacion = 'extorno'), 0) AS gasto_usd,
       count(*) FILTER (WHERE monto_pen IS NULL) AS sin_tipo_cambio
FROM v_movimientos
WHERE (direccion = 'cargo' OR tipo_operacion = 'extorno')
  AND NOT excluir_balance
GROUP BY 1, 2;

-- Balance del mes: ingresos (abonos que no son extornos) - gasto neto (cargos - extornos), en dos vistas:
--   devengado: el gasto cuenta cuando compras (una compra en cuotas, entera el día de la compra). No cuenta los
--              movimientos marcados con excluir_balance (transferencias entre tus cuentas, pagos de tarjeta).
--   caja:      cuenta cuando el dinero sale de tus cuentas (la tarjeta, cuando la pagas): ver cuenta_en_caja.
-- saldo_final_pen: saldo inicial + balances acumulados desde su mes (NULL en los meses anteriores o sin saldo).
CREATE VIEW v_balance_por_vista AS
WITH flujo AS (
SELECT v.vista,
       date_trunc('month', fecha_local)::date AS mes,
       COALESCE(sum(monto_pen) FILTER (WHERE direccion = 'abono' AND tipo_operacion <> 'extorno'), 0) AS ingresos_pen,
       COALESCE(sum(monto_pen) FILTER (WHERE direccion = 'cargo'), 0)
         - COALESCE(sum(monto_pen) FILTER (WHERE tipo_operacion = 'extorno'), 0) AS gastos_pen,
       COALESCE(sum(monto_pen) FILTER (WHERE direccion = 'abono' AND tipo_operacion <> 'extorno'), 0)
         - COALESCE(sum(monto_pen) FILTER (WHERE direccion = 'cargo'), 0)
         + COALESCE(sum(monto_pen) FILTER (WHERE tipo_operacion = 'extorno'), 0) AS balance_pen,
       count(*) FILTER (WHERE monto_pen IS NULL) AS sin_tipo_cambio
FROM v_movimientos
CROSS JOIN LATERAL (VALUES ('devengado', NOT excluir_balance), ('caja', cuenta_en_caja)) v (vista, cuenta)
WHERE v.cuenta
GROUP BY 1, 2
), ancla AS (
    SELECT mes, monto_pen FROM saldo_inicial ORDER BY mes DESC LIMIT 1
)
SELECT f.*,
       CASE WHEN f.mes >= a.mes
            THEN a.monto_pen + sum(f.balance_pen) FILTER (WHERE f.mes >= a.mes)
                                 OVER (PARTITION BY f.vista ORDER BY f.mes)
       END AS saldo_final_pen
FROM flujo f
LEFT JOIN ancla a ON true;

CREATE VIEW v_balance_mensual AS
SELECT mes, ingresos_pen, gastos_pen, balance_pen, sin_tipo_cambio, saldo_final_pen
FROM v_balance_por_vista
WHERE vista = 'devengado';

-- Saldos reales al cierre de cada mes, según los estados de cuenta: lo que hay en tus cuentas en soles (solo en
-- los meses con estado de cuenta de todas) y lo que se debe en las tarjetas (el ciclo cuenta en el mes en que
-- cierra; dólares al tipo de cambio del cierre). NULL si falta un estado de cuenta.
--   deuda_tarjetas_pen: lo facturado (a pagar hasta fecha_limite_pago).
--   deuda_cuotas_pen:   capital de las compras en cuotas que aún no se factura (se paga en los meses siguientes).
CREATE VIEW v_saldo_mensual AS
WITH cuentas AS (
    SELECT date_trunc('month', desde)::date AS mes, saldo_final AS saldo_cuentas_pen
    FROM v_meses_cuentas_completas
), tarjetas AS (
    SELECT date_trunc('month', e.hasta)::date AS mes,
           sum(round(e.saldo_final * tc.factor, 2)) AS deuda_tarjetas_pen,
           sum(round(e.deuda_cuotas * tc.factor, 2)) AS deuda_cuotas_pen,
           max(e.fecha_limite_pago) AS fecha_limite_pago
    FROM estado_cuenta e
    LEFT JOIN LATERAL (
        SELECT CASE WHEN e.moneda = 'PEN' THEN 1 ELSE (
                   SELECT t.pen_por_unidad FROM tipo_cambio t
                   WHERE t.moneda = e.moneda AND t.fecha <= e.hasta ORDER BY t.fecha DESC LIMIT 1) END AS factor
    ) tc ON true
    WHERE e.tipo = 'tarjeta'
    GROUP BY 1
)
SELECT mes, c.saldo_cuentas_pen, t.deuda_tarjetas_pen, t.deuda_cuotas_pen, t.fecha_limite_pago,
       c.saldo_cuentas_pen - COALESCE(t.deuda_tarjetas_pen, 0) - COALESCE(t.deuda_cuotas_pen, 0) AS neto_pen
FROM cuentas c
FULL JOIN tarjetas t USING (mes);

-- Compras en cuotas a las que les quedan cuotas, según cada estado de cuenta de la tarjeta (cierre). La cuota
-- n ya está facturada en ese ciclo; por_pagar es aproximado: cuotas restantes x la cuota de este mes.
CREATE VIEW v_cuotas_por_pagar AS
SELECT e.hasta AS cierre, e.moneda, c.descripcion, c.fecha_compra, c.monto_compra, c.numero, c.total_cuotas,
       c.total_cuotas - c.numero AS cuotas_restantes,
       c.capital + c.interes AS cuota_mensual,
       (c.total_cuotas - c.numero) * (c.capital + c.interes) AS por_pagar
FROM estado_cuenta_cuota c
JOIN estado_cuenta e ON e.id = c.estado_cuenta_id
WHERE c.numero < c.total_cuotas;

-- "Plan de cuotas de los próximos 6 meses" de cada estado de cuenta de la tarjeta (cierre): cuánto de cuotas se
-- factura cada mes (se paga hasta la fecha límite del mes siguiente). Dólares al tipo de cambio del cierre.
CREATE VIEW v_cuotas_proximos_meses AS
SELECT e.hasta AS cierre, p.mes, e.moneda, p.monto,
       CASE WHEN e.moneda = 'PEN' THEN p.monto ELSE round(p.monto * tc.pen_por_unidad, 2) END AS monto_pen
FROM estado_cuenta_proyeccion p
JOIN estado_cuenta e ON e.id = p.estado_cuenta_id
LEFT JOIN LATERAL (
    SELECT t.pen_por_unidad FROM tipo_cambio t
    WHERE t.moneda = e.moneda AND t.fecha <= e.hasta ORDER BY t.fecha DESC LIMIT 1
) tc ON true
WHERE p.monto > 0;

-- Saldo HOY de cada cuenta (una fila por cuenta con estado de cuenta): su saldo real al cierre del último estado de
-- cuenta + todo lo que movió dinero en ella después (correos y registros), aunque no cuente en el balance (pago de
-- la tarjeta, ahorro en Tyba o wardadito). Cada movimiento va a la cuenta donde suele aparecer su medio de pago en
-- los estados de cuenta (la tarjeta de débito y Yape, a la cuenta sueldo); lo registrado sin medio de pago, a la
-- cuenta de ahorros. De una transferencia entre tus cuentas el correo solo trae la salida: la entrada a la otra
-- cuenta se toma del "Enviado a" del correo. La tarjeta de crédito no cuenta (se paga después).
CREATE VIEW v_saldo_hoy_cuentas AS
WITH cuentas AS (
    SELECT DISTINCT ON (e.medio_pago_id) e.medio_pago_id AS cuenta_id, e.tipo, e.hasta, e.saldo_final,
           COALESCE(mp.alias, e.tipo_cuenta || ' *' || mp.ultimos_digitos) AS cuenta
    FROM estado_cuenta e
    JOIN medio_pago mp ON mp.id = e.medio_pago_id
    WHERE e.tipo IN ('ahorros', 'corriente') AND e.moneda = 'PEN'
    ORDER BY e.medio_pago_id, e.hasta DESC
), cuenta_de_medio AS (
    SELECT DISTINCT ON (m.medio_pago_id) m.medio_pago_id, e.medio_pago_id AS cuenta_id
    FROM estado_cuenta_fila f
    JOIN estado_cuenta e ON e.id = f.estado_cuenta_id
    JOIN movimiento m ON m.id = f.movimiento_id
    WHERE e.tipo IN ('ahorros', 'corriente') AND m.medio_pago_id IS NOT NULL
    GROUP BY m.medio_pago_id, e.medio_pago_id
    ORDER BY m.medio_pago_id, count(*) DESC
), por_defecto AS (
    SELECT cuenta_id FROM cuentas ORDER BY tipo = 'ahorros' DESC, cuenta_id LIMIT 1
), patas AS (
    SELECT COALESCE(cm.cuenta_id, d.cuenta_id) AS cuenta_id, v.fecha_local::date AS fecha, v.monto_pen,
           CASE WHEN v.direccion = 'abono' THEN v.monto_pen ELSE -v.monto_pen END AS monto
    FROM v_movimientos v
    JOIN movimiento m ON m.id = v.id
    CROSS JOIN por_defecto d
    LEFT JOIN cuenta_de_medio cm ON cm.medio_pago_id = m.medio_pago_id
    WHERE v.medio_pago_tipo IS DISTINCT FROM 'tarjeta_credito'
    UNION ALL
    SELECT destino.id, v.fecha_local::date, v.monto_pen, v.monto_pen
    FROM v_movimientos v
    JOIN correo_raw r ON r.message_id = v.message_id
    JOIN medio_pago destino ON destino.tipo = 'cuenta_bancaria'
                           AND destino.ultimos_digitos = substring(r.texto FROM 'Enviado a[^0-9]*\*+\s*(\d{4})')
    WHERE v.tipo_operacion = 'transferencia_propia' AND v.direccion = 'cargo'
)
SELECT c.cuenta_id, c.cuenta, c.hasta AS al, c.saldo_final AS saldo_al_cierre,
       COALESCE(sum(p.monto), 0) AS movimientos_pen,
       c.saldo_final + COALESCE(sum(p.monto), 0) AS saldo_pen,
       count(*) FILTER (WHERE p.fecha IS NOT NULL AND p.monto_pen IS NULL) AS sin_tipo_cambio
FROM cuentas c
LEFT JOIN patas p ON p.cuenta_id = c.cuenta_id AND p.fecha > c.hasta
GROUP BY c.cuenta_id, c.cuenta, c.hasta, c.saldo_final;

-- Lo que tienes y debes HOY (una fila), para no esperar al próximo estado de cuenta:
--   cuentas: la suma de v_saldo_hoy_cuentas.
--   tarjeta: lo facturado en el último estado de cuenta - lo pagado desde su cierre + lo consumido desde su cierre.
--            Si después del cierre hiciste un "Pago total" (lo dice el correo del pago), la deuda quedó en cero salvo
--            los consumos que BCP aún no procesaba (lo hace 1-2 días después): se cuentan desde el día anterior al
--            pago. En ambos casos se suma el capital de las cuotas por facturar.
CREATE VIEW v_saldo_hoy AS
WITH cuentas AS (
    SELECT min(al) AS hasta, sum(saldo_al_cierre) AS saldo_final, sum(movimientos_pen) AS neto,
           sum(sin_tipo_cambio) AS sin_tipo_cambio
    FROM v_saldo_hoy_cuentas
), tarjeta AS (
    SELECT c.hasta, s.deuda_tarjetas_pen, COALESCE(s.deuda_cuotas_pen, 0) AS deuda_cuotas_pen,
           (SELECT max(m.fecha_operacion AT TIME ZONE 'America/Lima')::date
            FROM movimiento m JOIN correo_raw r ON r.message_id = m.message_id
            WHERE m.tipo_operacion = 'pago_tarjeta_propia' AND r.texto ~* 'tipo de pago\s*\|\s*pago total') AS pago_total
    FROM (SELECT max(hasta) AS hasta FROM estado_cuenta WHERE tipo = 'tarjeta') c
    JOIN v_saldo_mensual s ON s.mes = date_trunc('month', c.hasta)::date
), mov_tarjeta AS (
    SELECT COALESCE(sum(v.monto_pen) FILTER (WHERE v.medio_pago_tipo IS DISTINCT FROM 'tarjeta_credito'
                                                AND v.tipo_operacion = 'pago_tarjeta_propia'), 0) AS pagos,
           COALESCE(sum(CASE WHEN v.direccion = 'cargo' THEN v.monto_pen ELSE -v.monto_pen END)
                      FILTER (WHERE v.medio_pago_tipo = 'tarjeta_credito' AND NOT v.excluir_balance), 0) AS consumos,
           COALESCE(sum(CASE WHEN v.direccion = 'cargo' THEN v.monto_pen ELSE -v.monto_pen END)
                      FILTER (WHERE v.medio_pago_tipo = 'tarjeta_credito' AND NOT v.excluir_balance
                                AND v.fecha_local::date >= t.pago_total - 1), 0) AS consumos_sin_pagar,
           count(*) FILTER (WHERE v.monto_pen IS NULL) AS sin_tipo_cambio
    FROM v_movimientos v, tarjeta t
    WHERE v.fecha_local::date > t.hasta
), deuda AS (
    SELECT t.hasta, t.pago_total, t.deuda_tarjetas_pen, t.deuda_cuotas_pen, mt.pagos, mt.consumos,
           mt.sin_tipo_cambio,
           GREATEST(CASE WHEN t.pago_total > t.hasta THEN mt.consumos_sin_pagar
                         ELSE t.deuda_tarjetas_pen - mt.pagos + mt.consumos END, 0) + t.deuda_cuotas_pen AS total
    FROM tarjeta t, mov_tarjeta mt
)
SELECT c.hasta AS cuentas_al,
       c.saldo_final AS saldo_cuentas_al_cierre,
       c.neto AS movimientos_cuentas_pen,
       c.saldo_final + c.neto AS saldo_cuentas_pen,
       d.hasta AS tarjeta_al,
       d.deuda_tarjetas_pen AS facturado_pen,
       d.pagos AS pagado_pen,
       d.consumos AS consumos_pen,
       CASE WHEN d.pago_total > d.hasta THEN d.pago_total END AS pago_total_el,
       d.deuda_cuotas_pen AS cuotas_pen,
       d.total AS deuda_tarjeta_pen,
       c.saldo_final + c.neto - COALESCE(d.total, 0) AS neto_pen,
       c.sin_tipo_cambio + COALESCE(d.sin_tipo_cambio, 0) AS sin_tipo_cambio
FROM cuentas c
LEFT JOIN deuda d ON true
WHERE c.hasta IS NOT NULL;
