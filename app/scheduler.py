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
import json
import logging
import re
from datetime import date, datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from sqlmodel import select

from app.clients.bling_client import bling_client
from app.clients.cora_client import cora_client
from app.config import settings
from app.database import get_session
from app.models import LedgerEntry
from app.reconciliation import registrar_lancamento

logger = logging.getLogger("scheduler")

TOLERANCIA_VALOR = 0.01


def _to_datetime(value: str) -> datetime:
    value = value.replace("Z", "+00:00")
    value = re.sub(r"([+-]\d{2})$", r"\1:00", value)
    return datetime.fromisoformat(value).replace(tzinfo=None)


def _dump(raw: dict) -> str:
    return json.dumps(raw, default=str)[:4000]


def _de_conta_cora(conta: dict) -> bool:
    conta_contabil = conta.get("contaContabil") or {}
    return str(conta_contabil.get("id", "")) == str(settings.bling_conta_id_cora)


def _nomes_parecidos(a: str, b: str) -> bool:
    a = (a or "").strip().lower()
    b = (b or "").strip().lower()
    if not a or not b:
        return False
    return a in b or b in a


def poll_cora_extrato() -> None:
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

                ja_existe = session.exec(
                    select(LedgerEntry).where(
                        LedgerEntry.origem == "cora", LedgerEntry.origem_id == tx_id
                    )
                ).first()
                if ja_existe:
                    continue

                tipo = "entrada" if tx.get("type", "").upper() == "CREDIT" else "saida"
                valor = abs(float(tx.get("amount", 0))) / 100
                data_mov = _to_datetime(tx.get("date") or tx.get("createdAt"))
                transacao_info = tx.get("transaction", {}) or {}
                contraparte_nome = (transacao_info.get("counterParty") or {}).get("name", "")
                descricao = transacao_info.get("description") or contraparte_nome

                if tipo == "entrada":
                    _processar_credito_cora(
                        session, tx_id, valor, data_mov, descricao, contraparte_nome, tx
                    )
                else:
                    _processar_debito_cora(
                        session, tx_id, valor, data_mov, descricao, tx
                    )
            except Exception:
                logger.exception("Falha ao processar transação da Cora: %s", tx.get("id"))


def _processar_credito_cora(
    session, tx_id: str, valor: float, data_mov: datetime, descricao: str,
    contraparte_nome: str, raw: dict,
) -> None:
    try:
        abertas = [c for c in bling_client.listar_contas_receber_abertas() if _de_conta_cora(c)]
    except Exception:
        logger.exception("Falha ao listar contas a receber abertas do Bling")
        abertas = []

    exatos = [c for c in abertas if abs(float(c.get("valor", 0)) - valor) <= TOLERANCIA_VALOR]
    if len(exatos) > 1:
        exatos = [
            c for c in exatos
            if _nomes_parecidos(contraparte_nome, (c.get("contato") or {}).get("nome", ""))
        ]
    if len(exatos) == 1:
        if _baixar_e_registrar(
            session, "receber", exatos[0], tx_id, "entrada", valor, data_mov, descricao, raw
        ):
            return

    parciais = [
        c for c in abertas
        if float(c.get("valor", 0)) > valor + TOLERANCIA_VALOR
        and _nomes_parecidos(contraparte_nome, (c.get("contato") or {}).get("nome", ""))
    ]
    if len(parciais) == 1:
        if _baixar_e_registrar(
            session, "receber", parciais[0], tx_id, "entrada", valor, data_mov, descricao, raw
        ):
            return

    entry, status = registrar_lancamento(
        session, "cora", tx_id, "entrada", valor, data_mov, descricao, raw
    )
    if status == "sem_par":
        _criar_avulsa_nao_conciliada(entry, "entrada")


def _processar_debito_cora(
    session, tx_id: str, valor: float, data_mov: datetime, descricao: str, raw: dict,
) -> None:
    try:
        abertas = [c for c in bling_client.listar_contas_pagar_abertas() if _de_conta_cora(c)]
    except Exception:
        logger.exception("Falha ao listar contas a pagar abertas do Bling")
        abertas = []

    exatos = [c for c in abertas if abs(float(c.get("valor", 0)) - valor) <= TOLERANCIA_VALOR]
    if len(exatos) == 1:
        if _baixar_e_registrar(
            session, "pagar", exatos[0], tx_id, "saida", valor, data_mov, descricao, raw
        ):
            return

    entry, status = registrar_lancamento(
        session, "cora", tx_id, "saida", valor, data_mov, descricao, raw
    )
    if status == "sem_par":
        _criar_avulsa_nao_conciliada(entry, "saida")


def _baixar_e_registrar(
    session, tipo_conta: str, conta_bling: dict, tx_id: str, tipo: str, valor: float,
    data_mov: datetime, descricao: str, raw: dict,
) -> bool:
    try:
        if tipo_conta == "receber":
            bling_client.baixar_conta_receber(str(conta_bling["id"]), data_mov.date(), valor)
        else:
            bling_client.baixar_conta_pagar(str(conta_bling["id"]), data_mov.date(), valor)
        logger.info(
            "Baixa no Bling: conta a %s #%s, valor=%.2f (Cora#%s)",
            tipo_conta, conta_bling.get("id"), valor, tx_id,
        )
    except Exception:
        logger.exception(
            "Falha ao dar baixa na conta a %s #%s do Bling (Cora#%s)",
            tipo_conta, conta_bling.get("id"), tx_id,
        )
        return False

    entry_cora = LedgerEntry(
        origem="cora", origem_id=tx_id, tipo=tipo, valor=valor,
        data_movimento=data_mov, descricao=descricao,
        raw_payload=_dump(raw), status="conciliado",
    )
    entry_bling = LedgerEntry(
        origem="bling", origem_id=str(conta_bling["id"]), tipo=tipo,
        valor=float(conta_bling.get("valor", valor)), data_movimento=data_mov,
        descricao=conta_bling.get("historico", ""), raw_payload=_dump(conta_bling),
        status="conciliado",
    )
    session.add(entry_cora)
    session.add(entry_bling)
    session.commit()
    session.refresh(entry_cora)
    session.refresh(entry_bling)
    entry_cora.matched_with_id = entry_bling.id
    entry_bling.matched_with_id = entry_cora.id
    session.add(entry_cora)
    session.add(entry_bling)
    session.commit()
    return True


def _descrever_transacao_cora(raw: dict) -> str:
    """Monta um resumo legível dos dados da transação da Cora para colocar
    no histórico do lançamento no Bling: tipo de operação (Pix/boleto/
    transferência), beneficiário (inclusive em pagamento de boleto), a
    descrição/detalhamento opcional que a Cora pede ao pagar/transferir, e
    a categoria informada na Cora (se houver)."""
    transacao = raw.get("transaction") or {}
    tipo_op = transacao.get("type", "")
    contraparte = transacao.get("counterParty") or {}
    nome_cp = contraparte.get("name", "")
    doc_cp = contraparte.get("identity", "")
    descricao_cora = transacao.get("description", "")
    categoria = transacao.get("category") or {}
    categoria_txt = " / ".join(v for v in (categoria.get("main"), categoria.get("sub")) if v)

    partes = []
    if tipo_op:
        partes.append(f"Tipo Cora: {tipo_op}")
    if nome_cp:
        benef = f"Beneficiario: {nome_cp}"
        if doc_cp:
            benef += f" (doc. {doc_cp})"
        partes.append(benef)
    if descricao_cora:
        partes.append(f"Descricao na Cora: {descricao_cora}")
    if categoria_txt:
        partes.append(f"Categoria na Cora: {categoria_txt}")
    return " | ".join(partes)


def _criar_avulsa_nao_conciliada(entry, tipo: str) -> None:
    """Padrão combinado com o financeiro para débito (saída) sem par no
    Bling: categoria "Outros", tipo saída, e histórico com os dados da
    transação na Cora (beneficiário e detalhamento). Contato é reaproveitado
    do cadastro do Bling quando já existir; senão, lança só com o nome."""
    raw: dict = {}
    try:
        raw = json.loads(entry.raw_payload or "{}")
    except Exception:
        pass

    detalhe_cora = _descrever_transacao_cora(raw)
    historico = (
        f"[NAO CONCILIADO - gerado automaticamente a partir do extrato Cora "
        f"#{entry.origem_id}, sem lancamento previo correspondente no Bling] "
        f"{entry.descricao}" + (f" | {detalhe_cora}" if detalhe_cora else "")
    )[:200]

    contraparte = (raw.get("transaction") or {}).get("counterParty") or {}
    nome_contato = (contraparte.get("name") or entry.descricao or "").strip()[:60]
    documento_contato = contraparte.get("identity", "")

    try:
        if tipo == "entrada":
            bling_client.criar_conta_receber_avulsa(
                entry.valor,
                entry.data_movimento.date(),
                historico,
                nome_contato=nome_contato,
                documento_contato=documento_contato,
                situacao_baixada=True,
                competencia=entry.data_movimento.date(),
            )
        else:
            bling_client.criar_conta_pagar_avulsa(
                entry.valor,
                entry.data_movimento.date(),
                historico,
                nome_contato=nome_contato,
                documento_contato=documento_contato,
                situacao_baixada=True,
                competencia=entry.data_movimento.date(),
                categoria_id=settings.bling_categoria_id_outros,
            )
        logger.info("Criado lançamento avulso (não conciliado) no Bling para Cora#%s", entry.origem_id)
    except Exception:
        logger.exception("Falha ao criar lançamento avulso no Bling para Cora#%s", entry.origem_id)


def poll_bling_contas() -> None:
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
                if not _de_conta_cora(conta):
                    continue
                if conta.get("situacao") not in (2, "recebido", "3"):
                    continue
                registrar_lancamento(
                    session, "bling", str(conta["id"]), "entrada",
                    float(conta["valor"]),
                    _to_datetime(conta.get("dataAlteracao") or conta.get("vencimento")),
                    conta.get("historico", ""), conta,
                )
            except Exception:
                logger.exception("Falha ao processar conta a receber do Bling: %s", conta.get("id"))

        for conta in pagar:
            try:
                if not _de_conta_cora(conta):
                    continue
                if conta.get("situacao") not in (2, "pago", "3"):
                    continue
                registrar_lancamento(
                    session, "bling", str(conta["id"]), "saida",
                    float(conta["valor"]),
                    _to_datetime(conta.get("dataAlteracao") or conta.get("vencimento")),
                    conta.get("historico", ""), conta,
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
