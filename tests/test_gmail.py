import base64

from gastos_lib import gmail


class _Req:
    def __init__(self, resp):
        self.resp = resp

    def execute(self):
        return self.resp


class _Messages:
    """Simula users().messages() de la API de Gmail con 2 páginas."""

    def __init__(self, raw):
        self.raw = raw
        self.queries = []

    def list(self, userId, q, maxResults, pageToken=None):
        self.queries.append((q, maxResults, pageToken))
        if pageToken is None:
            return _Req({"messages": [{"id": "a"}, {"id": "b"}], "nextPageToken": "p2"})
        return _Req({"messages": [{"id": "c"}]})

    def get(self, userId, id, format):
        assert format == "raw"
        return _Req({"id": id, "threadId": "t-" + id, "raw": base64.urlsafe_b64encode(self.raw).decode()})


class _Svc:
    def __init__(self, raw):
        self.m = _Messages(raw)

    def users(self):
        return self

    def messages(self):
        return self.m


def test_listar_pagina_y_respeta_maximo():
    svc = _Svc(b"")
    assert gmail.listar_ids(svc, "label:x", 10) == ["a", "b", "c"]
    assert gmail.listar_ids(_Svc(b""), "label:x", 2) == ["a", "b"]


def test_descargar_decodifica_raw(raw):
    eml = raw("bcp_consumo_debito")
    assert list(gmail.descargar(_Svc(eml), ["a"])) == [("a", "t-a", eml)]
