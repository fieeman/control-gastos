import re

import pytest

from conftest import RAIZ
from gastos_lib.extraccion import CATEGORIAS_SOLO_MANUALES, Categoria, Extraccion, normalizar
from gastos_lib.parsing import parsear_correo


def _normalizar(raw, json_respuesta, asunto=""):
    c = parsear_correo(raw)
    ext = Extraccion.model_validate_json(json_respuesta)
    return normalizar(ext, remitente=c.remitente, fecha_correo=c.fecha_correo, texto=c.texto, asunto=asunto)


def test_yape(raw, respuesta):
    r = _normalizar(raw("yape_yapeo_enviado"), respuesta("yape_yapeo_enviado"))
    assert r["direccion"] == "cargo"
    assert r["monto"] == "26.00"
    assert r["fecha_operacion"] == "2026-10-15T12:29:00-05:00"
    assert (r["mp_entidad"], r["mp_tipo"], r["mp_ultimos_digitos"]) == ("Yape", "billetera_digital", "321")
    assert (r["cp_tipo"], r["cp_nombre"], r["cp_identificador"]) == ("persona", "MARIA PER*", "654")
    assert r["alertas"] == []


def test_bcp_normaliza_entidad_digitos_y_nombre(raw, respuesta):
    r = _normalizar(raw("bcp_consumo_debito"), respuesta("bcp_consumo_debito"))
    assert r["mp_entidad"] == "BCP"                # sale del dominio del remitente, no del LLM
    assert r["mp_ultimos_digitos"] == "1234"       # nunca el número completo
    assert r["cp_nombre"] == "MOVISTAR APP MOVIL"  # sin el punto final de la frase
    assert r["cp_identificador"] == ""
    assert r["fecha_operacion"] == "2026-10-16T11:33:00-05:00"
    assert r["alertas"] == []


def test_detecta_alucinaciones(raw, respuesta):
    r = _normalizar(raw("bcp_consumo_debito"),
                    respuesta("bcp_consumo_debito", monto=29.5, numero_operacion="111222",
                              fecha_hora_operacion="2026-09-01T10:00"))
    assert r["numero_operacion"] is None
    assert any("monto" in a for a in r["alertas"])
    assert any("numero_operacion" in a for a in r["alertas"])
    assert any("muy distinta" in a for a in r["alertas"])


def test_extorno_es_abono(raw, respuesta):
    r = _normalizar(raw("bcp_consumo_debito"), respuesta("bcp_consumo_debito", tipo_operacion="extorno"))
    assert r["direccion"] == "abono"


def test_no_movimiento_se_descarta(raw, respuesta):
    with pytest.raises(ValueError, match="promoción"):
        _normalizar(raw("yape_yapeo_enviado"),
                    respuesta("yape_yapeo_enviado", es_movimiento=False, motivo_descarte="Es una promoción"))


def test_categorias_sincronizadas_con_schema_sql():
    sql = (RAIZ / "postgres" / "schema.sql").read_text(encoding="utf-8")
    bloque = sql.split("INSERT INTO categoria", 1)[1].split(";", 1)[0]
    en_sql = set(re.findall(r"\('([a-z_]+)',", bloque))
    assert en_sql == {c.value for c in Categoria} | CATEGORIAS_SOLO_MANUALES


# ------------------------------------------------------------------ dólares
from datetime import datetime, timezone  # noqa: E402

TEXTO_USD = (
    "Hola Juan Carlos,\n"
    "Realizaste un consumo de US$ 15.99 con tu Tarjeta de Crédito BCP en NETFLIX.COM.\n"
    "Total del consumo | US$ 15.99\n"
    "Fecha y hora | 9 de octubre de 2026 - 10:02 PM\n"
    "Número de Tarjeta de Crédito | ************5555\n"
    "Empresa | NETFLIX.COM\n"
    "Número de operación | 123456"
)
FECHA_USD = datetime(2026, 10, 10, 3, 2, tzinfo=timezone.utc)


def _usd(texto=TEXTO_USD, **cambios):
    base = {
        "es_movimiento": True, "motivo_descarte": None, "tipo_operacion": "consumo_tarjeta",
        "monto": 15.99, "moneda": "USD", "monto_cargado": None, "moneda_cargo": None, "tipo_cambio": None,
        "fecha_hora_operacion": "2026-10-09T22:02", "numero_operacion": "123456",
        "medio_pago": {"tipo": "tarjeta_credito", "entidad": "BCP", "ultimos_digitos": "5555"},
        "contraparte": {"tipo": "comercio", "nombre": "NETFLIX.COM", "identificador": None},
        "categoria": "suscripciones", "descripcion": "Netflix",
    }
    ext = Extraccion.model_validate({**base, **cambios})
    return normalizar(ext, remitente="notificaciones@notificacionesbcp.com.pe", fecha_correo=FECHA_USD, texto=texto)


def test_usd_sin_conversion():
    r = _usd()
    assert (r["monto"], r["moneda"]) == ("15.99", "USD")
    assert r["monto_cargado"] is None and r["tipo_cambio"] is None
    assert r["alertas"] == []


def test_usd_corrige_si_gemini_dice_soles():
    r = _usd(moneda="PEN")
    assert r["moneda"] == "USD"
    assert any("se usó USD" in a for a in r["alertas"])


def test_usd_con_conversion_en_el_correo():
    texto = TEXTO_USD + "\nMonto cargado | S/ 60.12\nTipo de cambio | 3.7600"
    r = _usd(texto, monto_cargado=60.12, moneda_cargo="PEN", tipo_cambio=3.76)
    assert (r["monto_cargado"], r["moneda_cargo"], r["tipo_cambio"]) == ("60.12", "PEN", "3.7600")
    assert r["alertas"] == []
    # moneda_cargo null: se detecta por el símbolo y el TC se calcula
    r = _usd(texto, monto_cargado=60.12, moneda_cargo=None, tipo_cambio=None)
    assert (r["moneda_cargo"], r["tipo_cambio"]) == ("PEN", "3.7598")


def test_usd_conversion_inventada_se_descarta():
    r = _usd(monto_cargado=60.12, moneda_cargo="PEN", tipo_cambio=3.76)  # no está en el texto
    assert r["monto_cargado"] is None and r["tipo_cambio"] is None
    assert any("monto cargado" in a for a in r["alertas"])


def test_usd_tipo_cambio_incoherente():
    texto = TEXTO_USD + "\nMonto cargado | S/ 70.00\nTipo de cambio | 3.7600"
    r = _usd(texto, monto_cargado=70.0, moneda_cargo="PEN", tipo_cambio=3.76)
    assert any("no cuadra" in a for a in r["alertas"])


def test_simbolo_dolar_solo_y_sufijo():
    r = _usd(TEXTO_USD.replace("US$ 15.99", "$15.99"), moneda=None)
    assert r["moneda"] == "USD" and r["alertas"] == []
    r = _usd(TEXTO_USD.replace("US$ 15.99", "15.99 USD"), moneda="PEN")
    assert r["moneda"] == "USD"


def test_movimiento_normal_cuenta_en_el_balance(raw, respuesta):
    r = _normalizar(raw("bcp_consumo_debito"), respuesta("bcp_consumo_debito"), asunto="Consumo con tu Tarjeta")
    assert r["excluir_balance"] is False


def test_pago_tarjeta_propia_es_cargo_excluido_aunque_el_llm_diga_abono(raw, respuesta):
    r = _normalizar(raw("bcp_consumo_debito"), respuesta("bcp_consumo_debito", tipo_operacion="abono"),
                    asunto="Constancia de Pago de Tarjeta de Crédito Propia - Servicio de Notificaciones BCP")
    assert (r["tipo_operacion"], r["direccion"], r["excluir_balance"]) == ("pago_tarjeta_propia", "cargo", True)


@pytest.mark.parametrize("asunto, tipo_llm, direccion", [
    ("Constancia de Transferencia Entre mis Cuentas - Servicio de Notificaciones BCP",
     "transferencia_enviada", "cargo"),
    ("Realizaste un retiro de tu wardadito.", "transferencia_recibida", "abono"),
    ("Realizaste un aporte voluntario a tu wardadito.", "transferencia_recibida", "cargo"),
    ("Tu recarga en Yape ha sido confirmada", "transferencia_recibida", "abono"),
])
def test_transferencia_propia_conserva_direccion_y_se_excluye(raw, respuesta, asunto, tipo_llm, direccion):
    r = _normalizar(raw("bcp_consumo_debito"), respuesta("bcp_consumo_debito", tipo_operacion=tipo_llm), asunto=asunto)
    assert (r["tipo_operacion"], r["direccion"], r["excluir_balance"]) == ("transferencia_propia", direccion, True)


def test_pase_a_cuotas_se_excluye_sin_cambiar_tipo(raw, respuesta):
    r = _normalizar(raw("bcp_consumo_debito"), respuesta("bcp_consumo_debito", tipo_operacion="pago_servicio"),
                    asunto="ENVIO AUTOMATICO - CONSTANCIA DE PASE A CUOTAS - BANCA MOVIL BCP")
    assert (r["tipo_operacion"], r["excluir_balance"]) == ("pago_servicio", True)


def test_pago_a_banco_de_prestamo_cuenta_como_gasto_en_prestamos(raw, respuesta):
    texto = "Realizaste un Pago de tarjeta a otro banco de S/ 2.95 a BANBIF\nBanco destino | BANBIF\n"
    c = parsear_correo(raw("bcp_consumo_debito"))
    ext = Extraccion.model_validate_json(respuesta("bcp_consumo_debito", tipo_operacion="pago_servicio"))
    r = normalizar(ext, remitente=c.remitente, fecha_correo=c.fecha_correo, texto=c.texto + "\n" + texto,
                   asunto="Constancia de Pago de Tarjeta de Crédito de Otros Bancos - Servicio de Notificaciones BCP")
    assert (r["categoria"], r["direccion"], r["excluir_balance"]) == ("prestamos", "cargo", False)
