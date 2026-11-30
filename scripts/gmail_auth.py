"""Genera secrets/gmail_token.json (refresh token de Gmail, solo lectura).

Ejecútalo UNA vez en tu PC (necesita navegador):

    pip install google-auth-oauthlib
    python scripts/gmail_auth.py secrets/client_secret.json

`client_secret.json` es el ID de cliente OAuth de tipo "App de escritorio" que descargas
de Google Cloud Console. El token resultante lo monta docker compose en Airflow.
"""
import sys
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]


def main() -> None:
    client_secret = Path(sys.argv[1] if len(sys.argv) > 1 else "secrets/client_secret.json")
    destino = Path(sys.argv[2] if len(sys.argv) > 2 else "secrets/gmail_token.json")
    flow = InstalledAppFlow.from_client_secrets_file(str(client_secret), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")
    if not creds.refresh_token:
        sys.exit("Google no devolvió refresh_token. Revoca el acceso en myaccount.google.com/permissions y reintenta.")
    destino.parent.mkdir(parents=True, exist_ok=True)
    destino.write_text(creds.to_json(), encoding="utf-8")
    destino.chmod(0o644)  # el contenedor de Airflow (uid 50000) tiene que poder leerlo
    print(f"Token guardado en {destino}")


if __name__ == "__main__":
    main()
