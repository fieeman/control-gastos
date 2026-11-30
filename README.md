# Control de gastos con Airflow 3: Gmail → LLM (Ollama o Gemini) → PostgreSQL

```
                     DAG control_gastos (cada 15 min)
 Gmail API ──► ingestar_correos ──► extraer_con_llm ──► cargar_movimientos
 (solo lectura)      │                     │                      │
                     ▼                     ▼                      ▼
              correo_raw (texto)   correo_raw.extraccion   medio_pago / contraparte / movimiento
                 bronze                  silver                       gold
```

- **Airflow 3.3.2** con LocalExecutor (api-server, scheduler, dag-processor) y Postgres 16, todo en Docker Compose.
- **Gmail API** con OAuth y alcance `gmail.readonly`. No se necesita contraseña de aplicación y el pipeline no puede modificar tu correo.
- **LLM local con Ollama** (`qwen3:14b` por defecto) o **Gemini**, según `LLM_PROVIDER`. Cualquiera de los dos devuelve JSON con un esquema estricto (Pydantic → `response_schema`), con un prompt y ejemplos
  armados a partir de tus correos reales de Yape y BCP.
- **Validación determinística** después del LLM, más un modelo dimensional listo para BI.
- **Soles y dólares**: cada movimiento guarda su moneda original y las vistas lo consolidan en soles, usando la
  conversión del correo o el tipo de cambio diario del BCRP (un segundo DAG, `tipo_cambio_bcrp`).

## Estructura

```
control-gastos-airflow/
├── docker-compose.yml · Dockerfile · requirements.txt · .env.example
├── dags/
│   ├── control_gastos.py          # DAG principal (cada 15 min)
│   ├── tipo_cambio_bcrp.py        # DAG del tipo de cambio USD→PEN (diario, 20:00)
│   ├── estados_cuenta.py          # DAG de los estados de cuenta en PDF (diario, 07:00)
│   ├── alerta_presupuesto.py      # DAG de la alerta de presupuesto por Telegram (cada hora)
│   ├── .airflowignore
│   ├── gastos_lib/
│   │   ├── gmail.py               # listar / descargar correos (raw RFC 822)
│   │   ├── parsing.py             # MIME → texto limpio "etiqueta | valor"
│   │   ├── extraccion.py          # esquema, prompt, llamada a Gemini, validación
│   │   ├── tipo_cambio.py         # API del BCRP
│   │   ├── estado_cuenta.py       # PDF de ahorros/corriente: lectura, validación y conciliación
│   │   ├── estado_tarjeta.py      # PDF de la VISA: consumos, cuotas y deuda
│   │   ├── presupuesto.py         # ciclo del presupuesto, umbrales y mensaje de Telegram
│   │   └── db.py                  # acceso a Postgres (psycopg2 o psycopg 3)
│   └── sql/cargar_movimientos.sql # silver → gold, set-based e idempotente
├── postgres/
│   ├── init/01-init.sh            # crea la BD "gastos" y su usuario (primer arranque)
│   └── schema.sql                 # tablas, categorías y vistas (idempotente: se puede volver a aplicar)
├── scripts/gmail_auth.py          # genera secrets/gmail_token.json (una vez, en tu PC)
├── scripts/consultar.py           # preguntas en lenguaje natural sobre tus gastos (LLM local)
├── app/                           # app web (Streamlit): notas, ingresos manuales, balance y chat
│   └── asistente.py               # pregunta → SQL de solo lectura → respuesta (lo usan el chat y la terminal)
├── secrets/                       # aquí van client_secret.json y gmail_token.json (no se versionan)
└── tests/                         # pytest: parser con tus .eml, validación y carga en Postgres
```

## Modelo de datos (a partir de los correos de ejemplo)

| Concepto | Yape (yapeo enviado) | BCP (consumo débito) | Dónde queda |
|---|---|---|---|
| Monto / moneda | `S/ 26.00` | `S/ 2.95` | `movimiento.monto`, `moneda` |
| Fecha y hora | `15 octubre 2026 - 12:29 p. m.` | `16 de octubre de 2026 - 11:33 AM` | `movimiento.fecha_operacion` (timestamptz, Lima) |
| N.º de operación | `87654321` | `654321` | `movimiento.numero_operacion` |
| Tipo | yapeo enviado | consumo con tarjeta | `tipo_operacion` → `direccion` cargo/abono |
| Medio de pago (tuyo) | Yape, cel. `XXXXXXXXX321` | Tarjeta Débito BCP `************1234` | `medio_pago` (entidad, tipo, últimos dígitos) |
| Contraparte | persona `Maria Per*`, cel. `…654` | comercio `MOVISTAR APP MOVIL` | `contraparte` (tipo, nombre, identificador) |

Decisiones que salieron del análisis:

- **El HTML se convierte en filas "etiqueta | valor"** (unos 300-400 caracteres frente a los 25 KB del .eml). Se prefiere
  sobre el text/plain de Yape porque ahí la tabla queda en una sola línea y los campos se confunden.
- **Nombres normalizados.** BCP escribe "MOVISTAR APP MOVIL." con punto en la frase y sin punto en la tabla. Sin
  normalizar, el mismo comercio terminaría como dos contrapartes distintas.
- **Se ignoran las imágenes.** La cabecera de BCP se llama `CompraCanceladaTD/header.png` aunque el correo sea un
  consumo, y no debe influir en la clasificación.
- **Se limpian los caracteres invisibles (U+200B)** que BCP mete en teléfonos, y se corta el pie legal.
- **La entidad sale del dominio del remitente** (`yape.pe` → Yape, `notificacionesbcp.com.pe` → BCP), no del LLM.
  Así no aparecen variantes como "Banco de Crédito BCP" y "BCP" para el mismo banco.
- **Solo se guardan los últimos dígitos** de tarjetas y celulares.
- **La hora se pide a Gemini sin zona horaria y la zona se asigna en Python** (America/Lima). En los dos correos la
  hora coincide con el header `Date` (UTC-5).
- **Anti-alucinación:** el monto, el número de operación y los últimos dígitos tienen que aparecer literalmente en
  el correo. Si algo no cuadra, el movimiento se carga igual pero con `requiere_revision = true` y el detalle en
  `alertas`.
- **La moneda la decide el símbolo que acompaña al monto** (`S/`, `US$`, `$`, `USD`, "dólares"), no Gemini.
  Si Gemini dice PEN y el correo dice `US$ 15.99`, se guarda USD y queda una alerta.
- **Cargo / abono.** Los extornos (devoluciones o compras anuladas) restan del gasto. Los yapeos recibidos y los
  abonos quedan como ingresos.
- **Deduplicación doble:** por id de Gmail, y por (medio de pago, número de operación) si la misma operación llega
  en dos correos.

### Dólares

BCP puede notificar consumos en US$ (típico con tarjeta de crédito o compras en el exterior). Cada movimiento guarda:

| Columna | Qué es |
|---|---|
| `monto`, `moneda` | El monto en la moneda de la operación (p. ej. 15.99 USD). Nunca se convierte. |
| `monto_cargado`, `moneda_cargo`, `tipo_cambio_correo` | Solo si el correo muestra la conversión (p. ej. "cargado S/ 60.12"). |

`v_movimientos.monto_pen` es lo que te costó en soles:
1. Si la operación es en soles, el `monto` tal cual.
2. Si el correo muestra el cargo en soles, ese monto: es lo que realmente te cobraron.
3. Si no, `monto × tipo de cambio del BCRP` del día de la operación. Fines de semana y feriados no hay publicación,
   así que se usa el último valor de los 7 días previos.

`fuente_tipo_cambio` dice cuál de los tres se usó. `v_gastos_mensuales` suma en soles (`gasto_neto_pen`), muestra
aparte cuánto fue originalmente en dólares (`gasto_usd`) y avisa en `sin_tipo_cambio` si hay dólares todavía sin
convertir, porque en ese caso el total está incompleto.

La serie por defecto es la **PD04640PD** (TC Sistema bancario SBS, venta), configurable en `TC_SERIE_BCRP`. Si vas a
hacer la carga histórica de correos, carga también el tipo de cambio: *Trigger* de `tipo_cambio_bcrp` con
`{"dias_atras": 400}`.

> El pago de la tarjeta de crédito no se registra como gasto aparte (sería contar dos veces). Si algún día llegan esos
> correos, quedan como `pago_servicio`: cámbiales la categoría o exclúyelos de los reportes.

### Categorías

`categoria final = movimiento.categoria_manual > contraparte.categoria > sugerencia de Gemini`

Puedes fijar la categoría de una contraparte y se aplica a todos sus movimientos, incluso los ya cargados:

```sql
UPDATE contraparte SET categoria = 'alimentacion', alias = 'Almuerzos Maria'
WHERE nombre = 'MARIA PER*';
```

## Puesta en marcha

### 1. Gmail (OAuth, una sola vez)

1. En [Google Cloud Console](https://console.cloud.google.com/), crea un proyecto y habilita **Gmail API**.
2. En *Google Auth Platform → Branding / Audience*, configura la app como **Externa**, agrégate como test user y
   después pulsa **Publish app**. Para uso personal no necesitas verificarla: solo verás el aviso de "app no
   verificada" al autorizar.
   ⚠️ Si la dejas en modo *Testing*, Google invalida el refresh token cada 7 días y el DAG empieza a fallar.
3. En *Clients → Create client*, elige **Desktop app** y descarga el JSON como `secrets/client_secret.json`.
4. En tu PC (necesitas navegador):
   ```bash
   pip install google-auth-oauthlib
   python scripts/gmail_auth.py secrets/client_secret.json secrets/gmail_token.json
   ```

### 2. Ollama (LLM local)

Por defecto Ollama solo escucha en `127.0.0.1` y los contenedores no lo alcanzan. Hazlo escuchar en todas las
interfaces:

```bash
sudo systemctl edit ollama
# agrega:
#   [Service]
#   Environment="OLLAMA_HOST=0.0.0.0:11434"
sudo systemctl restart ollama
ollama pull qwen3:14b          # o qwen3:8b si tienes menos de ~10 GB de VRAM libre
```

Eso expone Ollama a tu red local. Si no quieres que otras máquinas lo usen, bloquea el puerto 11434 en el firewall
permitiendo solo las redes de Docker. El orden importa, porque ufw aplica la primera regla que coincide:
`sudo ufw allow from 172.16.0.0/12 to any port 11434` y después `sudo ufw deny 11434`.

El modelo tiene que caber completo en la GPU. Si `ollama ps` muestra una parte en CPU, la extracción tarda minutos
por correo y ocupa mucha RAM. Cierra los juegos o apps que usen la GPU, o usa un modelo más chico en `OLLAMA_MODEL`.
Para volver a Gemini, pon `LLM_PROVIDER=gemini` en el `.env`.

### 3. Configurar y levantar

```bash
cp .env.example .env      # completa contraseñas, GEMINI_API_KEY, AIRFLOW_FERNET_KEY, AIRFLOW_JWT_SECRET y AIRFLOW_API_SECRET_KEY
docker compose up -d --build
```

- La UI de Airflow queda en http://localhost:8080, con el usuario y contraseña de `AIRFLOW_ADMIN_*`.
- Los DAGs `control_gastos` y `tipo_cambio_bcrp` aparecen **pausados**. Actívalos con el toggle.
- **Carga histórica:** usa *Trigger* → *Single run* con la configuración `{"dias_atras": 365, "max_correos": 2000}`. Puedes
  repetirla sin riesgo: los correos ya ingeridos se saltan y no se vuelve a llamar a Gemini por ellos.

La Connection `gastos_db` y las Variables (`gemini_api_key`, `gemini_model`, `gmail_query`…) se definen por variables
de entorno en `docker-compose.yml`. Por eso no aparecen en la UI: para cambiarlas, edita el `.env` y ejecuta
`docker compose up -d`. Airflow oculta en los logs las Variables con nombres como `*api_key*`.

> El esquema de la BD de gastos se crea solo en el primer arranque (volumen vacío). Si ya lo habías levantado con la
> versión anterior, reaplícalo para agregar las columnas de dólares (es idempotente):
> `docker compose exec postgres psql -U postgres -d gastos -c "SET ROLE gastos_app;" -f /schema/gastos.sql`

### 4. Agregar más bancos

Agrega los remitentes a `GMAIL_QUERY` en el `.env`. Si quieres que la entidad salga normalizada, agrega también el
dominio a `ENTIDAD_POR_DOMINIO` en `dags/gastos_lib/extraccion.py`. Para formatos nuevos no hace falta tocar nada
más: Gemini los interpreta. Si un banco tiene un formato raro, agrega un ejemplo al prompt (`SISTEMA`).

## Estados de `correo_raw`

`pendiente` → `extraido` → `cargado` · o `descartado` (no era un movimiento: promos, OTP…) · `duplicado` · `error` (se reintenta hasta 3 veces)

```sql
-- Qué descartó Gemini (para detectar gastos que se le escaparon)
SELECT fecha_correo, asunto, ultimo_error FROM correo_raw WHERE estado = 'descartado' ORDER BY fecha_correo DESC;

-- Reprocesar un correo (p. ej. después de mejorar el prompt)
DELETE FROM movimiento WHERE message_id = '...';
UPDATE correo_raw SET estado = 'pendiente', intentos = 0 WHERE message_id = '...';

-- Movimientos a revisar
SELECT fecha_local, monto, contraparte, alertas FROM v_movimientos WHERE requiere_revision;

-- Gasto del mes por categoría
SELECT categoria, gasto_neto_pen, gasto_usd, sin_tipo_cambio FROM v_gastos_mensuales
WHERE mes = date_trunc('month', now() AT TIME ZONE 'America/Lima')::date ORDER BY gasto_neto_pen DESC;

-- Consumos en dólares y cómo se convirtieron
SELECT fecha_local, contraparte, monto, moneda, monto_pen, tipo_cambio, fuente_tipo_cambio
FROM v_movimientos WHERE moneda = 'USD' ORDER BY fecha_local DESC;
```

Postgres escucha en `127.0.0.1:5432` (BD `gastos`), así que puedes conectar DBeaver, Power BI o Metabase directamente.

## App: notas, ingresos y balance

`docker compose up -d` también levanta la app en http://localhost:8501 (solo accesible desde tu PC):

- **Movimientos:** filtra por mes, categoría o texto. Puedes editar la **nota** (contexto que el correo no trae),
  la **categoría**, marcar **Excluir** (transferencias entre tus cuentas, pagos de tarjeta: no son gasto real) y
  desmarcar **Revisar** cuando hayas verificado un movimiento con alertas. Pulsa *Guardar cambios*.
- **Registrar:** ingresos y gastos que no llegan por correo (sueldo, efectivo). Si un depósito ya llegó por correo,
  no lo registres otra vez: agrégale una nota.
- **Balance:** arriba, **Hoy**: el saldo de cada cuenta BCP, la deuda VISA y el neto a la fecha
  (`v_saldo_hoy_cuentas` y `v_saldo_hoy`: el saldo real del último estado de cuenta + lo que se movió desde
  entonces, con las transferencias entre tus cuentas en las dos; en la tarjeta, si
  hiciste un "Pago total", solo los consumos desde el día anterior). Debajo, ingresos, gastos y balance del mes,
  saldo y deuda reales al cierre de cada mes, cuotas por pagar, evolución mensual y gasto por categoría. Con *Contar los gastos* eliges cuándo cuenta lo pagado con tarjeta de crédito:
  - **Cuando compras** (devengado, por defecto): la compra cuenta entera el día que la haces, aunque sea en cuotas.
    Lo que queda por pagar aparece como deuda (*Deuda VISA* = facturado + capital de cuotas por facturar).
  - **Cuando pagas** (flujo de caja): solo lo que entra y sale de tus cuentas. Los consumos con tarjeta no cuentan
    y el pago de la tarjeta sí.
- **Chat:** conversa con el LLM local sobre tus datos (ver la sección siguiente). Cada respuesta tiene un
  desplegable *Ver consulta y datos* con el SQL que generó y las filas que usó.

Las notas y exclusiones se guardan en `movimiento` (`nota`, `excluir_balance`, `categoria_manual`) y el pipeline
no las pisa. Los registros manuales tienen `origen = 'manual'`. Si la BD ya existía, aplica la migración (es
idempotente): `docker compose exec postgres psql -U postgres -d gastos -c "SET ROLE gastos_app;" -f /schema/gastos.sql`

## Estados de cuenta (PDF)

El DAG `estados_cuenta` (diario, 07:00) lee los PDF de "Movimientos de tu Cuenta de Ahorros" de BCP: los
desbloquea con `CLAVE_PDF` del `.env`, los valida (saldo anterior − cargos + abonos = saldo final) y concilia cada
fila con lo que ya llegó por correo o registraste a mano. Lo que falta se crea con `origen = 'estado_cuenta'`:
yapeos sin notificación, sueldo, consumos con débito, etc. Las reglas de `gastos_lib/estado_cuenta.py`
(`clasificar`) ponen tipo y categoría; el LLM local solo categoriza los comercios.

- Cada fila queda en `estado_cuenta_fila`, enlazada al movimiento (`conciliado` = ya existía).
- Tolerancias de la conciliación: fecha ±2 días; comisión de hasta S/ 5 en transferencias y pagos a otros bancos
  desde S/ 50; lo manual, ±S/ 1 (o 0.5 %) y ±5 días.
- En *Registrar → Saldo inicial* la app muestra el saldo real de cada mes según los estados de cuenta.

También lee el "Estado de Cuenta de tu Tarjeta VISA" (`gastos_lib/estado_tarjeta.py`), validado por moneda
(saldo anterior + cargos − pagos = total facturado):

- Consumos sin notificación y devoluciones → movimientos; intereses, seguro de desgravamen y comisiones → `comision`.
- Cuotas del mes: el interés siempre cuenta; el capital, solo si la compra original no está registrada.
- Lo que queda de las compras en cuotas: el capital por facturar ("Compras Cuotas" en *¿Cómo está compuesta su
  deuda?*) va a `estado_cuenta.deuda_cuotas` y suma a la deuda en `v_saldo_mensual`. El detalle de cada plan
  (cuota n de N) va a `estado_cuenta_cuota` y el plan del banco de los próximos 6 meses, a
  `estado_cuenta_proyeccion`. Las vistas `v_cuotas_por_pagar` y `v_cuotas_proximos_meses` los muestran por cierre.
- Los pagos a la tarjeta no se registran: ya salen de la cuenta como `pago_tarjeta_propia`.
- Concilia contra cualquier tarjeta de crédito BCP: al renovarla, las notificaciones pueden seguir con el número
  anterior.

## Alerta de presupuesto (Telegram)

El DAG `alerta_presupuesto` (cada hora) te escribe por Telegram cuando el gasto del **ciclo** llega al 75 %, 90 % y
100 % de `PRESUPUESTO_MENSUAL` (6,000 por defecto). Cada umbral se avisa una sola vez por ciclo (tabla
`alerta_presupuesto`).

- **Ciclo:** empieza cuando pagas la tarjeta completa (el correo de BCP dice "Pago total"; un pago parcial no lo
  reinicia) y termina el siguiente día 25, cuando el sueldo paga la tarjeta. Si llegas al 25 sin un pago total nuevo,
  el ciclo se renueva ese día. Sin ningún pago total registrado, arranca en el último día 25.
- **Qué cuenta:** solo el gasto **variable**, como en el Balance "cuando compras", sin la categoría **Boda** (se
  paga de otra cuenta) ni las obligaciones fijas: cuota de la VISA, Diners, BANBIF, alquiler, plan de salud,
  psicólogo, luz, agua, internet, seguros y suscripciones. La lista (`FIJOS` en `dags/gastos_lib/presupuesto.py`) se compara con el nombre de la contraparte y la
  descripción; para sumar otra obligación, agrega su nombre ahí.
- **Uber:** tiene su propio límite por ciclo, `PRESUPUESTO_UBER` (1,000 por defecto), con los mismos umbrales y
  avisos aparte. Lo de Uber cuenta también dentro del gasto variable.
- **Gastos hormiga:** cada gasto variable de hasta S/ 30 (`HORMIGA_MAXIMO`), sin Uber, con su propio límite por
  ciclo, `PRESUPUESTO_HORMIGA` (1,000 por defecto). También cuentan dentro del gasto variable.
- **Sueldo:** llega el 20, o el viernes anterior si cae en fin de semana. Cada aviso dice cuándo es el próximo y
  cuántos días faltan para pagar la tarjeta; con eso calcula cuánto puedes gastar al día.
- Las constantes (días 20 y 25, umbrales, categorías excluidas) están en `dags/gastos_lib/presupuesto.py`.

Configuración:

1. En Telegram, habla con `@BotFather`, crea un bot con `/newbot` y copia el token.
2. Escríbele cualquier mensaje a tu bot y abre `https://api.telegram.org/bot<TOKEN>/getUpdates`: tu chat id está en
   `message.chat.id`.
3. Pon el token en `TELEGRAM_CRED` y el chat id en `TELEGRAM_CHAT_ID` del `.env`, ejecuta `docker compose up -d` y
   activa el DAG en Airflow.

Sin token ni chat id la tarea falla a propósito (no finge que avisa). Los mensajes con tus montos pasan por los
servidores de Telegram. Para volver a probar el aviso de un ciclo: `DELETE FROM alerta_presupuesto;` y lanza el DAG.

## Consultar tus gastos con el LLM

La página **Chat** de la app y `scripts/consultar.py` (terminal) usan la misma lógica (`app/asistente.py`):
traducen tu pregunta a SQL con el modelo de Ollama, la ejecutan y te responden en español. Necesitan Ollama
encendido; desde la terminal, además, los contenedores levantados.

```bash
uv run scripts/consultar.py                                    # modo conversación (admite "¿y el mes pasado?")
uv run scripts/consultar.py "¿cuánto gasté en comida este mes?"
uv run scripts/consultar.py --sql "top 5 comercios de octubre"  # muestra el SQL generado
```

- Solo consulta las vistas `v_movimientos`, `v_gastos_mensuales`, `v_balance_mensual`, `v_saldo_mensual`,
  `v_cuotas_por_pagar`, `v_cuotas_proximos_meses` y `v_saldo_hoy`, en una transacción **de solo lectura** con un
  límite de 15 s: aunque el modelo genere un `DELETE`, Postgres lo rechaza.
- Si el SQL falla, le devuelve el error al modelo para que lo corrija (hasta 2 veces).
- Usa `--sql` cuando una respuesta te parezca rara: los errores típicos son filtros de fecha o de categoría mal
  interpretados, no cálculos.

## Tests

```bash
pip install -r requirements.txt pytest psycopg2-binary
pytest tests                                   # parser + validación
GASTOS_TEST_DSN=postgresql://gastos_app:...@localhost:5432/gastos_test pytest tests   # + carga en Postgres
```

Los tests de parseo leen correos reales desde `tests/fixtures/` (`yape_yapeo_enviado.eml` y `bcp_consumo_debito.eml`,
descargados de Gmail como *Mostrar original → Descargar*). Esos archivos están en `.gitignore` y no vienen en el repo:
sin ellos, esos tests se saltan. Los datos de ejemplo del repo (nombres, dígitos, números de operación) son ficticios.

## Notas

- **Costo y cuota:** cada correo son unos 2.500 tokens (prompt con ejemplos + correo). El DAG procesa uno cada
  `GEMINI_PAUSA_SEG` segundos. Si Gemini responde 429, deja el resto pendiente para la siguiente corrida.
- **Privacidad:** el texto de tus notificaciones viaja a la API de Gemini. En el plan gratuito, Google puede usar
  esos datos para mejorar sus productos. Si te importa, activa la facturación en el proyecto.
- **Modelo:** `gemini-flash-latest` es un alias que apunta al Flash vigente. Si prefieres resultados estables
  entre versiones, fija un modelo concreto en `GEMINI_MODEL`.
- **Si algo falla:** las corridas de `control_gastos` terminan con una tarea final, `verificar`, que las deja en rojo
  si falló Gmail, el LLM o la carga (las tareas intermedias corren igual para no perder lo ya descargado). La app
  muestra un aviso en la barra lateral si pasan más de 2 días sin correos nuevos.
- **Token de Gmail vencido** (`invalid_grant: Token has been expired or revoked`): casi siempre es la app de Google
  en modo *Testing*, que invalida el token cada 7 días. Publícala (*Audience → Publish app*) y vuelve a ejecutar
  `scripts/gmail_auth.py`.
- **Tras reiniciar el equipo:** el proyecto vive en una carpeta cifrada que se monta al iniciar sesión. Si Docker
  arranca antes, Postgres no encuentra `schema.sql` y queda detenido; ejecuta `docker compose up -d`.
- **BCRP:** su sitio está detrás de un firewall anti-bot y a veces responde con una página HTML en vez del JSON; el
  DAG `tipo_cambio_bcrp` reintenta 3 veces cada 15 minutos.

## Licencia

[MIT](LICENSE).
