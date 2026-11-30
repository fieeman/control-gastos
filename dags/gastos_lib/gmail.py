"""Acceso de solo lectura a Gmail con la API oficial (OAuth2 de usuario)."""
from __future__ import annotations

import base64
from collections.abc import Iterator

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]


def servicio(token_path: str):
    """Crea el cliente de Gmail a partir del token generado con scripts/gmail_auth.py."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    if not creds.valid:
        creds.refresh(Request())  # el archivo se monta solo lectura: el access token vive en memoria
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def listar_ids(svc, query: str, max_resultados: int) -> list[str]:
    ids: list[str] = []
    token = None
    while len(ids) < max_resultados:
        resp = (
            svc.users()
            .messages()
            .list(userId="me", q=query, maxResults=min(500, max_resultados - len(ids)), pageToken=token)
            .execute()
        )
        ids.extend(m["id"] for m in resp.get("messages", []))
        token = resp.get("nextPageToken")
        if not token:
            break
    return ids


def descargar(svc, ids: list[str]) -> Iterator[tuple[str, str, bytes]]:
    """Genera (message_id, thread_id, raw_rfc822) por cada id."""
    for msg_id in ids:
        m = svc.users().messages().get(userId="me", id=msg_id, format="raw").execute()
        yield m["id"], m.get("threadId"), base64.urlsafe_b64decode(m["raw"])


def adjuntos_pdf(svc, msg_id: str) -> list[tuple[str, bytes]]:
    """(nombre, contenido) de cada PDF adjunto del correo."""
    m = svc.users().messages().get(userId="me", id=msg_id, format="full").execute()
    partes, pendientes = [], [m["payload"]]
    while pendientes:
        p = pendientes.pop()
        pendientes.extend(p.get("parts", []) or [])
        if p.get("filename", "").lower().endswith(".pdf") and p.get("body", {}).get("attachmentId"):
            partes.append(p)
    resultado = []
    for p in partes:
        data = (svc.users().messages().attachments()
                .get(userId="me", messageId=msg_id, id=p["body"]["attachmentId"]).execute()["data"])
        resultado.append((p["filename"], base64.urlsafe_b64decode(data)))
    return resultado
