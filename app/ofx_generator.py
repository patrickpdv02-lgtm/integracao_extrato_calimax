"""Gera um arquivo OFX (1.02, SGML) a partir das transacoes do extrato da
Cora, para importar manualmente na tela de Conciliacao Bancaria do Bling
(Financeiro > Caixas e Bancos > [conta] > Conciliacao > Selecione um
arquivo).

Por que isso existe: o Bling nao expoe NENHUM endpoint de API para
"Conciliacao Bancaria" nem para "Transferencia entre contas" (confirmado
vasculhando o schema OpenAPI oficial e o SDK da comunidade) -- sao recursos
so de interface, alimentados por upload manual de um arquivo OFX exportado
do banco. Como ja lemos o extrato da Cora via API (ver
app/clients/cora_client.py), geramos nos mesmos um OFX equivalente, exposto
via endpoint interno (ver /internal/ofx-extrato-cora em main.py), para que o
upload no Bling seja o unico passo manual restante -- e mesmo esse passo,
futuramente, pode ser automatizado via navegador quando o usuario ja
estiver logado (ver discussao sobre Claude in Chrome).

Formato: OFX 1.02 SGML (mais compativel/amplamente aceito que OFX 2.x/XML;
e o que a maioria dos manuais "como exportar OFX do meu banco" descreve, e
o formato que o Bling documenta aceitar na Conciliacao Bancaria).

Referencia do dialeto SGML: https://www.ofx.net/ (specs OFX 1.0.2/1.0.3).
"""
import re
from datetime import date, datetime
from typing import Any

# Codigo COMPE oficial da Cora Sociedade de Credito Direto S.A. e 403
# (ISPB 37880206) -- confirmado via busca (codigobanco.com.br/cora). Nao e
# estritamente necessario pro Bling aceitar o arquivo (ele nao valida esses
# campos contra um cadastro de bancos -- quem decide em qual conta
# financeira o arquivo e importado e o proprio usuario, na tela "Escolha a
# conta bancaria que deseja fazer a conciliacao"), mas usar o valor real
# evita estranhamento se alguem abrir o arquivo manualmente depois.
# ACCT_ID/BANK_ID so precisam ser consistentes entre execucoes.
BANK_ID = "403"
ACCT_ID = "CORACALIMAX"


def _fmt_data_hora(dt: datetime) -> str:
    """OFX usa AAAAMMDDHHMMSS (sem separadores)."""
    return dt.strftime("%Y%m%d%H%M%S")


def _fmt_data(d: date) -> str:
    return d.strftime("%Y%m%d")


def _to_datetime(value: str) -> datetime:
    """Mesma logica de app/scheduler.py:_to_datetime -- a Cora as vezes
    retorna o offset de fuso "curto" (ex: "+00" em vez de "+00:00"), que o
    datetime.fromisoformat do Python nao aceita. Reimplementada aqui (em
    vez de importar de scheduler.py) pra manter este modulo sem depender
    de app/scheduler.py -- ofx_generator.py precisa poder ser testado/usado
    de forma isolada."""
    value = value.replace("Z", "+00:00")
    value = re.sub(r"([+-]\d{2})$", r"\1:00", value)
    try:
        return datetime.fromisoformat(value).replace(tzinfo=None)
    except Exception:
        return datetime.utcnow()


def _sanitizar(texto: str) -> str:
    """SGML nao escapa entidades como XML -- mas o Bling (e a maioria dos
    parsers OFX 1.02) quebra com quebras de linha ou os caracteres
    reservados < e & dentro de um valor de tag. Achata tudo numa linha so
    e limita o tamanho (o padrao OFX recomenda ate 32 caracteres pra NAME,
    255 pra MEMO -- usamos 90 como meio-termo seguro observado em
    implementacoes reais)."""
    limpo = (texto or "").replace("\n", " ").replace("\r", " ")
    limpo = limpo.replace("&", "e").replace("<", "").replace(">", "")
    return limpo.strip()[:90] or "Sem descricao"


def _transacao_para_stmttrn(tx: dict) -> str:
    """Converte UMA transacao do extrato da Cora (mesmo shape usado em
    scheduler.py: poll_cora_extrato) num bloco <STMTTRN> do OFX.

    Reaproveita exatamente os mesmos campos que scheduler.py ja usa para
    idempotencia/matching (tx["id"], tx["type"], tx["amount"] em centavos,
    tx["date"]/tx["createdAt"], tx["transaction"]["counterParty"]["name"]),
    para que o FITID no OFX bata com o origem_id ja usado no nosso ledger --
    facilita rastrear/depurar depois."""
    tx_id = str(tx.get("id") or tx.get("transactionId"))
    tipo = "CREDIT" if (tx.get("type") or "").upper() == "CREDIT" else "DEBIT"
    valor = abs(float(tx.get("amount", 0))) / 100  # centavos -> reais
    if tipo == "DEBIT":
        valor = -valor

    data_str = tx.get("date") or tx.get("createdAt") or ""
    dt = _to_datetime(data_str) if data_str else datetime.utcnow()

    transacao_info = tx.get("transaction", {}) or {}
    contraparte_nome = (transacao_info.get("counterParty") or {}).get("name", "") or ""
    descricao_bruta = transacao_info.get("description") or ""
    nome_sanitizado = _sanitizar(contraparte_nome) if contraparte_nome.strip() else ""
    descricao_sanitizada = _sanitizar(descricao_bruta) if descricao_bruta.strip() else ""
            # Bling concatena NAME+MEMO na Conciliacao (campo Observacoes) -- Cora raramente traz descricao distinta do nome, entao repetir o mesmo texto nos dois campos duplicava (ou triplicava) o nome na tela.
    nome_final = nome_sanitizado or descricao_sanitizada or "Movimentacao Cora"
    descricao_e_distinta = nome_sanitizado and descricao_sanitizada and (descricao_sanitizada.upper() != nome_sanitizado.upper())
    memo_final = descricao_sanitizada if descricao_e_distinta else ""
    identidade_bruta = (transacao_info.get("counterParty") or {}).get("identity", "") or ""
    identidade_sanitizada = _sanitizar(identidade_bruta) if identidade_bruta.strip() else ""
    partes_memo = [p for p in [memo_final, ("CPF/CNPJ:" + identidade_sanitizada) if identidade_sanitizada else ""] if p]
    memo_final = " | ".join(partes_memo)

    linhas = [
        "<STMTTRN>",
        "<TRNTYPE>" + tipo,
        "<DTPOSTED>" + _fmt_data_hora(dt),
        "<TRNAMT>" + ("%.2f" % valor),
        "<FITID>" + tx_id,
        "<NAME>" + nome_final,
        "<MEMO>" + memo_final,
        "</STMTTRN>",
    ]
    return "\n".join(linhas)


def gerar_ofx(transacoes: list, data_inicio: date, data_fim: date) -> str:
    """Monta o arquivo OFX 1.02 SGML completo a partir da lista de
    transacoes da Cora (retorno de cora_client.consultar_extrato).

    Estrutura minima exigida por um parser OFX 1.02: cabecalho SGML (fora
    de <OFX>), <SIGNONMSGSRSV1> (resposta de "login" fake -- obrigatorio
    mesmo em arquivo gerado localmente, e parte do envelope do protocolo),
    <BANKMSGSRSV1><STMTTRNRS><STMTRS> com <BANKACCTFROM>, a lista de
    <STMTTRN> dentro de <BANKTRANLIST>, e <LEDGERBAL> (saldo -- somamos as
    transacoes do proprio lote como aproximacao, ja que nao e o saldo real
    da conta que importa aqui, e sim as movimentacoes)."""
    transacoes = transacoes or []  # Cora retorna None (nao []) quando nao ha transacoes no periodo (ex.: dias sem movimentacao); sem isso os loops abaixo estouram TypeError.
    agora = datetime.utcnow()
    saldo_lote = sum(
        (float(tx.get("amount", 0)) / 100) * (1 if (tx.get("type") or "").upper() == "CREDIT" else -1)
        for tx in transacoes
    )

    stmttrns = "\n".join(_transacao_para_stmttrn(tx) for tx in transacoes)

    linhas_cabecalho = [
        "OFXHEADER:100",
        "DATA:OFXSGML",
        "VERSION:102",
        "SECURITY:NONE",
        "ENCODING:USASCII",
        "CHARSET:1252",
        "COMPRESSION:NONE",
        "OLDFILEUID:NONE",
        "NEWFILEUID:NONE",
        "",
        "",
    ]
    cabecalho_sgml = "\n".join(linhas_cabecalho)

    linhas_corpo = [
        "<OFX>",
        "<SIGNONMSGSRSV1>",
        "<SONRS>",
        "<STATUS>",
        "<CODE>0",
        "<SEVERITY>INFO",
        "</STATUS>",
        "<DTSERVER>" + _fmt_data_hora(agora),
        "<LANGUAGE>POR",
        "</SONRS>",
        "</SIGNONMSGSRSV1>",
        "<BANKMSGSRSV1>",
        "<STMTTRNRS>",
        "<TRNUID>1",
        "<STATUS>",
        "<CODE>0",
        "<SEVERITY>INFO",
        "</STATUS>",
        "<STMTRS>",
        "<CURDEF>BRL",
        "<BANKACCTFROM>",
        "<BANKID>" + BANK_ID,
        "<ACCTID>" + ACCT_ID,
        "<ACCTTYPE>CHECKING",
        "</BANKACCTFROM>",
        "<BANKTRANLIST>",
        "<DTSTART>" + _fmt_data(data_inicio),
        "<DTEND>" + _fmt_data(data_fim),
        stmttrns,
        "</BANKTRANLIST>",
        "<LEDGERBAL>",
        "<BALAMT>" + ("%.2f" % saldo_lote),
        "<DTASOF>" + _fmt_data_hora(agora),
        "</LEDGERBAL>",
        "</STMTRS>",
        "</STMTTRNRS>",
        "</BANKMSGSRSV1>",
        "</OFX>",
        "",
    ]
    corpo = "\n".join(linhas_corpo)

    return cabecalho_sgml + corpo
