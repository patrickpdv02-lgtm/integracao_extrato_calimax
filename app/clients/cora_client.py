"""Cliente para a API da Cora (Integração Direta).

IMPORTANTE (diferente da maioria das APIs REST): a Cora autentica via
mTLS (mutual TLS) + client_credentials, não via client_secret comum.
Você precisa gerar um certificado + private key dentro do CoraWeb/app
(conta > integração via APIs) e apontar os caminhos nas variáveis
CORA_CERT_PATH / CORA_KEY_PATH do .env.

Docs:
- Auth:    https://developers.cora.com.br/docs/client-credentials-int-direta
- Extrato: https://developers.cora.com.br/reference/consulta-de-extrato
- Saldo:   https://developers.cora.com.br/reference/saldo-de-conta
- Webhooks:https://developers.cora.com.br/reference/lista-de-endpoints
"""
import logging
import time
from datetime import date
from typing import Any, Optional

import httpx

from app.config import settings

logger = logging.getLogger("cora_client")


class CoraClient:
    def __init__(self) -> None:
        self._access_token: Optional[str] = None
        self._expires_at = 0.0

    def _mtls_client(self) -> httpx.Client:
        return httpx.Client(
            cert=(settings.cora_cert_path, settings.cora_key_path),
            timeout=30,
        )

    def _refresh_token(self) -> None:
        logger.info("Autenticando na Cora via mTLS (client_credentials)")
        with self._mtls_client() as client:
            resp = client.post(
                settings.cora_token_url,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={
                    "grant_type": "client_credentials",
                    "client_id": settings.cora_client_id,
                },
            )
        resp.raise_for_status()
        data = resp.json()
        self._access_token = data["access_token"]
        # expires_in tipicamente 86400s (24h); renovamos com folga de 5 min
        self._expires_at = time.time() + int(data.get("expires_in", 86400)) - 300

    def _headers(self) -> dict:
        if not self._access_token or time.time() >= self._expires_at:
            self._refresh_token()
        return {
            "Authorization": f"Bearer {self._access_token}",
            "Content-Type": "application/json",
        }

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        url = f"{settings.cora_api_base}{path}"
        with self._mtls_client() as client:
            resp = client.request(method, url, headers=self._headers(), **kwargs)
        if resp.status_code == 401:
            self._expires_at = 0
            with self._mtls_client() as client:
                resp = client.request(method, url, headers=self._headers(), **kwargs)
        resp.raise_for_status()
        return resp

    # ------------------------------------------------------------------
    # Extrato (fonte de verdade para tudo que de fato movimentou a conta:
    # Pix recebido, TED, boletos pagos, tarifas, etc.)
    # ------------------------------------------------------------------
    def consultar_extrato(
        self, start: date, end: date, page: int = 1, per_page: int = 100
    ) -> list[dict]:
        params: dict[str, Any] = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "page": page,
            "perPage": per_page,
        }
        resp = self._request("GET", "/bank-statement/statement", params=params)
        body = resp.json()
        # A resposta real da Cora traz a lista de transações em "entries"
        # (não em "cursor.data"/"data" como a doc genérica sugeria).
        return body.get("entries", [])

    def saldo(self) -> dict:
        resp = self._request("GET", "/balance")
        return resp.json()

    # ------------------------------------------------------------------
    # Iniciação de pagamentos (para contas a pagar que nasceram no Bling)
    # ------------------------------------------------------------------
    def iniciar_pagamento_boleto(self, codigo_barras: str, data_pagamento: date) -> dict:
        payload = {"barcode": codigo_barras, "paymentDate": data_pagamento.isoformat()}
        resp = self._request("POST", "/payments/bank_bill", json=payload)
        return resp.json()

    # ------------------------------------------------------------------
    # Emissão de boleto (para contas a receber que nasceram no Bling)
    # ------------------------------------------------------------------
    def emitir_boleto(self, valor: float, vencimento: date, pagador: dict, descricao: str) -> dict:
        payload = {
            "amount": int(round(valor * 100)),  # centavos
            "dueDate": vencimento.isoformat(),
            "customer": pagador,
            "description": descricao,
        }
        resp = self._request("POST", "/invoices", json=payload)
        return resp.json()

    # ------------------------------------------------------------------
    # Webhooks: registrar o endpoint da nossa aplicação para receber
    # notificações de status de boletos/pagamentos/transferências
    # iniciados via API.
    # ------------------------------------------------------------------
    def registrar_webhook(self, url: str, eventos: list[str]) -> dict:
        payload = {"url": url, "events": eventos}
        resp = self._request("POST", "/webhooks", json=payload)
        return resp.json()

    def listar_webhooks(self) -> list[dict]:
        resp = self._request("GET", "/endpoints/")
        return resp.json()


cora_client = CoraClient()
