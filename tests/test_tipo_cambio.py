from datetime import date
from decimal import Decimal

from gastos_lib.tipo_cambio import descargar, parsear_fecha, parsear_respuesta


def test_fechas_bcrp():
    assert parsear_fecha("16.Oct.26") == date(2026, 10, 16)
    assert parsear_fecha("01.Set.26") == date(2026, 9, 1)
    assert parsear_fecha("05.Ene.2026") == date(2026, 1, 5)
    assert parsear_fecha("2026-10-16") == date(2026, 10, 16)


def test_respuesta_ignora_sin_dato():
    data = {"config": {"series": [{"name": "TC Sistema bancario SBS (S/ por US$) - Venta"}]},
            "periods": [{"name": "15.Oct.26", "values": ["3.391"]},
                        {"name": "16.Oct.26", "values": ["n.d."]},
                        {"name": "17.Oct.26", "values": []}]}
    assert parsear_respuesta(data) == [(date(2026, 10, 15), Decimal("3.391"))]


def test_reintenta_si_el_waf_devuelve_html(monkeypatch):
    import requests

    class R:
        def __init__(self, texto):
            self.text = texto

        def raise_for_status(self):
            pass

        def json(self):
            import json
            return json.loads(self.text)

    respuestas = iter([R("<!DOCTYPE html>"), R("<!DOCTYPE html>"), R('{"periods": [{"name": "16.Oct.26", "values": ["3.75"]}]}')])
    monkeypatch.setattr(requests, "get", lambda url, timeout: next(respuestas))
    monkeypatch.setattr("time.sleep", lambda s: None)
    assert descargar("X", date(2026, 10, 16), date(2026, 10, 16)) == [(date(2026, 10, 16), Decimal("3.75"))]
