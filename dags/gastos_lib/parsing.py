"""Convierte un correo RFC 822 (bytes) en texto limpio para el LLM.

Solo usa la librería estándar. Decisiones tomadas a partir de los correos reales de
Yape y BCP:

* Se prefiere la parte HTML aunque exista text/plain: los bancos arman los datos como
  tablas "etiqueta | valor". En el text/plain de Yape la tabla queda aplanada en una
  sola línea ("Yapero Juan Lop* Tu número de celular XXXXXXXXX321 Fecha y Hora...") y
  es más fácil que el modelo confunda campos.
* Las celdas se separan con " | " y las filas con salto de línea, así el modelo ve
  "Empresa | MOVISTAR APP MOVIL".
* Se descartan <style>, <script>, <head> e imágenes (p. ej. la cabecera de BCP se llama
  "CompraCanceladaTD/header.png" aunque el correo sea un consumo: no debe influir).
* Se eliminan caracteres invisibles (BCP mete U+200B dentro de teléfonos y montos).
* Se corta el pie legal ("Juntos somos más seguros"...), que no aporta datos y es
  la mayor parte de los tokens.
"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser

MAX_CHARS = 6000

# A partir de aquí todo es publicidad o texto legal (se corta en la primera coincidencia).
MARCADORES_PIE = (
    "juntos somos más seguros",
    "¿no reconoces esta operación?",
    "por tu seguridad, te notificaremos por cada",
    "si deseas desafiliarte",
    "este correo ha sido enviado automáticamente",
)

_INVISIBLES = dict.fromkeys(map(ord, "​‌‍⁠﻿­"), None)

_BLOQUE = {"p", "div", "tr", "br", "li", "table", "h1", "h2", "h3", "h4", "h5", "h6", "tbody"}
_CELDA = {"td", "th"}
_IGNORAR = {"style", "script", "head", "title"}


class _HtmlATexto(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.partes: list[str] = []
        self._ignorar = 0

    def handle_starttag(self, tag, attrs):
        if tag in _IGNORAR:
            self._ignorar += 1
        elif tag == "br":
            self.partes.append("\n")

    def handle_endtag(self, tag):
        if tag in _IGNORAR:
            self._ignorar = max(0, self._ignorar - 1)
        elif tag in _CELDA:
            self.partes.append(" | ")
        elif tag in _BLOQUE:
            self.partes.append("\n")

    def handle_data(self, data):
        if not self._ignorar:
            # En HTML los saltos de línea del código fuente no significan nada:
            # la estructura la dan las etiquetas (filas, celdas, párrafos).
            self.partes.append(re.sub(r"\s+", " ", data))


def html_a_texto(contenido_html: str) -> str:
    p = _HtmlATexto()
    p.feed(contenido_html)
    p.close()
    return "".join(p.partes)


def normalizar_texto(texto: str) -> str:
    texto = html.unescape(texto).translate(_INVISIBLES).replace("\xa0", " ")
    lineas = []
    for linea in texto.splitlines():
        linea = re.sub(r"[ \t]+", " ", linea)
        linea = re.sub(r"(\s*\|\s*)+", " | ", linea)          # colapsa celdas vacías
        linea = linea.strip(" |")
        if linea:
            lineas.append(linea)
    return "\n".join(lineas)


def cortar_pie(texto: str) -> str:
    bajo = texto.lower()
    posiciones = [bajo.find(m) for m in MARCADORES_PIE if bajo.find(m) > 0]
    return texto[: min(posiciones)].rstrip() if posiciones else texto


@dataclass(frozen=True)
class CorreoParseado:
    remitente: str
    remitente_nombre: str
    asunto: str
    fecha_correo: datetime | None
    rfc822_message_id: str | None
    texto: str


def _cuerpo(msg: EmailMessage) -> str:
    parte_html = msg.get_body(preferencelist=("html",))
    if parte_html is not None:
        return html_a_texto(parte_html.get_content())
    parte_txt = msg.get_body(preferencelist=("plain",))
    return parte_txt.get_content() if parte_txt is not None else ""


def parsear_correo(raw: bytes, max_chars: int = MAX_CHARS) -> CorreoParseado:
    msg: EmailMessage = BytesParser(policy=policy.default).parsebytes(raw)  # type: ignore[assignment]
    nombre, direccion = parseaddr(str(msg.get("From", "")))
    try:
        fecha = parsedate_to_datetime(str(msg["Date"])) if msg["Date"] else None
        if fecha is not None and fecha.tzinfo is None:
            fecha = fecha.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        fecha = None
    texto = cortar_pie(normalizar_texto(_cuerpo(msg)))[:max_chars]
    return CorreoParseado(
        remitente=direccion.lower(),
        remitente_nombre=nombre,
        asunto=" ".join(str(msg.get("Subject", "")).split()),
        fecha_correo=fecha,
        rfc822_message_id=(str(msg["Message-ID"]).strip() if msg["Message-ID"] else None),
        texto=texto,
    )
