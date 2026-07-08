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
        # Valores do .env usados só como "semente" na primeira execução —
        # depois disso, o token real vive no banco (ver _carregar_do_banco).
        self._access_token = settings.bling_access_token
        self._refresh_token = settings.bling_refresh_token
        self._expires_at = 0.0  # epoch seconds; 0 = força refresh na 1a chamada
        self._db_carregado = False
        # Evita martelar o endpoint de token do Bling quando uma renovação
        # falha (ex: 429 Too Many Requests): sem isso, cada chamada de API
        # subsequente tenta renovar de novo, e um lote de N transações da
        # Cora gera N tentativas de refresh em segundos, o que só piora um
        # rate limit já em curso. Depois de uma falha, esperamos esse tempo
        # antes de tentar renovar de novo.
        self._proxima_tentativa_refresh = 0.0
        self._cooldown_segundos = 30

    # ------------------------------------------------------------------
    # Persistência do token (o refresh_token do Bling é de uso único; sem
    # isso, todo restart do processo — comum no plano Free do Render, que
    # dorme sem tráfego — voltaria a usar o valor antigo do .env e quebraria)
    # ------------------------------------------------------------------
    def _carregar_do_banco(self) -> None:
        if self._db_carregado:
            return
        self._db_carregado = True
        try:
            from app.database import get_session
            from app.models import BlingToken

            with get_session() as session:
                token = session.get(BlingToken, 1)
                if token:
                    self._access_token = token.access_token
                    self._refresh_token = token.refresh_token
                    # Sem isso, _expires_at continua em 0.0 (valor do
                    # __init__) e a 1a chamada do processo força uma
                    # renovação mesmo tendo acabado de carregar um
                    # access_token válido do banco — desperdiça o token e
                    # já causou 429 (rate limit) no Bling. Damos um período
                    # de confiança pra tentar usar o token carregado antes
                    # de tentar renovar; se estiver realmente vencido, o
                    # retry automático em caso de 401 cobre o caso.
                    self._expires_at = time.time() + 300
                    logger.info("Token do Bling carregado do banco (mais recente que o .env)")
        except Exception:
            logger.exception("Falha ao carregar token do Bling do banco — usando valores do .env")

    def _salvar_no_banco(self) -> None:
        try:
            from datetime import datetime

            from app.database import get_session
            from app.models import BlingToken

            with get_session() as session:
                token = session.get(BlingToken, 1)
                if token:
                    token.access_token = self._access_token
                    token.refresh_token = self._refresh_token
                    token.updated_at = datetime.utcnow()
                else:
                    token = BlingToken(
                        id=1, access_token=self._access_token, refresh_token=self._refresh_token
                    )
                session.add(token)
                session.commit()
        except Exception:
            logger.exception("Falha ao salvar token do Bling no banco (vai perder no próximo restart)")

    # ------------------------------------------------------------------
    # Autenticação
    # ------------------------------------------------------------------
    def _basic_auth_header(self) -> str:
        raw = f"{settings.bling_client_id}:{settings.bling_client_secret}".encode()
        return "Basic " + base64.b64encode(raw).decode()

    def _refresh_access_token(self) -> None:
        expires_antes_de_carregar = self._expires_at
        self._carregar_do_banco()

        agora = time.time()

        # _headers() decide chamar este método ANTES de carregarmos do banco
        # (na 1a chamada do processo, _expires_at começa em 0.0). Se o load
        # do banco acabou de nos dar um token com validade futura (grace
        # period), não faz sentido continuar e renovar mesmo assim — isso
        # jogaria fora um refresh_token ainda bom só porque o processo
        # acabou de subir. Só seguimos com o refresh de verdade se o token
        # carregado (ou já em memória) realmente está vencido.
        if agora < self._expires_at:
            if self._expires_at != expires_antes_de_carregar:
                logger.info(
                    "Token do Bling carregado do banco ainda dentro da validade "
                    "(grace period) — pulando renovação"
                )
            return

        if agora < self._proxima_tentativa_refresh:
            # Ainda em cooldown de uma falha recente (ex: 429): não tenta de
            # novo, usa o access_token atual mesmo (pode estar vencido, mas
            # evita bater no Bling de novo e piorar o rate limit).
            logger.warning(
                "Renovação do token do Bling em cooldown (%.0fs restantes) — pulando tentativa",
                self._proxima_tentativa_refresh - agora,
            )
            return

        logger.info("Renovando access_token do Bling via refresh_token")
        try:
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
        except httpx.HTTPStatusError:
            self._proxima_tentativa_refresh = time.time() + self._cooldown_segundos
            raise

        data = resp.json()
        self._access_token = data["access_token"]
        self._refresh_token = data.get("refresh_token", self._refresh_token)
        # Bling normalmente expira em 6h (21600s); renovamos com folga de 60s
        self._expires_at = time.time() + int(data.get("expires_in", 21600)) - 60
        self._proxima_tentativa_refresh = 0.0
        self._salvar_no_banco()
        logger.info("Token do Bling renovado e salvo no banco.")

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
        if resp.status_code == 401 and time.time() >= self._proxima_tentativa_refresh:
            # token pode ter sido invalidado; força um novo refresh e tenta 1x
            # (só se não estivermos em cooldown de uma falha recente)
            self._expires_at = 0
            resp = httpx.request(method, url, headers=self._headers(), timeout=30, **kwargs)
        if resp.status_code >= 400:
            # Log temporário com o corpo da resposta -- o Bling costuma
            # devolver o motivo exato do erro (campo obrigatório faltando,
            # valor inválido, etc.) e "raise_for_status" sozinho não mostra
            # isso, só o código HTTP.
            logger.error("Bling respondeu %s em %s %s: %s", resp.status_code, method, url, resp.text[:1000])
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

    def listar_contas_receber_abertas(self) -> list[dict]:
        """Contas a receber EM ABERTO (situacao=1), sem filtro de data — são
        candidatas a "baixar" quando um crédito correspondente aparecer no
        extrato da Cora (ex: PIX recebido referente a uma venda já lançada
        no Bling, mas ainda não confirmada como paga)."""
        params: dict[str, Any] = {"pagina": 1, "limite": 100, "situacao": 1}
        resp = self._request("GET", "/contas/receber", params=params)
        return resp.json().get("data", [])

    def listar_contas_pagar_abertas(self) -> list[dict]:
        """Contas a pagar EM ABERTO (situacao=1) — candidatas a "baixar"
        quando um débito correspondente aparecer no extrato da Cora."""
        params: dict[str, Any] = {"pagina": 1, "limite": 100, "situacao": 1}
        resp = self._request("GET", "/contas/pagar", params=params)
        return resp.json().get("data", [])

    # ------------------------------------------------------------------
    # Criação/baixa de lançamentos (usados quando algo chega da Cora e
    # não existe ainda um lançamento correspondente no Bling)
    # ------------------------------------------------------------------
    def criar_conta_receber_avulsa(
        self,
        valor: float,
        vencimento: date,
        historico: str,
        nome_contato: str = "",
        situacao_baixada: bool = True,
        competencia: Optional[date] = None,
        categoria_id: Optional[str] = None,
    ) -> dict:
        """Cria SEMPRE em aberto (situacao=1) e, se situacao_baixada=True,
        dá baixa em seguida via /baixar (endpoint que já comprovadamente
        funciona -- diferente de criar já "nascendo baixada", que o Bling
        rejeita com "situação da conta é inválida").

        Competência de entrada = data da venda. Sem essa informação vinda
        da Cora, usamos a própria data do movimento como aproximação."""
        payload: dict[str, Any] = {
            "vencimento": vencimento.isoformat(),
            "valor": valor,
            "historico": historico,
            "situacao": 1,
            "portador": {"id": settings.bling_conta_id_cora},
            # Obrigatório -- sem isso o Bling recusa com "O nome do contato
            # não foi preenchido". Cria um contato avulso pelo nome quando
            # não temos um id de contato já cadastrado.
            "contato": {"nome": nome_contato or "Consumidor Final"},
        }
        if competencia:
            payload["competencia"] = competencia.isoformat()
        if categoria_id:
            payload["categoria"] = {"id": categoria_id}
        resp = self._request("POST", "/contas/receber", json=payload)
        criada = resp.json()
        if situacao_baixada:
            conta_id = (criada.get("data") or criada).get("id")
            if conta_id:
                self.baixar_conta_receber(str(conta_id), vencimento, valor)
        return criada

    def criar_conta_pagar_avulsa(
        self,
        valor: float,
        vencimento: date,
        historico: str,
        nome_contato: str = "",
        situacao_baixada: bool = True,
        competencia: Optional[date] = None,
        categoria_id: Optional[str] = None,
    ) -> dict:
        """Mesma lógica de criar_conta_receber_avulsa: cria em aberto e
        depois dá baixa via /baixar. Contas a pagar também exigem "data"
        (emissão) e "competencia" preenchidos, além de "contato"."""
        data_emissao = competencia or vencimento
        payload: dict[str, Any] = {
            "vencimento": vencimento.isoformat(),
            "data": data_emissao.isoformat(),
            "competencia": data_emissao.isoformat(),
            "valor": valor,
            "historico": historico,
            "situacao": 1,
            "portador": {"id": settings.bling_conta_id_cora},
            "contato": {"nome": nome_contato or "Fornecedor nao identificado"},
        }
        if categoria_id:
            payload["categoria"] = {"id": categoria_id}
        resp = self._request("POST", "/contas/pagar", json=payload)
        criada = resp.json()
        if situacao_baixada:
            conta_id = (criada.get("data") or criada).get("id")
            if conta_id:
                self.baixar_conta_pagar(str(conta_id), vencimento, valor)
        return criada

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
