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
        # Cache da lista de contatos: sem isso, cada transação sem par
        # (podem ser 20-30 numa rodada só) refazia a paginação inteira de
        # /contatos do zero pra achar/confirmar um contato -- centenas de
        # chamadas em segundos, estourando o limite de 3 req/s do Bling e
        # fazendo a busca terminar incompleta (concluindo errado que um
        # contato que já existe "não existe" e tentando criar de novo,
        # o que o Bling rejeita por CPF/CNPJ duplicado). Um cache curto
        # (a lista de contatos não muda a cada segundo) resolve.
        self._contatos_cache: list[dict] = []
        self._contatos_cache_ts: float = 0.0
        self._contatos_cache_ttl = 120.0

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

        if agora < self._expires_at:
            if self._expires_at != expires_antes_de_carregar:
                logger.info(
                    "Token do Bling carregado do banco ainda dentro da validade "
                    "(grace period) — pulando renovação"
                )
            return

        if agora < self._proxima_tentativa_refresh:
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
            self._expires_at = 0
            resp = httpx.request(method, url, headers=self._headers(), timeout=30, **kwargs)
        if resp.status_code == 429:
            logger.warning("Bling respondeu 429 (rate limit) em %s %s -- aguardando e tentando de novo", method, url)
            time.sleep(1.2)
            resp = httpx.request(method, url, headers=self._headers(), timeout=30, **kwargs)
        if resp.status_code == 400 and "time_limit" in resp.text:
            logger.warning(
                "Bling pediu para aguardar (time_limit) em %s %s -- aguardando e tentando de novo", method, url
            )
            time.sleep(4)
            resp = httpx.request(method, url, headers=self._headers(), timeout=30, **kwargs)
        if resp.status_code >= 400:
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
        params: dict[str, Any] = {"pagina": 1, "limite": 100, "situacao": 1}
        resp = self._request("GET", "/contas/receber", params=params)
        return resp.json().get("data", [])

    def listar_contas_pagar_abertas(self) -> list[dict]:
        params: dict[str, Any] = {"pagina": 1, "limite": 100, "situacao": 1}
        resp = self._request("GET", "/contas/pagar", params=params)
        return resp.json().get("data", [])

    # ------------------------------------------------------------------
    # Contatos
    # ------------------------------------------------------------------
    def listar_contatos(self, pagina: int = 1, limite: int = 100) -> list[dict]:
        resp = self._request("GET", "/contatos", params={"pagina": pagina, "limite": limite})
        return resp.json().get("data", [])

    def _listar_todos_contatos_cache(self, max_paginas: int = 10) -> list[dict]:
        agora = time.time()
        if self._contatos_cache and (agora - self._contatos_cache_ts) < self._contatos_cache_ttl:
            return self._contatos_cache

        todos: list[dict] = []
        for pagina in range(1, max_paginas + 1):
            try:
                contatos = self.listar_contatos(pagina=pagina, limite=100)
            except Exception:
                logger.exception("Falha ao listar contatos do Bling (página %s)", pagina)
                break
            if not contatos:
                break
            todos.extend(contatos)
            if len(contatos) < 100:
                break

        if todos:
            self._contatos_cache = todos
            self._contatos_cache_ts = agora
        return todos

    def buscar_contato_id(self, documento: str = "", nome: str = "") -> Optional[int]:
        doc_limpo = "".join(ch for ch in (documento or "") if ch.isdigit())
        nome_norm = (nome or "").strip().lower()
        if not doc_limpo and not nome_norm:
            return None

        todos = self._listar_todos_contatos_cache()

        if doc_limpo:
            for c in todos:
                doc_c = "".join(ch for ch in (c.get("numeroDocumento") or "") if ch.isdigit())
                if doc_c and doc_c == doc_limpo:
                    return c.get("id")

        if nome_norm:
            for c in todos:
                if (c.get("nome") or "").strip().lower() == nome_norm:
                    return c.get("id")

        return None

    def criar_contato(self, nome: str, documento: str = "") -> int:
        doc_limpo = "".join(ch for ch in (documento or "") if ch.isdigit())
        nome_final = nome[:100]
        payload: dict[str, Any] = {
            "nome": nome_final,
            "tipo": "J" if len(doc_limpo) > 11 else "F",
            "situacao": "A",
        }
        if doc_limpo:
            payload["numeroDocumento"] = doc_limpo
        resp = self._request("POST", "/contatos", json=payload)
        criado = resp.json()
        contato = criado.get("data") or criado
        if self._contatos_cache:
            self._contatos_cache.append(
                {"id": contato.get("id"), "nome": nome_final, "numeroDocumento": doc_limpo}
            )
        return contato.get("id")

    # ------------------------------------------------------------------
    # Criação/baixa de lançamentos
    # ------------------------------------------------------------------
    def _resolver_contato(self, nome: str, documento: str, default_nome: str) -> dict:
        nome_final = (nome or default_nome).strip()[:100] or default_nome
        contato_id = self.buscar_contato_id(documento=documento, nome=nome_final)
        if not contato_id:
            try:
                contato_id = self.criar_contato(nome_final, documento)
            except httpx.HTTPStatusError as exc:
                texto = exc.response.text if exc.response is not None else ""
                if "já está cadastrado" in texto or "ja esta cadastrado" in texto.lower():
                    self._contatos_cache_ts = 0.0
                    contato_id = self.buscar_contato_id(documento=documento, nome=nome_final)
                    if not contato_id:
                        raise
                else:
                    raise
            else:
                time.sleep(2)
        return {"id": contato_id}

    def criar_conta_receber_avulsa(
        self,
        valor: float,
        vencimento: date,
        historico: str,
        nome_contato: str = "",
        documento_contato: str = "",
        situacao_baixada: bool = True,
        competencia: Optional[date] = None,
        categoria_id: Optional[str] = None,
        forma_pagamento_id: Optional[str] = None,
    ) -> dict:
        categoria_final = categoria_id or settings.bling_categoria_id_lancamento_credito
        payload: dict[str, Any] = {
            "vencimento": vencimento.isoformat(),
            "valor": valor,
            "historico": historico,
            "portador": {"id": settings.bling_conta_id_cora},
            "contato": self._resolver_contato(nome_contato, documento_contato, "Consumidor Final"),
            "categoria": {"id": categoria_final},
        }
        if competencia:
            payload["competencia"] = competencia.isoformat()
        if forma_pagamento_id:
            payload["formaPagamento"] = {"id": forma_pagamento_id}
        resp = self._request("POST", "/contas/receber", json=payload)
        criada = resp.json()
        if situacao_baixada:
            conta_id = (criada.get("data") or criada).get("id")
            if conta_id:
                time.sleep(3)
                self.baixar_conta_receber(
                    str(conta_id), vencimento, valor,
                    portador_id=settings.bling_conta_id_cora,
                    categoria_id=categoria_final,
                    historico=historico,
                    forma_pagamento_id=forma_pagamento_id,
                )
        return criada

    def criar_conta_pagar_avulsa(
        self,
        valor: float,
        vencimento: date,
        historico: str,
        nome_contato: str = "",
        documento_contato: str = "",
        situacao_baixada: bool = True,
        competencia: Optional[date] = None,
        categoria_id: Optional[str] = None,
        forma_pagamento_id: Optional[str] = None,
    ) -> dict:
        data_emissao = competencia or vencimento
        categoria_final = categoria_id or settings.bling_categoria_id_outros
        payload: dict[str, Any] = {
            "vencimento": vencimento.isoformat(),
            "dataEmissao": data_emissao.isoformat(),
            "competencia": data_emissao.isoformat(),
            "valor": valor,
            "historico": historico,
            "portador": {"id": settings.bling_conta_id_cora},
            "contato": self._resolver_contato(
                nome_contato, documento_contato, "Fornecedor nao identificado"
            ),
            "categoria": {"id": categoria_final},
        }
        if forma_pagamento_id:
            payload["formaPagamento"] = {"id": forma_pagamento_id}
        resp = self._request("POST", "/contas/pagar", json=payload)
        criada = resp.json()
        if situacao_baixada:
            conta_id = (criada.get("data") or criada).get("id")
            if conta_id:
                time.sleep(3)
                self.baixar_conta_pagar(
                    str(conta_id), vencimento, valor,
                    portador_id=settings.bling_conta_id_cora,
                    categoria_id=categoria_final,
                    historico=historico,
                    forma_pagamento_id=forma_pagamento_id,
                )
        return criada

    def _detalhe_conta(self, tipo_conta: str, conta_id: str) -> dict:
        resp = self._request("GET", f"/contas/{tipo_conta}/{conta_id}")
        return (resp.json() or {}).get("data", {})

    def baixar_conta_receber(
        self, conta_id: str, data_pagamento: date, valor_pago: float,
        portador_id: Optional[str] = None, categoria_id: Optional[str] = None,
        historico: str = "", forma_pagamento_id: Optional[str] = None,
    ) -> dict:
        if not categoria_id or not historico:
            detalhe = self._detalhe_conta("receber", conta_id)
            portador_id = portador_id or (detalhe.get("portador") or {}).get("id")
            categoria_id = categoria_id or (detalhe.get("categoria") or {}).get("id")
            historico = historico or detalhe.get("historico") or ""
        payload = {
            "data": data_pagamento.isoformat(),
            "usarDataVencimento": False,
            "portador": {"id": portador_id or settings.bling_conta_id_cora},
            "categoria": {"id": categoria_id or settings.bling_categoria_id_lancamento_credito},
            "historico": historico or "Baixa via conciliação Cora",
            "valorRecebido": valor_pago,
        }
        if forma_pagamento_id:
            payload["formaPagamento"] = {"id": forma_pagamento_id}
        resp = self._request("POST", f"/contas/receber/{conta_id}/baixar", json=payload)
        return resp.json()

    def baixar_conta_pagar(
        self, conta_id: str, data_pagamento: date, valor_pago: float,
        portador_id: Optional[str] = None, categoria_id: Optional[str] = None,
        historico: str = "", forma_pagamento_id: Optional[str] = None,
    ) -> dict:
        if not categoria_id or not historico:
            detalhe = self._detalhe_conta("pagar", conta_id)
            portador_id = portador_id or (detalhe.get("portador") or {}).get("id")
            categoria_id = categoria_id or (detalhe.get("categoria") or {}).get("id")
            historico = historico or detalhe.get("historico") or ""
        payload = {
            "data": data_pagamento.isoformat(),
            "usarDataVencimento": False,
            "portador": {"id": portador_id or settings.bling_conta_id_cora},
            "categoria": {"id": categoria_id or settings.bling_categoria_id_outros},
            "historico": historico or "Baixa via conciliação Cora",
            "valorRecebido": valor_pago,
        }
        if forma_pagamento_id:
            payload["formaPagamento"] = {"id": forma_pagamento_id}
        resp = self._request("POST", f"/contas/pagar/{conta_id}/baixar", json=payload)
        return resp.json()


bling_client = BlingClient()
