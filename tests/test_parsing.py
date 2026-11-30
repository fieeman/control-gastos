from datetime import datetime, timezone

from gastos_lib.parsing import parsear_correo


def test_yape(raw):
    c = parsear_correo(raw("yape_yapeo_enviado"))
    assert c.remitente == "notificaciones@yape.pe"
    assert c.fecha_correo == datetime(2026, 10, 15, 17, 29, 52, tzinfo=timezone.utc)
    # la tabla queda como "etiqueta | valor"
    assert "S/ | 26.00" in c.texto
    assert "Fecha y Hora de la operación | 15 octubre 2026 - 12:29 p. m." in c.texto
    assert "Nombre del Beneficiario | Maria Per*" in c.texto
    assert "Nº de operación | 87654321" in c.texto
    # el pie legal se corta
    assert "Juntos somos" not in c.texto and "desuscribirme" not in c.texto
    assert len(c.texto) < 500


def test_bcp(raw):
    c = parsear_correo(raw("bcp_consumo_debito"))
    assert c.remitente == "notificaciones@notificacionesbcp.com.pe"
    assert "Tarjeta de Débito" in c.asunto  # asunto con encoded-word UTF-8
    assert "Empresa | MOVISTAR APP MOVIL" in c.texto
    assert "Número de Tarjeta de Débito | ************1234" in c.texto
    assert "Fecha y hora | 16 de octubre de 2026 - 11:33 AM" in c.texto
    assert "CompraCancelada" not in c.texto  # nombre de la imagen de cabecera
    assert "​" not in c.texto
    assert "No reconoces" not in c.texto
