"""Extracción estructurada con un LLM (Ollama local o Gemini) + normalización y validación determinística.

Flujo por correo:
    texto limpio ──► LLM (JSON validado por `Extraccion`) ──► normalizar() ──► dict plano
El dict plano es lo que se guarda en correo_raw.extraccion y lo que lee
sql/cargar_movimientos.sql.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

TZ_LOCAL = ZoneInfo("America/Lima")


# --------------------------------------------------------------------------- enums
class TipoOperacion(str, Enum):
    consumo_tarjeta = "consumo_tarjeta"            # compra presencial u online con TD/TC
    yapeo_plin_enviado = "yapeo_plin_enviado"
    transferencia_enviada = "transferencia_enviada"
    pago_servicio = "pago_servicio"                # luz, agua, telefonía, tarjeta, etc.
    retiro_efectivo = "retiro_efectivo"
    debito_automatico = "debito_automatico"
    comision = "comision"                          # comisiones, mantenimiento, ITF, intereses
    yapeo_plin_recibido = "yapeo_plin_recibido"
    transferencia_recibida = "transferencia_recibida"
    abono = "abono"                                # sueldo, depósito
    extorno = "extorno"                            # devolución / compra anulada
    pago_tarjeta_propia = "pago_tarjeta_propia"    # pago a una tarjeta del usuario: sus consumos ya se registran
    transferencia_propia = "transferencia_propia"  # entre cuentas del usuario, ahorro (wardadito), recarga de Yape
    otro = "otro"


ABONOS = {
    TipoOperacion.yapeo_plin_recibido,
    TipoOperacion.transferencia_recibida,
    TipoOperacion.abono,
    TipoOperacion.extorno,
}

# Dinero que solo cambia de lugar entre cuentas del usuario: no es gasto ni ingreso (excluir_balance).
PROPIAS = {TipoOperacion.pago_tarjeta_propia, TipoOperacion.transferencia_propia}

# Por el asunto se reconocen con certeza; manda sobre el LLM, que a veces toma el pago de la tarjeta por un
# abono (el correo dice "Pagado a ... VISA"). Asuntos de BCP y Yape.
PROPIAS_POR_ASUNTO = [
    (re.compile(r"pago de tarjeta de cr[eé]dito propia", re.IGNORECASE), TipoOperacion.pago_tarjeta_propia),
    (re.compile(r"transferencia entre mis cuentas", re.IGNORECASE), TipoOperacion.transferencia_propia),
    (re.compile(r"wardadito", re.IGNORECASE), TipoOperacion.transferencia_propia),
    (re.compile(r"recarga en yape", re.IGNORECASE), TipoOperacion.transferencia_propia),
]
# Los correos del wardadito (ahorro dentro de BCP) hablan desde el wardadito: el aporte sale de la cuenta y el retiro
# entra a ella, diga lo que diga el LLM.
WARDADITO = re.compile(r"wardadito", re.IGNORECASE)
RETIRO = re.compile(r"retiro", re.IGNORECASE)
# Tampoco cuentan, pero conservan su tipo: el pase a cuotas refinancia una compra que ya está registrada.
EXCLUIR_POR_ASUNTO = re.compile(r"pase a cuotas", re.IGNORECASE)

# Bancos donde el usuario paga un préstamo con la operación "Pago de tarjeta a otro banco" de BCP. Esos pagos
# son las cuotas: siguen contando como gasto (no llegan los consumos de ese banco), en la categoría prestamos.
BANCOS_PRESTAMO = {"BANBIF"}
PAGO_OTRO_BANCO = re.compile(r"tarjeta de cr[eé]dito de otros bancos", re.IGNORECASE)
BANCO_DESTINO = re.compile(r"banco destino\s*\|\s*([^\n|]+)", re.IGNORECASE)


class TipoMedioPago(str, Enum):
    tarjeta_debito = "tarjeta_debito"
    tarjeta_credito = "tarjeta_credito"
    billetera_digital = "billetera_digital"        # Yape, Plin, Tunki...
    cuenta_bancaria = "cuenta_bancaria"
    otro = "otro"


class TipoContraparte(str, Enum):
    comercio = "comercio"
    persona = "persona"
    otro = "otro"


class Moneda(str, Enum):
    PEN = "PEN"
    USD = "USD"


# Debe coincidir con los INSERT de la tabla `categoria` en postgres/schema.sql
# (tests/test_extraccion.py lo verifica).
class Categoria(str, Enum):
    alimentacion = "alimentacion"
    supermercado = "supermercado"
    transporte = "transporte"
    combustible = "combustible"
    telefonia_internet = "telefonia_internet"
    servicios_hogar = "servicios_hogar"
    vivienda = "vivienda"
    salud = "salud"
    educacion = "educacion"
    entretenimiento = "entretenimiento"
    suscripciones = "suscripciones"
    compras = "compras"
    ropa = "ropa"
    viajes = "viajes"
    mascotas = "mascotas"
    transferencias = "transferencias"
    comisiones_impuestos = "comisiones_impuestos"
    prestamos = "prestamos"
    ingresos = "ingresos"
    otros = "otros"


# Categorías que solo se ponen a mano (están en la tabla categoria pero no se le ofrecen al LLM: no puede saberlas)
CATEGORIAS_SOLO_MANUALES = {"boda"}


# ------------------------------------------------------------ esquema para el LLM
# Sin valores por defecto a propósito: el SDK de Gemini no admite `default` en
# response_schema. `X | None` = campo obligatorio que puede venir null.
# Ollama recibe el mismo esquema como JSON Schema (`format`).
class MedioPago(BaseModel):
    tipo: TipoMedioPago
    entidad: str | None = Field(description="Banco o app: BCP, Yape, Interbank, BBVA, Plin...")
    ultimos_digitos: str | None = Field(
        description="Solo los dígitos visibles al final de la tarjeta, cuenta o celular del USUARIO "
        "(máx. 4). Ej: '************1234' -> '1234', 'XXXXXXXXX321' -> '321'."
    )


class Contraparte(BaseModel):
    tipo: TipoContraparte
    nombre: str | None = Field(
        description="Comercio o persona tal como aparece. Conserva los '*' de los nombres enmascarados."
    )
    identificador: str | None = Field(
        description="Dígitos visibles del celular o cuenta de la contraparte, si aparecen. Ej: 'XXXXXXXXX654' -> '654'."
    )


class Extraccion(BaseModel):
    es_movimiento: bool = Field(description="true solo si el correo confirma un movimiento de dinero ya realizado")
    motivo_descarte: str | None = Field(description="Si es_movimiento=false, por qué")
    tipo_operacion: TipoOperacion | None
    monto: float | None = Field(description="Número positivo sin símbolo ni separador de miles. Ej: 1250.90")
    moneda: Moneda | None = Field(description="Moneda en la que se expresa `monto`")
    monto_cargado: float | None = Field(
        description="Solo si el correo muestra el monto CONVERTIDO a otra moneda (p. ej. consumo en US$ "
        "cargado a una cuenta en soles). Si no aparece, null."
    )
    moneda_cargo: Moneda | None = Field(description="Moneda de monto_cargado, o null")
    tipo_cambio: float | None = Field(description="Tipo de cambio que muestra el correo, o null")
    fecha_hora_operacion: str | None = Field(
        description="Fecha y hora LOCAL de la operación en formato YYYY-MM-DDTHH:MM (24 h, sin zona)"
    )
    numero_operacion: str | None
    medio_pago: MedioPago | None
    contraparte: Contraparte | None
    categoria: Categoria | None
    descripcion: str | None = Field(description="Resumen de máx. 10 palabras")


# -------------------------------------------------------------------- prompt
SISTEMA = f"""Eres un extractor de datos de notificaciones bancarias y de billeteras digitales de Perú.
Lee el correo y devuelve SOLO el JSON del esquema.

Qué es un movimiento (es_movimiento=true): consumo con tarjeta, yapeo/plin enviado o recibido,
transferencia, pago de servicio, retiro, débito automático, comisión, abono, extorno/devolución.
NO es movimiento: publicidad, promociones, códigos OTP/token, cambios de clave, avisos de seguridad,
estados de cuenta, operaciones rechazadas o no procesadas. En ese caso es_movimiento=false,
el resto de campos null y explica en motivo_descarte.

Reglas:
- El medio_pago es del USUARIO (quien recibe el correo). La contraparte es el comercio o la persona
  del otro lado. En Yape: "Yapero"/"Tu número de celular" = usuario; "Beneficiario" = contraparte.
  En BCP: "Empresa" = comercio.
- monto y moneda: el total de la operación en la moneda en que se hizo. "S/" o "soles" = PEN;
  "US$", "USD", "$" o "dólares" = USD. BCP puede notificar consumos en dólares: respeta el símbolo,
  nunca asumas soles si el correo dice US$.
- monto_cargado / moneda_cargo / tipo_cambio: SOLO si el correo muestra además la conversión
  (p. ej. "Monto cargado S/ 37.60" o "Tipo de cambio 3.76"). Si no hay conversión, los tres null.
- fecha_hora_operacion: convierte a YYYY-MM-DDTHH:MM en 24 h. "12:29 p. m." = 12:29, "08:05 p. m." = 20:05,
  "12:10 a. m." = 00:10. Si no hay fecha de operación usa la del correo.
- Nunca inventes datos: si un campo no está en el correo, null. Nunca escribas números de tarjeta completos.
- categoria: según el comercio o el contexto. Yapeos/transferencias a personas sin más contexto: "transferencias".
  Recargas o planes de telefonía (Movistar, Claro, Entel, Bitel): "telefonia_internet". Abonos: "ingresos".
- tipo_operacion "extorno" para devoluciones o compras anuladas/canceladas (dinero que vuelve al usuario).
- tipo_operacion "pago_tarjeta_propia" cuando el usuario paga SU tarjeta de crédito desde su cuenta
  ("Pago de tarjeta propia", "Pagado a VISA ..."): sale dinero de su cuenta, nunca es un abono.
- tipo_operacion "transferencia_propia" para transferencias entre cuentas del mismo usuario, aportes o retiros
  de su ahorro (wardadito) y recargas de Yape desde su banco.

Ejemplo 1 (Yape):
Remitente: notificaciones@yape.pe
¡Acabas de yapear exitosamente! | Monto de yapeo | S/ | 26.00 | Yapero | Ana Pér* | Tu número de celular | XXXXXXXXX111
Fecha y Hora de la operación | 3 marzo 2026 - 08:05 p. m. | Celular del Beneficiario | XXXXXXXXX222
Nombre del Beneficiario | Luis Gar* | Nº de operación | 12345678
-> {{"es_movimiento": true, "motivo_descarte": null, "tipo_operacion": "yapeo_plin_enviado", "monto": 26.0,
"moneda": "PEN", "monto_cargado": null, "moneda_cargo": null, "tipo_cambio": null,
"fecha_hora_operacion": "2026-03-03T20:05", "numero_operacion": "12345678",
"medio_pago": {{"tipo": "billetera_digital", "entidad": "Yape", "ultimos_digitos": "111"}},
"contraparte": {{"tipo": "persona", "nombre": "Luis Gar*", "identificador": "222"}},
"categoria": "transferencias", "descripcion": "Yapeo a Luis Gar*"}}

Ejemplo 2 (BCP):
Remitente: notificaciones@notificacionesbcp.com.pe
Realizaste un consumo de S/ 45.90 con tu Tarjeta de Débito BCP en TAMBO SAN ISIDRO. | Total del consumo | S/ 45.90
Operación realizada | Consumo Tarjeta de Débito | Fecha y hora | 7 de marzo de 2026 - 09:15 AM
Número de Tarjeta de Débito | ************4321 | Empresa | TAMBO SAN ISIDRO | Número de operación | 998877
-> {{"es_movimiento": true, "motivo_descarte": null, "tipo_operacion": "consumo_tarjeta", "monto": 45.9,
"moneda": "PEN", "monto_cargado": null, "moneda_cargo": null, "tipo_cambio": null,
"fecha_hora_operacion": "2026-03-07T09:15", "numero_operacion": "998877",
"medio_pago": {{"tipo": "tarjeta_debito", "entidad": "BCP", "ultimos_digitos": "4321"}},
"contraparte": {{"tipo": "comercio", "nombre": "TAMBO SAN ISIDRO", "identificador": null}},
"categoria": "alimentacion", "descripcion": "Compra en Tambo"}}

Ejemplo 3 (BCP, consumo en dólares):
Remitente: notificaciones@notificacionesbcp.com.pe
Realizaste un consumo de US$ 15.99 con tu Tarjeta de Crédito BCP en NETFLIX.COM. | Total del consumo | US$ 15.99
Fecha y hora | 9 de marzo de 2026 - 10:02 PM | Número de Tarjeta de Crédito | ************5555 | Empresa | NETFLIX.COM
-> {{"es_movimiento": true, "motivo_descarte": null, "tipo_operacion": "consumo_tarjeta", "monto": 15.99,
"moneda": "USD", "monto_cargado": null, "moneda_cargo": null, "tipo_cambio": null,
"fecha_hora_operacion": "2026-03-09T22:02", "numero_operacion": null,
"medio_pago": {{"tipo": "tarjeta_credito", "entidad": "BCP", "ultimos_digitos": "5555"}},
"contraparte": {{"tipo": "comercio", "nombre": "NETFLIX.COM", "identificador": null}},
"categoria": "suscripciones", "descripcion": "Suscripción Netflix"}}

Categorías válidas: {", ".join(c.value for c in Categoria)}.
"""


def armar_mensaje(remitente: str, asunto: str, fecha_correo: datetime | None, texto: str) -> str:
    fecha = fecha_correo.astimezone(TZ_LOCAL).strftime("%Y-%m-%d %H:%M") if fecha_correo else "desconocida"
    return f"Remitente: {remitente}\nAsunto: {asunto}\nFecha del correo (hora Lima): {fecha}\n\n{texto}"


def llamar_gemini(client, modelo: str, mensaje: str) -> str:
    """Devuelve el texto JSON de Gemini. `client` es un google.genai.Client."""
    from google.genai import types

    resp = client.models.generate_content(
        model=modelo,
        contents=mensaje,
        config=types.GenerateContentConfig(
            system_instruction=SISTEMA,
            temperature=0,
            response_mime_type="application/json",
            response_schema=Extraccion,
        ),
    )
    if not resp.text:
        motivo = resp.candidates[0].finish_reason if resp.candidates else resp.prompt_feedback
        raise ValueError(f"Gemini no devolvió texto (motivo: {motivo})")
    return resp.text


def gemini_json(client, modelo: str, sistema: str, mensaje: str, esquema: dict) -> str:
    """Como `ollama_json` pero con Gemini: salida JSON validada por `esquema` (JSON Schema)."""
    from google.genai import types

    resp = client.models.generate_content(
        model=modelo,
        contents=mensaje,
        config=types.GenerateContentConfig(
            system_instruction=sistema,
            temperature=0,
            response_mime_type="application/json",
            response_json_schema=esquema,
        ),
    )
    if not resp.text:
        motivo = resp.candidates[0].finish_reason if resp.candidates else resp.prompt_feedback
        raise ValueError(f"Gemini no devolvió texto (motivo: {motivo})")
    return resp.text


def llamar_ollama(url: str, modelo: str, mensaje: str, timeout: float = 300) -> str:
    """Devuelve el texto JSON de un modelo local servido por Ollama (structured outputs)."""
    return ollama_json(url, modelo, SISTEMA, mensaje, Extraccion.model_json_schema(), timeout)


def ollama_json(url: str, modelo: str, sistema: str, mensaje: str, esquema: dict, timeout: float = 300) -> str:
    """Llamada a Ollama con salida JSON validada por `esquema` (JSON Schema)."""
    import requests

    resp = requests.post(
        f"{url.rstrip('/')}/api/chat",
        json={
            "model": modelo,
            "messages": [
                {"role": "system", "content": sistema},
                {"role": "user", "content": mensaje},
            ],
            "format": esquema,
            "stream": False,
            "think": False,  # qwen3 y similares: sin razonamiento previo, responde directo
            "options": {"temperature": 0, "num_ctx": 8192},  # el prompt con ejemplos supera los 4k por defecto
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    texto = resp.json().get("message", {}).get("content")
    if not texto:
        raise ValueError(f"Ollama no devolvió texto: {resp.text[:500]}")
    return texto


# ------------------------------------------------------- normalización y validación
# El remitente es más confiable que el LLM para saber la entidad.
ENTIDAD_POR_DOMINIO = {
    "yape.pe": "Yape",
    "notificacionesbcp.com.pe": "BCP",
    "bcp.com.pe": "BCP",
    "viabcp.com": "BCP",
    "interbank.pe": "Interbank",
    "netinterbank.com.pe": "Interbank",
    "bbva.pe": "BBVA",
    "bbva.com": "BBVA",
    "scotiabank.com.pe": "Scotiabank",
    "plin.pe": "Plin",
}


def entidad_desde_remitente(remitente: str) -> str | None:
    dominio = remitente.rsplit("@", 1)[-1].lower()
    for d, entidad in ENTIDAD_POR_DOMINIO.items():
        if dominio == d or dominio.endswith("." + d):
            return entidad
    return None


def normalizar_nombre(nombre: str | None) -> str | None:
    if not nombre:
        return None
    n = unicodedata.normalize("NFC", nombre).upper()
    n = re.sub(r"\s+", " ", n).strip(" .,;:-")
    return n or None


def _solo_digitos(valor: str | None, n: int = 4) -> str:
    return re.sub(r"\D", "", valor or "")[-n:]


_NUM = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?")


def montos_en_texto(texto: str) -> set[Decimal]:
    return {Decimal(m.replace(",", "")) for m in _NUM.findall(texto)}


# Símbolo/código de moneda pegado a un monto, antes ("US$ 15.99", "S/ | 26.00") o después
# ("15.99 USD", "26 soles"). US$ va antes que $ para que gane la coincidencia más larga.
_MONEDA_PREFIJO = r"(?P<pre>US\$|U\$S|USD|PEN|S/\.?|\$)"
_MONEDA_SUFIJO = r"(?P<suf>USD|PEN|d[óo]lares|soles)\b"
_NUM_TXT = r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"
_PAR_PRE = re.compile(_MONEDA_PREFIJO + r"\s*(?:\|\s*)?" + _NUM_TXT, re.IGNORECASE)
_PAR_SUF = re.compile(_NUM_TXT + r"\s*" + _MONEDA_SUFIJO, re.IGNORECASE)


def _codigo_moneda(token: str) -> Moneda:
    t = token.upper().replace(" ", "")
    return Moneda.PEN if t.startswith("S/") or t in ("PEN", "SOLES") else Moneda.USD


def monedas_de_monto(texto: str, monto: Decimal) -> set[Moneda]:
    """Monedas con las que aparece escrito `monto` en el correo (vacío si no tiene símbolo)."""
    encontradas = set()
    for patron, grupo in ((_PAR_PRE, "pre"), (_PAR_SUF, "suf")):
        for m in patron.finditer(texto):
            if Decimal(m["num"].replace(",", "")) == monto:
                encontradas.add(_codigo_moneda(m[grupo]))
    return encontradas


def _decimal(valor, decimales: str = "0.01") -> Decimal | None:
    try:
        return Decimal(str(valor)).quantize(Decimal(decimales)) if valor is not None else None
    except InvalidOperation:
        return None


def normalizar(ext: Extraccion, *, remitente: str, fecha_correo: datetime | None, texto: str,
               asunto: str = "") -> dict:
    """Convierte la salida del LLM en el registro plano que se carga a la BD.

    Lanza ValueError si no es un movimiento utilizable (el correo se marca como descartado).
    Problemas no fatales van a `alertas` y el movimiento queda con requiere_revision=true.
    """
    if not ext.es_movimiento:
        raise ValueError(ext.motivo_descarte or "No es un movimiento")
    alertas: list[str] = []
    texto_digitos = re.sub(r"\D", "", texto)

    # monto
    try:
        monto = Decimal(str(ext.monto)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError):
        raise ValueError(f"Monto inválido: {ext.monto!r}")
    if monto <= 0:
        raise ValueError(f"Monto no positivo: {monto}")
    if monto not in montos_en_texto(texto):
        alertas.append(f"monto {monto} no aparece en el correo")

    # moneda: manda el símbolo que acompaña al monto en el correo, no el LLM
    moneda = ext.moneda
    en_texto = monedas_de_monto(texto, monto)
    if len(en_texto) == 1:
        (detectada,) = en_texto
        if moneda is not None and moneda != detectada:
            alertas.append(f"Gemini dijo {moneda.value} pero el correo muestra {detectada.value}; se usó {detectada.value}")
        moneda = detectada
    elif moneda is None:
        moneda = Moneda.PEN
        alertas.append("moneda no indicada; se asumió PEN")

    # conversión mostrada en el correo (p. ej. consumo en US$ cargado en soles)
    monto_cargado = _decimal(ext.monto_cargado)
    moneda_cargo = ext.moneda_cargo
    tipo_cambio = _decimal(ext.tipo_cambio, "0.0001")
    if monto_cargado is not None and monto_cargado > 0:
        if moneda_cargo is None:
            detectadas = monedas_de_monto(texto, monto_cargado)
            moneda_cargo = next(iter(detectadas)) if len(detectadas) == 1 else None
        if moneda_cargo is None or moneda_cargo == moneda:
            monto_cargado = moneda_cargo = None  # no es una conversión real
        elif monto_cargado not in montos_en_texto(texto):
            alertas.append(f"monto cargado {monto_cargado} no aparece en el correo; se descartó")
            monto_cargado = moneda_cargo = None
    else:
        monto_cargado = moneda_cargo = None
    if monto_cargado is not None:
        tc_implicito = monto_cargado / monto if moneda == Moneda.USD else monto / monto_cargado
        if tipo_cambio is None:
            tipo_cambio = tc_implicito.quantize(Decimal("0.0001"))
        elif abs(tc_implicito - tipo_cambio) / tipo_cambio > Decimal("0.02"):
            alertas.append(f"tipo de cambio {tipo_cambio} no cuadra con {monto} -> {monto_cargado}")
    else:
        tipo_cambio = None

    tipo = ext.tipo_operacion or TipoOperacion.otro
    if ext.tipo_operacion is None:
        alertas.append("tipo_operacion no identificado")
    # La dirección se decide con el tipo del LLM: en una transferencia propia indica si el dinero entra o sale
    # de la cuenta notificada. El pago de la tarjeta siempre sale de la cuenta.
    direccion = "abono" if tipo in ABONOS else "cargo"
    tipo = next((t for patron, t in PROPIAS_POR_ASUNTO if patron.search(asunto)), tipo)
    if tipo == TipoOperacion.pago_tarjeta_propia:
        direccion = "cargo"
    if WARDADITO.search(asunto):
        direccion = "abono" if RETIRO.search(asunto) else "cargo"
    excluir_balance = tipo in PROPIAS or bool(EXCLUIR_POR_ASUNTO.search(asunto))

    categoria = ext.categoria or Categoria.otros
    destino = BANCO_DESTINO.search(texto)
    if PAGO_OTRO_BANCO.search(asunto) and destino and destino[1].strip().upper() in BANCOS_PRESTAMO:
        categoria = Categoria.prestamos

    # fecha: el LLM da hora local sin zona; se le asigna America/Lima
    fecha = None
    if ext.fecha_hora_operacion:
        try:
            fecha = datetime.fromisoformat(ext.fecha_hora_operacion)
            if fecha.tzinfo is None:
                fecha = fecha.replace(tzinfo=TZ_LOCAL)
        except ValueError:
            alertas.append(f"fecha no interpretable: {ext.fecha_hora_operacion!r}")
    if fecha is None:
        if fecha_correo is None:
            raise ValueError("Sin fecha de operación ni fecha de correo")
        fecha = fecha_correo
        alertas.append("se usó la fecha del correo")
    elif fecha_correo is not None and abs(fecha - fecha_correo) > timedelta(days=2):
        alertas.append("fecha de operación muy distinta a la del correo")

    # número de operación: si no está en el texto, probablemente es inventado
    num_op = (ext.numero_operacion or "").strip() or None
    if num_op and re.sub(r"\D", "", num_op) not in texto_digitos:
        alertas.append(f"numero_operacion {num_op} no aparece en el correo; se descartó")
        num_op = None

    # medio de pago
    mp = ext.medio_pago
    mp_tipo = mp.tipo.value if mp else TipoMedioPago.otro.value
    mp_entidad = entidad_desde_remitente(remitente) or (mp.entidad.strip() if mp and mp.entidad else None)
    if not mp_entidad:
        mp_entidad = "Desconocida"
        alertas.append("entidad del medio de pago no identificada")
    mp_digitos = _solo_digitos(mp.ultimos_digitos if mp else None)
    if mp_digitos and mp_digitos not in texto_digitos:
        alertas.append(f"últimos dígitos {mp_digitos} no aparecen en el correo")

    # contraparte
    cp = ext.contraparte
    cp_nombre = normalizar_nombre(cp.nombre) if cp else None
    cp_ident = _solo_digitos(cp.identificador) if cp else ""

    return {
        "tipo_operacion": tipo.value,
        "direccion": direccion,
        "monto": str(monto),
        "moneda": moneda.value,
        "monto_cargado": str(monto_cargado) if monto_cargado is not None else None,
        "moneda_cargo": moneda_cargo.value if moneda_cargo is not None else None,
        "tipo_cambio": str(tipo_cambio) if tipo_cambio is not None else None,
        "fecha_operacion": fecha.isoformat(),
        "numero_operacion": num_op,
        "mp_entidad": mp_entidad,
        "mp_tipo": mp_tipo,
        "mp_ultimos_digitos": mp_digitos,
        "cp_tipo": cp.tipo.value if cp and cp_nombre else None,
        "cp_nombre": cp_nombre,
        "cp_identificador": cp_ident,
        "categoria": categoria.value,
        "descripcion": ext.descripcion,
        "excluir_balance": excluir_balance,
        "alertas": alertas,
    }
