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
    """Converte string ISO 8601 em datetime "naive" (sem timezone).

    A Cora às vezes retorna o offset de fuso "curto" (ex: "+00" em vez de
    "+00:00"), que o datetime.fromisoformat do Python não aceita — por isso
    normalizamos esse formato antes de fazer o parse."""
    value = value.replace("Z", "+00:00")
    value = re.sub(r"([+-]\d{2})$", r"\1:00", value)
    return datetime.fromisoformat(value).replace(tzinfo=None)


def _dump(raw: dict) -> str:
    return json.dumps(raw, default=str)[:4000]


def _de_conta_cora(conta: dict) -> bool:
    """True se o lançamento pertence à conta contábil configurada (Banco
    Cora Calimax). Os boletos da Calimax nascem e são baixados numa conta
    separada dentro do Bling ("Bling Conta") — filtrar por contaContabil já
    exclui esses boletos automaticamente, sem precisar identificá-los um a
    um."""
    conta_contabil = conta.get("contaContabil") or {}
    return str(conta_contabil.get("id", "")) == str(settings.bling_conta_id_cora)


def _de_conta_cartao(conta: dict) -> bool:
    """True se o lançamento pertence a um dos portadores de cartão
    (Crédito ou Débito) -- vendas no cartão, baixadas automaticamente pelo
    Bling (taxa e prazo já configurados em cada forma de pagamento). Ver
    _tentar_conciliar_deposito_cartao: um depósito real da Cielo na Cora
    normalmente é a SOMA de várias dessas baixas, não uma batida 1 pra 1."""
    conta_contabil = conta.get("contaContabil") or {}
    portador_id = str(conta_contabil.get("id", ""))
    return portador_id in (
        settings.bling_portador_id_cartao_credito,
        settings.bling_portador_id_cartao_debito,
    )


def _e_entrada_cartao(entry: LedgerEntry) -> bool:
    """True se um LedgerEntry (origem="bling") corresponde a uma baixa de
    cartão (Crédito ou Débito) -- inspeciona o raw_payload salvo (o JSON
    original da conta) porque o ledger não guarda o portador como campo
    próprio."""
    try:
        raw = json.loads(entry.raw_payload or "{}")
    except Exception:
        return False
    portador_id = str((raw.get("contaContabil") or {}).get("id", ""))
    return portador_id in (
        settings.bling_portador_id_cartao_credito,
        settings.bling_portador_id_cartao_debito,
    )


def _nomes_parecidos(a: str, b: str) -> bool:
    a = (a or "").strip().lower()
    b = (b or "").strip().lower()
    if not a or not b:
        return False
    return a in b or b in a


def poll_cora_extrato() -> None:
    """Lê o extrato da Cora dos últimos N dias.

    Fluxo (definido junto com o financeiro da Calimax):
    - Crédito (dinheiro entrando na Cora, ex: Pix recebido): normalmente
      NÃO existe ainda no Bling (só descobrimos o que é ao ler o extrato).
      Tentamos, nesta ordem: (1) dar baixa numa conta a receber ABERTA que
      bata no valor (baixa pode ser parcial, se o valor recebido for menor
      que o total da conta); (2) casar com algo que o Bling já lançou
      automaticamente (ex: transferência interna Bling Conta -> Cora
      Calimax, que já nasce baixada nos dois lados). REGRA FIXA (combinada
      com o financeiro da Calimax): o app NUNCA cria uma conta a receber a
      partir de um lançamento da Cora -- no máximo dá baixa numa conta que
      já existe no Bling, e só quando o match é único e sem ambiguidade. Se
      houver mais de uma conta aberta com o mesmo valor/cliente (ex: NFs
      diferentes) ou nenhuma bater, o lançamento fica marcado como
      "não identificado" (pendente no ledger, sem nenhuma ação no Bling)
      para revisão manual.
    - Débito (dinheiro saindo da Cora, ex: pagamento a fornecedor/
      funcionário): tentamos casar com uma conta a pagar (aberta ou já
      baixada) do Bling. Se não achar nada, criamos automaticamente no
      Bling já baixada — o ajuste de categoria é feito manualmente depois,
      direto no Bling.
    """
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
                valor = abs(float(tx.get("amount", 0))) / 100  # Cora retorna em centavos
                data_mov = _to_datetime(tx.get("date") or tx.get("createdAt"))
                # A descrição real vem aninhada em "transaction" (não no nível
                # raiz), e o nome da contraparte é "counterParty" (P
                # maiúsculo) — não "counterparty".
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

    # 1. Match exato de valor -> baixa total. Se houver mais de um candidato
    # com o mesmo valor, tenta desempatar pelo nome do contato; se
    # continuar ambíguo, NÃO arrisca escolher errado — cai pro próximo passo.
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

    # 2. Sem match exato: tenta achar candidato pra BAIXA PARCIAL (valor da
    # conta aberta maior que o valor recebido agora). Só faz isso se restar
    # exatamente 1 candidato razoável (valor maior + nome parecido).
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

    # 2.5. Tenta casar com a SOMA de baixas de cartão (Crédito/Débito) já
    # registradas no ledger via poll_bling_contas. A Cielo agrupa várias
    # vendas baixadas no mesmo período num depósito líquido só -- por isso
    # somamos os candidatos pendentes da janela em vez de exigir batida
    # exata de 1 conta (ver _tentar_conciliar_deposito_cartao). O valor de
    # cada baixa já vem líquido (taxa descontada pelo próprio Bling, via
    # taxas.aliquota/prazo + liquidação automática configurados em cada
    # forma de pagamento), então não recalculamos taxa nenhuma aqui.
    if _tentar_conciliar_deposito_cartao(session, tx_id, valor, data_mov, descricao, raw):
        return

    # 3. Sem candidato em aberto: tenta casar com algo que o Bling já
    # lançou automaticamente (ex: transferência Bling Conta -> Cora
    # Calimax, que já nasce baixada nos dois lados dentro do Bling).
    # REGRA FIXA: nunca cria conta a receber a partir de lançamento da
    # Cora. Se não achar par (status "sem_par", inclusive nos casos
    # ambíguos dos passos 1/2 acima, ex: mesmo valor/cliente com NF
    # diferente), o lançamento só fica registrado no ledger como
    # pendente ("não identificado") -- nenhuma ação é feita no Bling.
    registrar_lancamento(session, "cora", tx_id, "entrada", valor, data_mov, descricao, raw)


def _tentar_conciliar_deposito_cartao(
    session, tx_id: str, valor: float, data_mov: datetime, descricao: str, raw: dict,
) -> bool:
    """Tenta casar um depósito da Cielo na Cora com a SOMA de várias baixas
    de cartão (portadores Cartão de Crédito/Débito) já registradas no
    nosso ledger como "bling" pendente (ver poll_bling_contas, que também
    varre esses dois portadores além do Banco Cora Calimax). Retorna True
    se conciliou.

    Simples de propósito: soma TODOS os candidatos pendentes dentro da
    janela (CARTAO_MATCH_WINDOW_DAYS), sem tentar achar uma combinação/
    subconjunto -- a suposição é que a janela é curta o bastante (poucos
    dias) pra que tudo que está pendente ali pertença ao mesmo lote de
    liquidação da Cielo. Se a soma não bater exato, não faz nada (cai pro
    fluxo normal) -- evita conciliar errado por ambiguidade."""
    janela = timedelta(days=settings.cartao_match_window_days)
    candidatos = session.exec(
        select(LedgerEntry).where(
            LedgerEntry.origem == "bling",
            LedgerEntry.tipo == "entrada",
            LedgerEntry.status == "pendente",
        )
    ).all()
    candidatos = [
        c for c in candidatos
        if abs(c.data_movimento - data_mov) <= janela and _e_entrada_cartao(c)
    ]
    if not candidatos:
        return False

    soma = sum(c.valor for c in candidatos)
    if abs(soma - valor) > TOLERANCIA_VALOR:
        return False

    entry_cora = LedgerEntry(
        origem="cora", origem_id=tx_id, tipo="entrada", valor=valor,
        data_movimento=data_mov, descricao=descricao,
        raw_payload=_dump(raw), status="conciliado",
    )
    session.add(entry_cora)
    session.commit()
    session.refresh(entry_cora)

    for c in candidatos:
        c.status = "conciliado"
        c.matched_with_id = entry_cora.id
        session.add(c)
    entry_cora.matched_with_id = candidatos[0].id
    session.add(entry_cora)
    session.commit()

    logger.info(
        "Depósito cartão conciliado: Cora#%s (valor=%.2f) <-> %d baixas Bling (soma=%.2f)",
        tx_id, valor, len(candidatos), soma,
    )
    return True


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

    # Sem candidato em aberto (ou ambíguo): tenta casar com uma conta a
    # pagar já baixada no Bling (ex: financeiro já marcou como paga por lá).
    entry, status = registrar_lancamento(
        session, "cora", tx_id, "saida", valor, data_mov, descricao, raw
    )
    if status == "sem_par":
        # Cria automaticamente no Bling já baixada -- o ajuste de categoria
        # é feito manualmente depois, direto no Bling (combinado com o
        # financeiro da Calimax).
        _criar_avulsa_nao_conciliada(entry, "saida")


def _baixar_e_registrar(
    session, tipo_conta: str, conta_bling: dict, tx_id: str, tipo: str, valor: float,
    data_mov: datetime, descricao: str, raw: dict,
) -> bool:
    """Dá baixa (total ou parcial) numa conta do Bling já existente e
    registra os dois lados do ledger já conciliados entre si. Retorna True
    se deu certo.

    Para conta a pagar: manda formaPagamento="Débito Automático Calimax"
    (combinado com o financeiro) -- esse forma de pagamento é reservado
    especificamente pra esse caso (conta a pagar JÁ CADASTRADA no Bling que
    bate com um débito da Cora), diferente do Pix/Boleto usados quando
    criamos uma conta avulsa do zero (ver _forma_pagamento_id)."""
    try:
        if tipo_conta == "receber":
            bling_client.baixar_conta_receber(str(conta_bling["id"]), data_mov.date(), valor)
        else:
            bling_client.baixar_conta_pagar(
                str(conta_bling["id"]), data_mov.date(), valor,
                forma_pagamento_id=settings.bling_forma_pagamento_id_debito_automatico,
            )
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


def _criar_avulsa_nao_conciliada(entry, tipo: str) -> None:
    """Cria no Bling o lançamento equivalente a uma transação que já
    aconteceu na Cora e não achou nenhum par (nem em aberto, nem já
    lançado). Já entra baixado, pois o dinheiro já efetivamente entrou/saiu
    da conta. Competência: entrada = data da venda (usamos a data do
    movimento como aproximação, pois a Cora não informa a venda original);
    saída = data do pagamento (a própria data do movimento).

    Padrão combinado com o financeiro para débito (saída) sem par no Bling:
    categoria "Outros", tipo saída, e histórico com os dados da transação
    na Cora (inclusive beneficiário e o detalhamento opcional que a Cora
    pede ao pagar/transferir). O contato é reaproveitado do cadastro do
    Bling quando já existir (ver BlingClient._resolver_contato); senão,
    lança só com o nome."""
    # O payload completo salvo no ledger (raw_payload) é a própria transação
    # da Cora -- extraímos dele o beneficiário/documento e os detalhes extra
    # em vez de guardar em outro lugar, pra não precisar mudar o schema do
    # ledger.
    raw: dict = {}
    try:
        raw = json.loads(entry.raw_payload or "{}")
    except Exception:
        pass

    contraparte = (raw.get("transaction") or {}).get("counterParty") or {}
    nome_contato = (contraparte.get("name") or entry.descricao or "").strip()[:60]
    documento_contato = contraparte.get("identity", "")
    forma_pagamento_id = _forma_pagamento_id(raw, tipo)

    # Histórico enxuto (pedido do financeiro -- a versão anterior, com todos
    # os detalhes extra da transação da Cora, ficava grande demais e difícil
    # de ler na listagem do Bling). Sem o prefixo "NAO CONCILIADO": o
    # financeiro tira manualmente esse texto do histórico quando identifica
    # o lançamento, e um prefixo fixo só atrapalharia essa edição. Mantém só
    # o código da transação da Cora (útil pra achar duplicata/rastrear a
    # origem), nome do cliente/credor e o tipo de pagamento. O detalhamento
    # completo continua disponível no raw_payload salvo no ledger.
    tipo_pagamento_legivel = _tipo_pagamento_legivel(raw)
    historico = (
        f"Gerado automaticamente #{entry.origem_id} - "
        f"{nome_contato or 'Sem nome'} - {tipo_pagamento_legivel}"
    )[:200]

    try:
        if tipo == "entrada":
            bling_client.criar_conta_receber_avulsa(
                entry.valor,
                entry.data_movimento.date(),
                historico,
                nome_contato=nome_contato,
                documento_contato=documento_contato,
                situacao_baixada=False,
                competencia=entry.data_movimento.date(),
                forma_pagamento_id=forma_pagamento_id,
            )
        else:
            bling_client.criar_conta_pagar_avulsa(
                entry.valor,
                entry.data_movimento.date(),
                historico,
                nome_contato=nome_contato,
                documento_contato=documento_contato,
                situacao_baixada=False,
                competencia=entry.data_movimento.date(),
                categoria_id=settings.bling_categoria_id_outros,
                forma_pagamento_id=forma_pagamento_id,
            )
        logger.info("Criado lançamento avulso (não conciliado) no Bling para Cora#%s", entry.origem_id)
    except Exception:
        logger.exception("Falha ao criar lançamento avulso no Bling para Cora#%s", entry.origem_id)


def _tipo_pagamento_legivel(raw: dict) -> str:
    """Label curto e legível do transaction.type real da Cora, usado só no
    histórico enxuto do lançamento avulso (ver _criar_avulsa_nao_conciliada).
    Mesmo enum de _forma_pagamento_id (PIX | PAYMENT | TRANSFER | FEE)."""
    tipo_op = ((raw.get("transaction") or {}).get("type") or "").strip().upper()
    return {
        "PIX": "Pix",
        "PAYMENT": "Boleto",
        "TRANSFER": "Transferencia",
        "FEE": "Tarifa",
    }.get(tipo_op, tipo_op or "N/D")


def _forma_pagamento_id(raw: dict, tipo: str) -> str:
    """Decide a forma de pagamento (Bling) a partir do transaction.type real
    da Cora. Enum confirmado na doc oficial da Cora (consulta-de-extrato):
    PIX | PAYMENT | TRANSFER | FEE. "PAYMENT" é usado tanto pra pagamento de
    boleto (débito) quanto pra recebimento de boleto emitido pela Calimax
    (crédito) -- por isso duas IDs de boleto diferentes conforme o sentido.
    TRANSFER/FEE não têm forma de pagamento própria cadastrada no Bling
    pra essa conta, então caem no Pix (única outra forma cadastrada).

    NOTA: isso só é usado no caminho de CRIAÇÃO de avulsa (sem conta
    correspondente no Bling). Quando existe conta a pagar já cadastrada
    (ex: débito automático de contas recorrentes), o caminho é outro -- ver
    _baixar_e_registrar, que usa "Débito Automático Calimax" nesse caso."""
    tipo_op = ((raw.get("transaction") or {}).get("type") or "").strip().upper()
    eh_boleto = tipo_op == "PAYMENT"
    if tipo == "entrada":
        return (
            settings.bling_forma_pagamento_id_boleto_receber
            if eh_boleto
            else settings.bling_forma_pagamento_id_pix
        )
    return (
        settings.bling_forma_pagamento_id_boleto_pagar
        if eh_boleto
        else settings.bling_forma_pagamento_id_pix
    )


def poll_bling_contas() -> None:
    """Lê contas a receber/pagar BAIXADAS recentemente no Bling, filtradas
    pela conta contábil "Banco Cora Calimax" OU pelos portadores de cartão
    (Crédito/Débito) -- não há webhook pra esse recurso, por isso o
    polling. Serve como pool de candidatos pro caso em que o Bling já
    lançou e baixou algo automaticamente antes do extrato da Cora
    confirmar: (a) transferência interna Bling Conta -> Cora Calimax, que
    já nasce baixada nos dois lados dentro do Bling; (b) vendas no cartão,
    baixadas automaticamente pelo Bling (taxa/prazo configurados em cada
    forma de pagamento) -- essas viram candidatas à conciliação por SOMA
    contra um depósito real da Cielo (ver
    _processar_credito_cora / _tentar_conciliar_deposito_cartao)."""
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
                if not (_de_conta_cora(conta) or _de_conta_cartao(conta)):
                    continue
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
                if not _de_conta_cora(conta):
                    continue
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
    """Polling automatico (a cada poll_interval_minutes) PAUSADO.

    A partir de agora a conciliacao roda 1x por dia, via OFX importado na
    tela nativa de Conciliacao Bancaria do Bling (ver
    /internal/ofx-extrato-cora em main.py). La dentro o Bling ja baixa
    contas a receber/pagar identificadas sem ambiguidade e suporta
    vincular 1 lancamento do banco a VARIAS contas ao mesmo tempo (cobre o
    caso Cielo -- soma de baixas de cartao batendo com 1 deposito), alem
    de permitir criar um lancamento novo pro que nao for identificado.

    Manter poll_cora_extrato/poll_bling_contas rodando em paralelo por
    intervalo processaria a mesma transacao da Cora duas vezes (uma via
    API aqui, outra via OFX no Bling) e duplicaria lancamentos -- por isso
    elas ficam disponiveis so sob demanda, via POST /internal/poll.
    """
    scheduler = BackgroundScheduler()
    scheduler.start()
    logger.info("Scheduler iniciado sem jobs automaticos (fluxo diario via OFX)")
    return scheduler
