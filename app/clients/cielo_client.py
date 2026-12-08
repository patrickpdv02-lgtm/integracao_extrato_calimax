"""Cliente do Extrato Eletronico (EDI) da Cielo via API para lojista.

Fluxo (ver "Integrar via API" no portal Cielo e a collection Postman
extc-serv-edi-link-external):

1. Token OAuth2 (client_credentials) em
   https://api-internet.cielo.com.br/cielo-security-sys-web/oauth/v2/
   MulesoftPRD/protocol/openid-connect/token
2. POST .../extc-serv-edi-link-external/v1/link/generate com o corpo JSON
   {merchantCode, fileType[3=vendas,4=pagamentos,9=saldo,15=NRC],
    processType[D,R,M], startDate, endDate} e os headers
   Authorization: Bearer <token> e X-Signature (HMAC do corpo EXATO).
3. A resposta traz links temporarios ({"links":[{"url","duration",
   "merchantCode","fileType","generationDate"}]}) para baixar os arquivos
   EDI (layout de largura fixa do Extrato Eletronico v15).

Todas as chamadas usam mTLS com o certificado assinado pela Cielo
(.cer devolvido no portal) + chave privada (.key) gerada por voce.

Variaveis de ambiente (Render) -- NUNCA colar valores no chat:
  CIELO_CLIENT_ID, CIELO_CLIENT_SECRET, CIELO_HMAC_KEY
  CIELO_CERT_B64  -> conteudo do .cer assinado, em base64 (PEM ou DER)
  CIELO_KEY_B64   -> conteudo do .key, em base64
  CIELO_MERCHANT_CODE (opcional, padrao 2890712740)

Assinatura (X-Signature), conforme o manual "Geracao de Link para Arquivos
EDI (Externo)": HMAC-SHA256 do corpo JSON completo em UTF-8, usando a chave
HMAC como string UTF-8 (sem decodificar base64), resultado em Base64.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import ssl
import tempfile
import time
from datetime import date
from typing import Optional

import httpx
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger("cielo_client")


class CieloSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="CIELO_")

    client_id: str = ""
    client_secret: str = ""
    hmac_key: str = ""
    merchant_code: str = "2890712740"
    cert_b64: str = ""
    key_b64: str = ""
    token_url: str = (
        "https://api-internet.cielo.com.br/cielo-security-sys-web/oauth/v2/"
        "MulesoftPRD/protocol/openid-connect/token"
    )
    link_url: str = (
        "https://api-internet.cielo.com.br/cielo-extc-serv-edi-link-exp-external/"
        "extc-serv-edi-link-external/v1/link/generate"
    )


cielo_settings = CieloSettings()


def _cert_para_pem(dados: bytes) -> bytes:
    """Aceita o .cer em PEM ou DER e devolve PEM."""
    if b"-----BEGIN" in dados:
        return dados
    return ssl.DER_cert_to_PEM_cert(dados).encode()


class CieloClient:
    def __init__(self) -> None:
        self._token: Optional[str] = None
        self._expires_at = 0.0
        self._cert_path: Optional[str] = None
        self._key_path: Optional[str] = None

    # -- mTLS -----------------------------------------------------------
    def _materializar_certs(self) -> tuple[str, str]:
        if self._cert_path and os.path.exists(self._cert_path):
            return self._cert_path, self._key_path  # type: ignore[return-value]
        if not cielo_settings.cert_b64 or not cielo_settings.key_b64:
            raise RuntimeError("CIELO_CERT_B64 / CIELO_KEY_B64 nao configurados")
        pasta = tempfile.mkdtemp(prefix="cielo-")
        cert = _cert_para_pem(base64.b64decode(cielo_settings.cert_b64))
        key = base64.b64decode(cielo_settings.key_b64)
        self._cert_path = os.path.join(pasta, "cielo-cert.pem")
        self._key_path = os.path.join(pasta, "cielo-key.pem")
        with open(self._cert_path, "wb") as f:
            f.write(cert)
        with open(self._key_path, "wb") as f:
            f.write(key)
        os.chmod(self._key_path, 0o600)
        return self._cert_path, self._key_path

    def _mtls_client(self) -> httpx.Client:
        cert, key = self._materializar_certs()
        return httpx.Client(cert=(cert, key), timeout=60)

    # -- token ----------------------------------------------------------
    def _refresh_token(self) -> None:
        logger.info("Autenticando na Cielo (client_credentials, mTLS)")
        with self._mtls_client() as client:
            resp = client.post(
                cielo_settings.token_url,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={
                    "client_id": cielo_settings.client_id,
                    "client_secret": cielo_settings.client_secret,
                    "grant_type": "client_credentials",
                },
            )
        resp.raise_for_status()
        data = resp.json()
        self._token = data["access_token"]
        self._expires_at = time.time() + int(data.get("expires_in", 300)) - 30

    def _bearer(self) -> str:
        if not self._token or time.time() >= self._expires_at:
            self._refresh_token()
        return self._token  # type: ignore[return-value]

    # -- assinatura -----------------------------------------------------
    @staticmethod
    def assinar(corpo: bytes) -> str:
        """HMAC-SHA256 do corpo exato (UTF-8), chave = string UTF-8, saida em
        Base64 -- igual ao exemplo Java do manual da Cielo."""
        chave = cielo_settings.hmac_key.encode("utf-8")
        return base64.b64encode(hmac.new(chave, corpo, hashlib.sha256).digest()).decode()

    # -- links ----------------------------------------------------------
    def gerar_links(
        self,
        inicio: date,
        fim: date,
        tipos: tuple[int, ...] = (3, 4),
        processos: tuple[str, ...] = ("D", "R"),
    ) -> httpx.Response:
        corpo = json.dumps(
            {
                "merchantCode": cielo_settings.merchant_code,
                "fileType": list(tipos),
                "processType": list(processos),
                "startDate": inicio.isoformat(),
                "endDate": fim.isoformat(),
            },
            separators=(",", ":"),
        ).encode()
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._bearer()}",
            "X-Signature": self.assinar(corpo),
        }
        with self._mtls_client() as client:
            # content=corpo garante que os bytes enviados sao exatamente os assinados
            return client.post(cielo_settings.link_url, headers=headers, content=corpo)

    def baixar(self, url: str) -> httpx.Response:
        """Os links temporarios sao URLs pre-assinadas: sem mTLS e sem Bearer."""
        with httpx.Client(timeout=120, follow_redirects=True) as client:
            return client.get(url)


cielo_client = CieloClient()
