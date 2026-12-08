"""Middleware FastAPI: conciliacao Bling <-> Cora para a Calimax."""
import json
import logging
from datetime import date, datetime, timedelta
from typing import Optional
from app.clients.onedrive_client import onedrive_client

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from sqlmodel import select

from app.bootstrap import materializar_credenciais_cora
from app.clients.bling_client import bling_client
from app.clients.cora_client import cora_client
from app.config import settings
from app.database import get_session, init_db
from app.models import BlingToken, LedgerEntry
from app.ofx_generator import gerar_ofx
from app.scheduler import poll_bling_contas, poll_cora_extrato, start_scheduler

logging.basicConfig(level=settings.log_level)
logger = logging.getLogger("main")

app = FastAPI(title="Integracao Bling <-> Cora - Calimax")

_scheduler = None


@app.on_event("startup")
def _startup() -> None:
    materializar_credenciais_cora()
    init_db()
    global _scheduler
    _scheduler = start_scheduler()
    logger.info("Aplicacao iniciada.")


def _checar_poll_secret(x_poll_secret: Optional[str] = Header(default=None)) -> None:
    """Protege os endpoints /internal/* -- usados por um Cron Job externo
    (ex: Render Cron Jobs) para acordar o servico no plano Free (que dorme
    sem trafego) e para diagnostico manual. Sem essa checagem, qualquer um
    que descobrisse a URL poderia disparar polling ou ler/alterar dados."""
    if not settings.internal_poll_secret:
        # Sem segredo configurado: nao bloqueia (facilita rodar localmente
        # em dev), mas loga um aviso.
        logger.warning("INTERNAL_POLL_SECRET nao configurado -- endpoint interno sem protecao")
        return
    if x_poll_secret != settings.internal_poll_secret:
        raise HTTPException(status_code=401, detail="X-Poll-Secret invalido ou ausente")


# ----------------------------------------------------------------------
# Health check
# ----------------------------------------------------------------------
@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


# ----------------------------------------------------------------------
# Polling manual (mantido para diagnostico/uso pontual sob demanda -- o
# polling automatico por intervalo foi pausado, ver app/scheduler.py).
# ----------------------------------------------------------------------
@app.post("/internal/poll")
def internal_poll(_: None = Depends(_checar_poll_secret)) -> dict:
    try:
        poll_cora_extrato()
    except Exception:
        logger.exception("Falha no poll_cora_extrato via /internal/poll")
    try:
        poll_bling_contas()
    except Exception:
        logger.exception("Falha no poll_bling_contas via /internal/poll")
    return {"status": "poll executado"}


# ----------------------------------------------------------------------
# Forcar token do Bling (usado depois de gerar um novo authorization code
# manualmente e trocar por access/refresh token via curl -- ver
# LINKS-UTEIS.md)
# ----------------------------------------------------------------------
@app.post("/internal/bling-token")
def internal_bling_token(
    payload: dict, _: None = Depends(_checar_poll_secret)
) -> dict:
    access_token = payload.get("access_token")
    refresh_token = payload.get("refresh_token")
    if not access_token or not refresh_token:
        raise HTTPException(status_code=400, detail="access_token e refresh_token sao obrigatorios")

    with get_session() as session:
        token = session.get(BlingToken, 1)
        if token:
            token.access_token = access_token
            token.refresh_token = refresh_token
        else:
            token = BlingToken(id=1, access_token=access_token, refresh_token=refresh_token)
        session.add(token)
        session.commit()

    bling_client._access_token = access_token
    bling_client._refresh_token = refresh_token
    bling_client._expires_at = 0.0
    bling_client._db_carregado = True

    return {"status": "token atualizado"}


# ----------------------------------------------------------------------
# Proxy de diagnostico -- GET livre em qualquer caminho da API do Bling,
# usando nosso client ja autenticado. Essencial para depurar erros reais
# (status code + corpo da resposta) em vez de um 500 generico.
# ----------------------------------------------------------------------
@app.get("/internal/bling-debug/{caminho:path}")
def internal_bling_debug(caminho: str, _: None = Depends(_checar_poll_secret)) -> dict:
    try:
        resp = bling_client._request("GET", f"/{caminho}")
        return resp.json()
    except httpx.HTTPStatusError as exc:
        return {
            "erro": str(exc),
            "status_code": exc.response.status_code if exc.response is not None else None,
            "corpo_resposta": exc.response.text if exc.response is not None else None,
        }
    except Exception as exc:
        return {"erro": str(exc), "status_code": None, "corpo_resposta": None}


# ----------------------------------------------------------------------
# Diagnostico das formas de pagamento de cartao -- confere taxa/prazo/
# liquidacao automatica configurados no Bling (ver README/LINKS-UTEIS.md:
# atualmente sempre retorna 403, pois o app nao tem o escopo "Formas de
# pagamento" -- mantido aqui como prova/documentacao dessa limitacao).
# ----------------------------------------------------------------------
FORMAS_PAGAMENTO_CARTAO: dict[str, str] = {
    # Debito
    "10488493": "Cartao Debito Elo",
    "10488554": "Cartao Debito Elo - Link",
    "10488492": "Cartao Debito Master",
    "10488559": "Cartao Debito Master - Link",
    "4508995": "Cartao Debito Visa",
    "10488581": "Cartao Debito Visa - Link",
    # Credito 1x (a vista)
    "10488476": "Cartao Credito Elo 1x",
    "10488555": "Cartao Credito Elo 1x - Link",
    "10488467": "Cartao Credito Master 1x",
    "10488557": "Cartao Credito Master 1x - Link",
    "4508990": "Cartao Credito Visa 1x",
    "10488544": "Cartao Credito Visa 1x - Link",
    # Credito parcelado - Link
    "10488543": "Cartao Credito Elo 2x - Link",
    "10488556": "Cartao Credito Elo 3x - Link",
    "10488558": "Cartao Credito Master 2x - Link",
    "10488749": "Cartao Credito Master 3x - Link",
    "10488545": "Cartao Credito Visa 2x - Link",
    "10488546": "Cartao Credito Visa 3x - Link",
    # Credito parcelado - sem Link
    "10488780": "Cartao Credito Elo 2x",
    "10488796": "Cartao Credito Elo 3x",
    "10488805": "Cartao Credito Elo 4x",
    "10488468": "Cartao Credito Master 2x",
    "10488776": "Cartao Credito Master 3x",
    "10488777": "Cartao Credito Master 4x",
    "10488466": "Cartao Credito Visa 2x",
    "10488765": "Cartao Credito Visa 3x",
    "10488766": "Cartao Credito Visa 4x",
}


@app.get("/internal/formas-pagamento-status")
def internal_formas_pagamento_status(_: None = Depends(_checar_poll_secret)) -> dict:
    resultado = {}
    for fp_id, nome in FORMAS_PAGAMENTO_CARTAO.items():
        try:
            detalhe = bling_client.buscar_forma_pagamento(fp_id)
            resultado[fp_id] = {"nome": nome, "detalhe": detalhe}
        except httpx.HTTPStatusError as exc:
            resultado[fp_id] = {
                "nome": nome,
                "erro": str(exc),
                "status_code": exc.response.status_code if exc.response is not None else None,
                "corpo_resposta": exc.response.text if exc.response is not None else None,
            }
        except Exception as exc:
            resultado[fp_id] = {"nome": nome, "erro": str(exc)}
    return resultado


# ----------------------------------------------------------------------
# Gerador de OFX a partir do extrato da Cora -- ver app/ofx_generator.py.
#
# Fluxo atual (substitui o polling automatico por intervalo): 1x por dia
# este endpoint eh chamado pedindo o dia anterior (data_inicio=data_fim=
# ontem), o .ofx resultante eh salvo com o nome ja carimbado com a data
# (evita reimportar o mesmo intervalo duas vezes -- o Bling nao aceita
# ranges sobrepostos na Conciliacao Bancaria) e importado em Financeiro >
# Caixas e Bancos > [conta Banco Cora Calimax] > Conciliacao > Selecione
# um arquivo. La dentro o Bling ja: baixa contas a receber/pagar quando
# acha 1 match sem ambiguidade, suporta vincular 1 lancamento do banco a
# VARIAS contas ao mesmo tempo (cobre o caso Cielo -- soma de baixas de
# cartao batendo com 1 deposito) e permite criar um lancamento novo (com
# o historico combinado) pro que nao for identificado. Nao ha endpoint de
# API no Bling pra automatizar esse upload/conciliacao (confirmado no
# schema OpenAPI oficial) -- esse passo continua manual (ou assistido via
# Claude in Chrome, com o usuario ja logado).
#
# Parametros: passe data_inicio/data_fim (YYYY-MM-DD) para um intervalo
# exato (uso recomendado no fluxo diario). Sem eles, cai no comportamento
# antigo de "ultimos `dias` dias" (util so pra teste manual/pontual).
# ----------------------------------------------------------------------
@app.get("/internal/ofx-extrato-cora")
def internal_ofx_extrato_cora(
    dias: int = 7,
    data_inicio: Optional[str] = None,
    data_fim: Optional[str] = None,
    _: None = Depends(_checar_poll_secret),
) -> Response:
    if data_inicio and data_fim:
        try:
            inicio = datetime.strptime(data_inicio, "%Y-%m-%d").date()
            fim = datetime.strptime(data_fim, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="data_inicio/data_fim devem estar em YYYY-MM-DD")
    else:
        fim = date.today()
        inicio = fim - timedelta(days=dias)

    try:
        transacoes = cora_client.consultar_extrato(inicio, fim)
    except Exception as exc:
        logger.exception("Falha ao consultar extrato da Cora para gerar OFX")
        raise HTTPException(status_code=502, detail=f"Falha ao consultar extrato da Cora: {exc}")

    ofx_texto = gerar_ofx(transacoes, inicio, fim)
    nome_arquivo = f"extrato-cora-calimax-{inicio.isoformat()}-a-{fim.isoformat()}.ofx"
    return Response(
        content=ofx_texto,
        media_type="application/x-ofx",
        headers={"Content-Disposition": f'attachment; filename="{nome_arquivo}"'},
    )
# ----------------------------------------------------------------------
# Upload diário de OFX para o OneDrive — chamado por cron externo
# (cron-job.org) uma vez por dia, gerando o OFX do dia anterior e
# subindo direto para a pasta configurada no OneDrive.
# ----------------------------------------------------------------------
@app.post("/internal/ofx-daily-onedrive")
def internal_ofx_daily_onedrive(
    data_inicio: Optional[str] = None,
    data_fim: Optional[str] = None,
    _: None = Depends(_checar_poll_secret),
) -> dict:
    from app.ofx_generator import gerar_ofx

    if data_inicio and data_fim:
        try:
            inicio = datetime.strptime(data_inicio, "%Y-%m-%d").date()
            fim = datetime.strptime(data_fim, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="data_inicio/data_fim devem estar em YYYY-MM-DD")
    else:
        fim = (date.today() - timedelta(days=1))
        inicio = fim

    if not settings.onedrive_folder_id_calimax:
        raise HTTPException(status_code=500, detail="ONEDRIVE_FOLDER_ID_CALIMAX nao configurado")

    try:
        transacoes = cora_client.consultar_extrato(inicio, fim)
    except Exception as exc:
        logger.exception("Falha ao consultar extrato da Cora para OFX diário")
        raise HTTPException(status_code=502, detail=f"Falha ao consultar extrato: {exc}")

    ofx_texto = gerar_ofx(transacoes, inicio, fim)
    nome_arquivo = f"extrato-cora-calimax-{inicio.isoformat()}.ofx"

    try:
        result = onedrive_client.upload_arquivo(
            settings.onedrive_folder_id_calimax,
            nome_arquivo,
            ofx_texto.encode("utf-8"),
        )
        return {
            "status": "ok",
            "arquivo": result.get("name"),
            "tamanho": result.get("size"),
        }
    except Exception as exc:
        logger.exception("Falha ao fazer upload do OFX para OneDrive")
        raise HTTPException(status_code=502, detail=f"Falha no upload OneDrive: {exc}")

# ----------------------------------------------------------------------
# Ledger interno -- consulta e correcao manual
# ----------------------------------------------------------------------
@app.get("/ledger")
def listar_ledger(
    status: Optional[str] = None,
    origem: Optional[str] = None,
    limite: int = 200,
    _: None = Depends(_checar_poll_secret),
) -> list[dict]:
    with get_session() as session:
        stmt = select(LedgerEntry)
        if status:
            stmt = stmt.where(LedgerEntry.status == status)
        if origem:
            stmt = stmt.where(LedgerEntry.origem == origem)
        stmt = stmt.order_by(LedgerEntry.data_movimento.desc()).limit(limite)
        entradas = session.exec(stmt).all()
        return [e.model_dump() for e in entradas]


@app.post("/ledger/{entry_id}/desfazer-conciliacao")
def desfazer_conciliacao(entry_id: int, _: None = Depends(_checar_poll_secret)) -> dict:
    with get_session() as session:
        entry = session.get(LedgerEntry, entry_id)
        if not entry:
            raise HTTPException(status_code=404, detail="Lancamento nao encontrado")
        par = None
        if entry.matched_with_id:
            par = session.get(LedgerEntry, entry.matched_with_id)

        entry.status = "pendente"
        entry.matched_with_id = None
        session.add(entry)
        if par:
            par.status = "pendente"
            par.matched_with_id = None
            session.add(par)
        session.commit()
    return {"status": "conciliacao desfeita"}


@app.delete("/ledger/{entry_id}")
def deletar_ledger(entry_id: int, _: None = Depends(_checar_poll_secret)) -> dict:
    with get_session() as session:
        entry = session.get(LedgerEntry, entry_id)
        if not entry:
            raise HTTPException(status_code=404, detail="Lancamento nao encontrado")
        session.delete(entry)
        session.commit()
    return {"status": "lancamento removido"}


# ----------------------------------------------------------------------
# Webhooks -- o Bling so emite para pedido/produto/estoque/nota fiscal
# (nao ha webhook de financeiro). A Cora emite para eventos de boletos/
# pagamentos/transferencias iniciados via API -- um Pix avulso recebido
# nao dispara nada. Mantidos por compatibilidade; nao ha mais polling
# automatico por tras deles (ver app/scheduler.py), entao so tem efeito
# pratico se voce chamar poll_* manualmente/via /internal/poll.
# ----------------------------------------------------------------------
@app.post("/webhooks/bling")
async def webhook_bling(payload: dict) -> dict:
    logger.info("Webhook Bling recebido: %s", json.dumps(payload, default=str)[:500])
    try:
        poll_bling_contas()
    except Exception:
        logger.exception("Falha ao processar webhook do Bling")
    return {"status": "recebido"}


@app.post("/webhooks/cora")
async def webhook_cora(payload: dict) -> dict:
    logger.info("Webhook Cora recebido: %s", json.dumps(payload, default=str)[:500])
    try:
        poll_cora_extrato()
    except Exception:
        logger.exception("Falha ao processar webhook da Cora")
    return {"status": "recebido"}


# Cielo (Extrato Eletronico via API) -- ver app/cielo_routes.py
from app.cielo_routes import router as cielo_router  # noqa: E402
app.include_router(cielo_router)
