"""Cliente para upload de arquivos no OneDrive via Microsoft Graph API.

Usa OAuth2 com refresh_token (fluxo Authorization Code) para manter
acesso persistente sem login interativo. O refresh_token é armazenado
no banco de dados (tabela OneDriveToken) e atualizado a cada renovação.
"""
import logging
from datetime import datetime

import httpx
from sqlmodel import select

from app.config import settings
from app.database import get_session
from app.models import OneDriveToken

logger = logging.getLogger("onedrive_client")

TOKEN_URL = "https://login.microsoftonline.com/consumers/oauth2/v2.0/token"
GRAPH_BASE = "https://graph.microsoft.com/v1.0"


class OneDriveClient:
    def __init__(self):
        self._access_token: str = ""
        self._expires_at: float = 0.0

    def _carregar_refresh_token(self) -> str:
        with get_session() as session:
            token = session.get(OneDriveToken, 1)
            if token:
                return token.refresh_token
        return settings.onedrive_refresh_token

    def _salvar_refresh_token(self, refresh_token: str) -> None:
        with get_session() as session:
            token = session.get(OneDriveToken, 1)
            if token:
                token.refresh_token = refresh_token
                token.updated_at = datetime.utcnow()
            else:
                token = OneDriveToken(
                    id=1,
                    refresh_token=refresh_token,
                    updated_at=datetime.utcnow(),
                )
            session.add(token)
            session.commit()

    def _renovar_token(self) -> None:
        refresh_token = self._carregar_refresh_token()
        if not refresh_token:
            raise RuntimeError("Refresh token do OneDrive nao configurado")

        resp = httpx.post(
            TOKEN_URL,
            data={
                "client_id": settings.onedrive_client_id,
                "client_secret": settings.onedrive_client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
                "scope": "Files.ReadWrite offline_access",
            },
        )
        resp.raise_for_status()
        data = resp.json()

        self._access_token = data["access_token"]
        self._expires_at = datetime.utcnow().timestamp() + data.get("expires_in", 3600) - 60

        novo_refresh = data.get("refresh_token")
        if novo_refresh and novo_refresh != refresh_token:
            self._salvar_refresh_token(novo_refresh)
            logger.info("Refresh token do OneDrive atualizado no banco")

    def _garantir_token(self) -> str:
        if not self._access_token or datetime.utcnow().timestamp() >= self._expires_at:
            self._renovar_token()
        return self._access_token

    def upload_arquivo(self, folder_id: str, nome_arquivo: str, conteudo: bytes) -> dict:
        """Faz upload de um arquivo para uma pasta do OneDrive.

        Args:
            folder_id: ID do item (pasta) no OneDrive (ex: "249BC4B2E0DDA3A8!s7a693f12...")
            nome_arquivo: Nome do arquivo destino (ex: "extrato-cora-calimax-2026-07-21.ofx")
            conteudo: Bytes do conteúdo do arquivo
        """
        token = self._garantir_token()
        url = f"{GRAPH_BASE}/me/drive/items/{folder_id}:/{nome_arquivo}:/content"

        resp = httpx.put(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/octet-stream",
            },
            content=conteudo,
        )
        resp.raise_for_status()
        result = resp.json()
        logger.info("Upload OneDrive OK: %s (%s bytes)", result.get("name"), result.get("size"))
        return result


onedrive_client = OneDriveClient()
