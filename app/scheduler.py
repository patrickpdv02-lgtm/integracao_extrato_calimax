"""Jobs de polling.

Por que polling e não só webhook?
- A Cora só notifica via webhook eventos de boletos/pagamentos/transferências
  INICIADOS PELA PRÓPRIA API. Um Pix recebido "avulso" (não gerado por um
  boleto emitido via API) não dispara webhook -> por isso lemos o extrato
  periodicamente, que é a fonte de verdade de tudo que entrou/saiu da conta.
- O Bling NÃO tem webhook para contas a pagar/receber (só para
  pedido/produto/estoque/nota fiscal). Lançamentos financeiros criados
  manualmente dentro do Bling só são vistos via polling das APIs de
  contas a pagar/receber.

O intervalo é definido em POLL_INTERVAL_MINUTES (.env).
"""
import logging
import re
from datetime import date, datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler

from app.clients.bling_client import bling_client
from app.clients.cora_client import cora_client
from app.config import settings
from app.database import get_session
from app.reconciliation import registrar_lancamento

logger = logging.getLogger("scheduler")


def _to_datetime(value: str) -> datetime:
    """Converte string ISO 8601 em datetime "naive" (sem timezone).

    A Cora às vezes retorna o offset de fuso "curto" (ex: "+00" em vez de
    "+00:00"), que o datetime.fromisoformat do Python não aceita — por isso
    normalizamos esse formato antes de fazer o parse."""
    value = value.replace("Z", "+00:00")
    value = re.sub(r"([+-]\d{2})$", r"\1:00", value)
    return datetime.fromisoformat(value).replace(tzinfo=None)


def poll_cora_extrato() -> None:
    """Lê o extrato da Cora dos últimos N dias e garante que cada
    transação tenha um lançamento correspondente no Bling."""
    fim = date.today()
    inicio = fim - timedelta(days=settings.match_window_days + 1)
    try:
        transacoes = cora_client.consultar_extrato(inicio, fim)
    except Exception:
        logger.exception("Falha ao consultar extrato da Cora")
        return

    with get_session() as session:
        for tx in transacoes:
            try:
                tx_id = str(tx.get("id") or tx.get("transactionId"))
                tipo = "entrada" if tx.get("type", "").upper() == "CREDIT" else "saida"
                valor = abs(float(tx.get("amount", 0))) / 100  # Cora retorna em centavos
                data_mov = _to_datetime(tx.get("date") or tx.get("createdAt"))
                # A descrição real vem aninhada em "transaction" (não no nível
                # raiz), e o nome da contraparte é "counterParty" (P
                # maiúsculo) — não "counterparty".
                transacao_info = tx.get("transaction", {}) or {}
                descricao = transacao_info.get("description") or transacao_info.get(
                    "counterParty", {}
                ).get("name", "")

                entry, status = registrar_lancamento(
                    session, "cora", tx_id, tipo, valor, data_mov, descricao, tx
                )

                if status == "sem_par":
                    _criar_contraparte_no_bling(entry)
            except Exception:
                logger.exception("Falha ao processar transação da Cora: %s", tx.get("id"))


def _criar_contraparte_no_bling(entry) -> None:
    """Cria no Bling o lançamento equivalente a uma transação que já
    aconteceu na Cora e ainda não tinha par (ex: Pix recebido direto,
    tarifa bancária, etc). Já entra baixado, pois o dinheiro já
    efetivamente entrou/saiu da conta."""
    historico = (
        f"[NAO CONCILIADO - gerado automaticamente a partir do extrato Cora "
        f"#{entry.origem_id}, sem lancamento previo correspondente no Bling] "
        f"{entry.descricao}"
    )[:200]
    try:
        if entry.tipo == "entrada":
            bling_client.criar_conta_receber_avulsa(
                entry.valor, entry.data_movimento.date(), historico, situacao_baixada=True
            )
        else:
            bling_client.criar_conta_pagar_avulsa(
                entry.valor, entry.data_movimento.date(), historico, situacao_baixada=True
            )
        logger.info("Criado lançamento espelho no Bling para Cora#%s", entry.origem_id)
    except Exception:
        logger.exception("Falha ao criar contraparte no Bling para Cora#%s", entry.origem_id)


def poll_bling_contas() -> None:
    """Lê contas a receber/pagar alteradas recentemente no Bling (não há
    webhook para esse recurso) e garante que exista o lançamento
    correspondente no ledger. Aqui só registramos contas já BAIXADAS
    (pagas/recebidas de fato), pois é isso que deve bater com o extrato
    da Cora — uma conta em aberto ainda não é um evento bancário."""
    desde = (date.today() - timedelta(days=settings.match_window_days + 1)).isoformat()

    with get_session() as session:
        try:
            receber = bling_client.listar_contas_receber(desde)
            pagar = bling_client.listar_contas_pagar(desde)
        except Exception:
            logger.exception("Falha ao consultar contas no Bling")
            return

        for conta in receber:
            try:
                if conta.get("situacao") not in (2, "recebido", "3"):  # ajustar conforme doc/situacao real
                    continue
                registrar_lancamento(
                    session,
                    "bling",
                    str(conta["id"]),
                    "entrada",
                    float(conta["valor"]),
                    _to_datetime(conta.get("dataAlteracao") or conta.get("vencimento")),
                    conta.get("historico", ""),
                    conta,
                )
            except Exception:
                logger.exception("Falha ao processar conta a receber do Bling: %s", conta.get("id"))

        for conta in pagar:
            try:
                if conta.get("situacao") not in (2, "pago", "3"):
                    continue
                registrar_lancamento(
                    session,
                    "bling",
                    str(conta["id"]),
                    "saida",
                    float(conta["valor"]),
                    _to_datetime(conta.get("dataAlteracao") or conta.get("vencimento")),
                    conta.get("historico", ""),
                    conta,
                )
            except Exception:
                logger.exception("Falha ao processar conta a pagar do Bling: %s", conta.get("id"))


def start_scheduler() -> BackgroundScheduler:
    scheduler = BackgroundScheduler()
    scheduler.add_job(
        poll_cora_extrato, "interval", minutes=settings.poll_interval_minutes, id="poll_cora"
    )
    scheduler.add_job(
        poll_bling_contas, "interval", minutes=settings.poll_interval_minutes, id="poll_bling"
    )
    scheduler.start()
    logger.info("Scheduler iniciado (intervalo=%smin)", settings.poll_interval_minutes)
    return scheduler
