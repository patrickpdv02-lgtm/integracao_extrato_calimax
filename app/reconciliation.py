"""Lógica central de conciliação (matching) entre lançamentos Bling <-> Cora.

Regra de casamento (nesta ordem):
  1. valor idêntico (com tolerância de 1 centavo, por causa de arredondamento)
  2. data dentro da janela MATCH_WINDOW_DAYS
  3. mesmo "tipo" (entrada casa com entrada, saída com saída)
  4. ainda não conciliado (status == "pendente")

Se casar com exatamente 1 candidato -> concilia os dois lados.
Se casar com 0 -> cria o lado que falta (ver app/scheduler.py) para que o
  outro sistema também reflita o lançamento.
Se casar com >1 candidato -> marca como "erro" para revisão manual (evita
  concilição errada por ambiguidade, ex: duas notas do mesmo valor no
  mesmo dia).
"""
import json
import logging
from datetime import datetime, timedelta

from sqlmodel import Session, select

from app.config import settings
from app.models import LedgerEntry

logger = logging.getLogger("reconciliation")

TOLERANCIA_VALOR = 0.01


def _candidatos(session: Session, entry: LedgerEntry) -> list[LedgerEntry]:
    origem_oposta = "cora" if entry.origem == "bling" else "bling"
    janela = timedelta(days=settings.match_window_days)
    stmt = select(LedgerEntry).where(
        LedgerEntry.origem == origem_oposta,
        LedgerEntry.tipo == entry.tipo,
        LedgerEntry.status == "pendente",
    )
    resultado = session.exec(stmt).all()
    return [
        c
        for c in resultado
        if abs(c.valor - entry.valor) <= TOLERANCIA_VALOR
        and abs((c.data_movimento - entry.data_movimento)) <= janela
    ]


def tentar_conciliar(session: Session, entry: LedgerEntry) -> str:
    """Tenta casar `entry` (recém inserida) com o lado oposto já existente.

    Retorna: "conciliado" | "sem_par" | "ambiguo"
    """
    candidatos = _candidatos(session, entry)

    if len(candidatos) == 1:
        par = candidatos[0]
        entry.status = "conciliado"
        par.status = "conciliado"
        entry.matched_with_id = par.id
        session.add(entry)
        session.commit()
        session.refresh(entry)
        par.matched_with_id = entry.id
        session.add(par)
        session.commit()
        logger.info(
            "Conciliado: %s#%s <-> %s#%s (valor=%.2f)",
            entry.origem, entry.origem_id, par.origem, par.origem_id, entry.valor,
        )
        return "conciliado"

    if len(candidatos) == 0:
        return "sem_par"

    entry.status = "erro"
    session.add(entry)
    session.commit()
    logger.warning(
        "Ambiguidade ao conciliar %s#%s (valor=%.2f, data=%s): %d candidatos",
        entry.origem, entry.origem_id, entry.valor, entry.data_movimento, len(candidatos),
    )
    return "ambiguo"


def registrar_lancamento(
    session: Session,
    origem: str,
    origem_id: str,
    tipo: str,
    valor: float,
    data_movimento: datetime,
    descricao: str,
    raw_payload: dict,
) -> tuple[LedgerEntry, str]:
    """Insere um novo lançamento no ledger (se ainda não existir) e tenta
    conciliar imediatamente. Idempotente por (origem, origem_id)."""

    existente = session.exec(
        select(LedgerEntry).where(
            LedgerEntry.origem == origem, LedgerEntry.origem_id == origem_id
        )
    ).first()
    if existente:
        return existente, "ja_existia"

    entry = LedgerEntry(
        origem=origem,
        origem_id=origem_id,
        tipo=tipo,
        valor=valor,
        data_movimento=data_movimento,
        descricao=descricao,
        raw_payload=json.dumps(raw_payload, default=str)[:4000],
    )
    session.add(entry)
    session.commit()
    session.refresh(entry)

    status = tentar_conciliar(session, entry)
    return entry, status
