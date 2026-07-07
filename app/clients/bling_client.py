"""Cliente para a API do Bling (REST, OAuth2 com refresh_token).

IMPORTANTE: o Bling só emite webhooks para: order, product, stock,
virtual_stock, product_supplier, invoice, consumer_invoice.
Não existe webhook para "contas a pagar/receber" (financeiro). Por isso
este cliente expõe métodos de LISTAGEM usados via polling
(ver app/scheduler.py) além dos métodos de escrita usados para refletir os
lançamentos vindos da Cora.

Docs: https://developer.bling.com.br/referencia
"""
import base64
import logging
import time
from datetime import date
from typing import Any, Optional

import httpx

from app.config import settings

logger = logging.getLogger("bling_client")

TOKEN_URL = "https://www.bling.com.br/Api/v3/oauth/token"


class BlingClient:
    def __init__(self) -> None:
        self._access_token = settings.bling_access_token
        self._refresh_token = settings.bling_refresh_token
        self._expires_at = 0.0  # epoch seconds; 0 = força refresh na 1a chamada

    # ------------------------------------------------------------------
    # Autenticação
    # ------------------------------------------------------------------
    def _basic_auth_header(self) -> str:
        raw = f"{settings.bling_client_id}:{settings.bling_client_secret}".encode()
        return "Basic " + base64.b64encode(raw).decode()

    def _refresh_access_token(self) -> None:
        logger.info("Renovando access_token do Bling via refresh_token")
        resp = httpx.post(
            TOKEN_URL,
            headers={
                "Authorization": self._basic_auth_header(),
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "1.0",
            },
            data={
                "grant_type": "refresh_token",
                "refresh_token": self._refresh_token,
            },
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        self._access_token = data["access_token"]
        self._refresh_token = data.get("refresh_token", self._refresh_token)
        # Bling normalmente expira em 6h (21600s); renovamos com folga de 60s
        self._expires_at = time.time() + int(data.get("expires_in", 21600)) - 60
        logger.info(
            "Novo refresh_token do Bling: guarde-o em BLING_REFRESH_TOKEN "
            "(ele muda a cada renovação)."
        )

    def _headers(self) -> dict:
        if not self._access_token or time.time() >= self._expires_at:
            self._refresh_access_token()
        return {
            "Authorization": f"Bearer {self._access_token}",
            "Content-Type": "application/json",
        }

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        url = f"{settings.bling_api_base}{path}"
        resp = httpx.request(method, url, headers=self._headers(), timeout=30, **kwargs)
        if resp.status_code == 401:
            # token pode ter sido invalidado; força um novo refresh e tenta 1x
            self._expires_at = 0
            resp = httpx.request(method, url, headers=self._headers(), timeout=30, **kwargs)
        resp.raise_for_status()
        return resp

    # ------------------------------------------------------------------
    # Contas a receber / pagar (usados via polling)
    # ------------------------------------------------------------------
    def listar_contas_receber(self, data_alteracao_inicial: Optional[str] = None) -> list[dict]:
        params: dict[str, Any] = {"pagina": 1, "limite": 100}
        if data_alteracao_inicial:
            params["dataAlteracaoInicial"] = data_alteracao_inicial
        resp = self._request("GET", "/contas/receber", params=params)
        return resp.json().get("data", [])

    def listar_contas_pagar(self, data_alteracao_inicial: Optional[str] = None) -> list[dict]:
        params: dict[str, Any] = {"pagina": 1, "limite": 100}
        if data_alteracao_inicial:
            params["dataAlteracaoInicial"] = data_alteracao_inicial
        resp = self._request("GET", "/contas/pagar", params=params)
        return resp.json().get("data", [])

    # ------------------------------------------------------------------
    # Criação/baixa de lançamentos (usados quando algo chega da Cora e
    # não existe ainda um lançamento correspondente no Bling)
    # ------------------------------------------------------------------
    def criar_conta_receber_avulsa(
        self, valor: float, vencimento: date, historico: str, situacao_baixada: bool = True
    ) -> dict:
        payload = {
            "vencimento": vencimento.isoformat(),
            "valor": valor,
            "historico": historico,
            "situacao": 2 if situacao_baixada else 1,  # 1=aberto, 2=recebido (ver docs)
            "portador": {"id": settings.bling_conta_id_cora},
        }
        resp = self._request("POST", "/contas/receber", json=payload)
        return resp.json()

    def criar_conta_pagar_avulsa(
        self, valor: float, vencimento: date, historico: str, situacao_baixada: bool = True
    ) -> dict:
        payload = {
            "vencimento": vencimento.isoformat(),
            "valor": valor,
            "historico": historico,
            "situacao": 2 if situacao_baixada else 1,
            "portador": {"id": settings.bling_conta_id_cora},
        }
        resp = self._request("POST", "/contas/pagar", json=payload)
        return resp.json()

    def baixar_conta_receber(self, conta_id: str, data_pagamento: date, valor_pago: float) -> dict:
        payload = {
            "baixas": [
                {"data": data_pagamento.isoformat(), "valor": valor_pago}
            ]
        }
        resp = self._request("POST", f"/contas/receber/{conta_id}/baixar", json=payload)
        return resp.json()

    def baixar_conta_pagar(self, conta_id: str, data_pagamento: date, valor_pago: float) -> dict:
        payload = {
            "baixas": [
                {"data": data_pagamento.isoformat(), "valor": valor_pago}
            ]
        }
        resp = self._request("POST", f"/contas/pagar/{conta_id}/baixar", json=payload)
        return resp.json()


bling_client = BlingClient()
