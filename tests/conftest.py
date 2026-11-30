import json
import sys
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ / "dags"))
FIXTURES = RAIZ / "tests" / "fixtures"

# Respuestas que se esperan de Gemini para los correos de ejemplo (simulan la API).
RESPUESTAS_GEMINI = {
    "yape_yapeo_enviado": {
        "es_movimiento": True, "motivo_descarte": None, "tipo_operacion": "yapeo_plin_enviado",
        "monto": 26.0, "moneda": "PEN", "monto_cargado": None, "moneda_cargo": None, "tipo_cambio": None,
        "fecha_hora_operacion": "2026-10-15T12:29",
        "numero_operacion": "87654321",
        "medio_pago": {"tipo": "billetera_digital", "entidad": "Yape", "ultimos_digitos": "321"},
        "contraparte": {"tipo": "persona", "nombre": "Maria Per*", "identificador": "654"},
        "categoria": "transferencias", "descripcion": "Yapeo a Maria Per*",
    },
    "bcp_consumo_debito": {
        "es_movimiento": True, "motivo_descarte": None, "tipo_operacion": "consumo_tarjeta",
        "monto": 2.95, "moneda": "PEN", "monto_cargado": None, "moneda_cargo": None, "tipo_cambio": None,
        "fecha_hora_operacion": "2026-10-16T11:33",
        "numero_operacion": "654321",
        "medio_pago": {"tipo": "tarjeta_debito", "entidad": "Banco de Crédito BCP", "ultimos_digitos": "************1234"},
        "contraparte": {"tipo": "comercio", "nombre": "MOVISTAR APP MOVIL.", "identificador": None},
        "categoria": "telefonia_internet", "descripcion": "Consumo en Movistar App Móvil",
    },
}


@pytest.fixture
def raw():
    def leer(nombre):
        ruta = FIXTURES / f"{nombre}.eml"
        if not ruta.exists():  # los .eml reales no se versionan (.gitignore)
            pytest.skip(f"falta {ruta.name}: pon un correo de ejemplo en tests/fixtures/")
        return ruta.read_bytes()
    return leer


@pytest.fixture
def respuesta():
    return lambda nombre, **cambios: json.dumps({**RESPUESTAS_GEMINI[nombre], **cambios})
