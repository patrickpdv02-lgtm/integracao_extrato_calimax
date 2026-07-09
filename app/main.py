"""Middleware de conciliação bidirecional Bling <-> Cora.

Endpoints:
  POST /webhooks/bling  -> recebe eventos de nota fiscal/pedido do Bling
  POST /webhooks/cora   -> recebe eventos de status de boleto/pagamento da Cora
  GET  /health          -> healthcheck
  GET  /ledger          -> lista os lançamentos e status de conciliação (debug)

A automação em si (o "batimento" propriamente dito) roda em background via
APScheduler (app/scheduler.py), que faz polling do extrato da Cora e das
contas a pagar/receber do Bling — os webhooks aqui aceleram a reação a
eventos que os dois sistemas de fato notificam, mas não substituem o
polling (ver comentários em scheduler.py sobre as limitações de cada API).
"""
import hashlib
import hmac
import logging

from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel
from sqlmodel import select

from app.bootstrap import materializar_credenciais_cora
from app.clients.bling_client import bling_client
from app.config import settings
from app.database import get_session, init_db
from app.models import BlingToken, LedgerEntry, ProcessedEvent  # noqa: F401 (BlingToken precisa estar importado para o create_all registrar a tabela)
from app.scheduler import poll_bling_contas, poll_cora_extrato, start_scheduler

logging.basicConfig(level=settings.log_level)
logger = logging.getLogger("main")

app = FastAPI(title="Bling <-> Cora Sync")

_scheduler = None


@app.on_event("startup")
def on_startup() -> None:
    global _scheduler
    materializar_credenciais_cora()
    init_db()
    _scheduler = start_scheduler()


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/internal/poll")
def internal_poll(x_poll_secret: str = Header(default="")) -> dict:
    """Dispara os dois ciclos de polling manualmente.

    Existe para plataformas de deploy no plano gratuito (ex: Render Free),
    que "dormem" o serviço sem tráfego e derrubam o scheduler interno
    junto. Um Cron Job externo (gratuito) chama esse endpoint a cada poucos
    minutos para: (1) acordar o serviço e (2) garantir que o polling rode
    mesmo que o scheduler interno não tenha sobrevivido a um sono/reinício."""
    if settings.internal_poll_secret and x_poll_secret != settings.internal_poll_secret:
        raise HTTPException(status_code=401, detail="secret inválido")

    poll_cora_extrato()
    poll_bling_contas()
    return {"status": "polling executado"}


class BlingTokenIn(BaseModel):
    access_token: str
    refresh_token: str


@app.post("/internal/bling-token")
def forcar_token_bling(body: BlingTokenIn, x_poll_secret: str = Header(default="")) -> dict:
    """Grava manualmente o par access_token/refresh_token do Bling no banco.

    NÃO chama a API do Bling — só escreve no nosso banco o que você já tem.
    Existe porque a persistência em banco (ver BlingToken em models.py) sempre
    prioriza o valor salvo no banco sobre o .env/variáveis de ambiente. Se um
    token antigo/já usado ficou salvo no banco antes de uma nova autorização
    OAuth, colar o token novo só na variável de ambiente do Render NÃO é o
    suficiente — o banco continua "vencendo" e reenviando o token velho pro
    Bling (erro 400). Use este endpoint logo depois de qualquer nova troca de
    código OAuth para garantir que o banco fique sincronizado com o token
    válido mais recente."""
    if settings.internal_poll_secret and x_poll_secret != settings.internal_poll_secret:
        raise HTTPException(status_code=401, detail="secret inválido")

    from datetime import datetime

    with get_session() as session:
        token = session.get(BlingToken, 1)
        if token:
            token.access_token = body.access_token
            token.refresh_token = body.refresh_token
            token.updated_at = datetime.utcnow()
        else:
            token = BlingToken(
                id=1, access_token=body.access_token, refresh_token=body.refresh_token
            )
        session.add(token)
        session.commit()

    # Garante que a próxima chamada ao Bling use esse token na hora, sem
    # esperar o próximo restart do processo. IMPORTANTE: não zeramos
    # _expires_at aqui — isso forçaria um refresh imediato mesmo já tendo
    # um access_token válido em mãos, o que sob carga (várias transações
    # da Cora tentando criar contraparte ao mesmo tempo) já causou uma
    # rajada de tentativas de refresh e um 429 (rate limit) no Bling.
    # Assumimos que o access_token acabou de ser emitido e vale por mais
    # alguns minutos; se estiver errado, o retry automático em caso de 401
    # (ver _request) cobre o caso.
    from time import time as _time

    bling_client._access_token = body.access_token
    bling_client._refresh_token = body.refresh_token
    bling_client._expires_at = _time() + 300
    bling_client._proxima_tentativa_refresh = 0.0
    bling_client._db_carregado = True

    return {"status": "token gravado no banco"}


@app.get("/internal/bling-debug/{caminho:path}")
def bling_debug(caminho: str, request: Request, x_poll_secret: str = Header(default="")) -> dict:
    """Endpoint temporário de diagnóstico: encaminha um GET qualquer para a
    API do Bling (ex: /internal/bling-debug/contas/receber/123 ou
    /internal/bling-debug/contatos?pesquisa=foo), usando o client já
    autenticado. Encaminha também a query string (antes não encaminhava, o
    que fazia qualquer filtro de busca ser ignorado silenciosamente). Existe
    pra explorarmos o schema real de recursos sem precisar redeployar a cada
    tentativa. NÃO expor isso publicamente depois de terminar a investigação."""
    if settings.internal_poll_secret and x_poll_secret != settings.internal_poll_secret:
        raise HTTPException(status_code=401, detail="secret inválido")
    try:
        resp = bling_client._request("GET", f"/{caminho}", params=dict(request.query_params))
    except Exception as exc:
        # Expõe o erro real do Bling (código + corpo da resposta) em vez de
        # deixar virar um 500 genérico sem detalhe -- só pra este endpoint de
        # diagnóstico temporário.
        status = getattr(getattr(exc, "response", None), "status_code", None)
        body = getattr(getattr(exc, "response", None), "text", None)
        return {"erro": str(exc), "status_code": status, "corpo_resposta": body}
    return resp.json()


# IDs das formas de pagamento de cartão (Elo/Master/Visa x débito/crédito x
# parcelas x com-ou-sem link de pagamento), cadastradas aos poucos no Bling
# ao longo da conversa com o financeiro. Usado só pelo endpoint de
# diagnóstico abaixo -- conferir de uma vez só se cada uma está com
# taxas.aliquota, taxas.prazo e liquidação automática configurados certo,
# em vez de abrir uma por uma no Bling.
FORMAS_PAGAMENTO_CARTAO: dict[str, str] = {
    # Débito
    "10488493": "Cartão Débito Elo",
    "10488554": "Cartão Débito Elo - Link",
    "10488492": "Cartão Débito Master",
    "10488559": "Cartão Débito Master - Link",
    "4508995": "Cartão Débito Visa",
    "10488581": "Cartão Débito Visa - Link",
    # Crédito 1x (à vista)
    "10488476": "Cartão Crédito Elo 1x",
    "10488555": "Cartão Crédito Elo 1x - Link",
    "10488467": "Cartão Crédito Master 1x",
    "10488557": "Cartão Crédito Master 1x - Link",
    "4508990": "Cartão Crédito Visa 1x",
    "10488544": "Cartão Crédito Visa 1x - Link",
    # Crédito parcelado - Link
    "10488543": "Cartão Crédito Elo 2x - Link",
    "10488556": "Cartão Crédito Elo 3x - Link",
    "10488558": "Cartão Crédito Master 2x - Link",
    "10488749": "Cartão Crédito Master 3x - Link",
    "10488545": "Cartão Crédito Visa 2x - Link",
    "10488546": "Cartão Crédito Visa 3x - Link",
    # Crédito parcelado - sem Link
    "10488780": "Cartão Crédito Elo 2x",
    "10488796": "Cartão Crédito Elo 3x",
    "10488805": "Cartão Crédito Elo 4x",
    "10488468": "Cartão Crédito Master 2x",
    "10488776": "Cartão Crédito Master 3x",
    "10488777": "Cartão Crédito Master 4x",
    "10488466": "Cartão Crédito Visa 2x",
    "10488765": "Cartão Crédito Visa 3x",
    "10488766": "Cartão Crédito Visa 4x",
}


@app.get("/internal/formas-pagamento-status")
def formas_pagamento_status(x_poll_secret: str = Header(default="")) -> dict:
    """Diagnóstico temporário: consulta no Bling cada forma de pagamento de
    cartão cadastrada (ver FORMAS_PAGAMENTO_CARTAO acima) e devolve taxa,
    prazo e demais configuração de cada uma, pra conferir de uma vez só se
    estão certas -- em vez de abrir uma por uma no Bling. NÃO expor isso
    publicamente depois de terminar a investigação."""
    if settings.internal_poll_secret and x_poll_secret != settings.internal_poll_secret:
        raise HTTPException(status_code=401, detail="secret inválido")

    resultados = []
    for forma_id, nome_esperado in FORMAS_PAGAMENTO_CARTAO.items():
        try:
            dados = bling_client.buscar_forma_pagamento(forma_id)
            resultados.append(
                {
                    "id": forma_id,
                    "nome_esperado": nome_esperado,
                    "descricao_bling": dados.get("descricao"),
                    "situacao": dados.get("situacao"),
                    "condicao": dados.get("condicao"),
                    "taxas": dados.get("taxas"),
                    "dadosCartao": dados.get("dadosCartao"),
                }
            )
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            body = getattr(getattr(exc, "response", None), "text", None)
            resultados.append(
                {
                    "id": forma_id,
                    "nome_esperado": nome_esperado,
                    "erro": str(exc),
                    "status_code": status,
                    "corpo_resposta": body,
                }
            )

    return {"total": len(resultados), "formas": resultados}


@app.get("/ledger")
def listar_ledger(limit: int = 50) -> list[dict]:
    with get_session() as session:
        entries = session.exec(
            select(LedgerEntry).order_by(LedgerEntry.created_at.desc()).limit(limit)
        ).all()
        return [e.dict() for e in entries]


@app.post("/ledger/{entry_id}/desfazer-conciliacao")
def desfazer_conciliacao(entry_id: int) -> dict:
    """Desfaz um casamento incorreto entre dois lançamentos (Bling <-> Cora).

    Não mexe em nada no Bling nem na Cora — só reseta o status interno
    (volta os dois lados para "pendente"), para que a próxima rodada de
    polling tente casar de novo, ou para você intervir manualmente."""
    with get_session() as session:
        entry = session.get(LedgerEntry, entry_id)
        if not entry:
            raise HTTPException(status_code=404, detail="lançamento não encontrado")

        par = session.get(LedgerEntry, entry.matched_with_id) if entry.matched_with_id else None

        entry.status = "pendente"
        entry.matched_with_id = None
        session.add(entry)

        if par:
            par.status = "pendente"
            par.matched_with_id = None
            session.add(par)

        session.commit()
        return {
            "status": "desfeito",
            "entry_id": entry.id,
            "par_id": par.id if par else None,
        }


@app.delete("/ledger/{entry_id}")
def remover_lancamento(entry_id: int) -> dict:
    """Remove um lançamento do nosso ledger interno (não apaga nada no Bling
    ou na Cora — use isso quando um registro foi criado por engano e você já
    excluiu/corrigiu a contraparte real no Bling, para o sistema parar de
    tentar conciliar com ele."""
    with get_session() as session:
        entry = session.get(LedgerEntry, entry_id)
        if not entry:
            raise HTTPException(status_code=404, detail="lançamento não encontrado")

        if entry.matched_with_id:
            par = session.get(LedgerEntry, entry.matched_with_id)
            if par:
                par.status = "pendente"
                par.matched_with_id = None
                session.add(par)

        session.delete(entry)
        session.commit()
        return {"status": "removido", "entry_id": entry_id}


def _ja_processado(session, fonte: str, event_id: str) -> bool:
    existente = session.exec(
        select(ProcessedEvent).where(
            ProcessedEvent.fonte == fonte, ProcessedEvent.event_id == event_id
        )
    ).first()
    if existente:
        return True
    session.add(ProcessedEvent(fonte=fonte, event_id=event_id))
    session.commit()
    return False


# ----------------------------------------------------------------------
# Bling
# ----------------------------------------------------------------------
def _validar_assinatura_bling(body: bytes, assinatura: str) -> bool:
    if not settings.bling_webhook_secret:
        logger.warning("BLING_WEBHOOK_SECRET não configurado — pulando validação (INSEGURO)")
        return True
    esperado = "sha256=" + hmac.new(
        settings.bling_webhook_secret.encode(), body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(esperado, assinatura or "")


@app.post("/webhooks/bling")
async def webhook_bling(request: Request, x_bling_signature_256: str = Header(default="")):
    body = await request.body()
    if not _validar_assinatura_bling(body, x_bling_signature_256):
        raise HTTPException(status_code=401, detail="assinatura inválida")

    payload = await request.json()
    event_id = payload.get("eventId", "")
    evento = payload.get("event", "")

    with get_session() as session:
        if event_id and _ja_processado(session, "bling", event_id):
            return {"status": "duplicado_ignorado"}

    logger.info("Webhook Bling recebido: %s (eventId=%s)", evento, event_id)

    # Nota fiscal emitida geralmente cria uma conta a receber correspondente.
    # Disparamos um poll pontual das contas a receber para pegar esse
    # lançamento mais rápido do que esperar o próximo ciclo agendado.
    if evento.startswith("invoice."):
        poll_bling_contas()

    # Sempre responder 2xx rapidamente (Bling reenvia por até 3 dias em
    # caso contrário, e desativa o webhook após muitas falhas).
    return {"status": "recebido"}


# ----------------------------------------------------------------------
# Cora
# ----------------------------------------------------------------------
def _validar_assinatura_cora(body: bytes, assinatura: str) -> bool:
    if not settings.cora_webhook_secret:
        logger.warning("CORA_WEBHOOK_SECRET não configurado — pulando validação (INSEGURO)")
        return True
    esperado = hmac.new(
        settings.cora_webhook_secret.encode(), body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(esperado, assinatura or "")


@app.post("/webhooks/cora")
async def webhook_cora(request: Request, x_cora_signature: str = Header(default="")):
    body = await request.body()
    if not _validar_assinatura_cora(body, x_cora_signature):
        raise HTTPException(status_code=401, detail="assinatura inválida")

    payload = await request.json()
    event_id = str(payload.get("id", payload.get("eventId", "")))

    with get_session() as session:
        if event_id and _ja_processado(session, "cora", event_id):
            return {"status": "duplicado_ignorado"}

    logger.info("Webhook Cora recebido: %s", payload.get("event", payload))

    # Um boleto pago / pagamento concluído já vai aparecer no extrato no
    # próximo poll, mas disparamos um poll pontual para reduzir a latência
    # de conciliação.
    poll_cora_extrato()

    return {"status": "recebido"}
