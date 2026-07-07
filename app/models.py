"""Modelos de dados: ledger de conciliação + registro de eventos processados
(idempotência)."""
from datetime import datetime
from typing import Optional

from sqlmodel import Field, SQLModel


class LedgerEntry(SQLModel, table=True):
    """Representa UM lado (Bling ou Cora) de um lançamento financeiro.

    O casamento (matching) liga uma entrada Cora a uma entrada Bling através
    do campo `matched_with_id`. Uma entrada só é considerada "conciliada"
    quando os dois lados existem e apontam um para o outro.
    """

    id: Optional[int] = Field(default=None, primary_key=True)

    origem: str  # "bling" | "cora"
    origem_id: str = Field(index=True)  # id externo (idempotência)
    tipo: str  # "entrada" | "saida"
    valor: float
    data_movimento: datetime
    descricao: str = ""

    # status: pendente | conciliado | erro | ignorado
    status: str = "pendente"
    matched_with_id: Optional[int] = Field(default=None, foreign_key="ledgerentry.id")

    # payload bruto, útil para debug/auditoria
    raw_payload: str = ""

    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)


class ProcessedEvent(SQLModel, table=True):
    """Guarda eventId (Bling) / id de notificação (Cora) já processados,
    para garantir idempotência caso o mesmo webhook chegue duas vezes."""

    id: Optional[int] = Field(default=None, primary_key=True)
    fonte: str  # "bling" | "cora"
    event_id: str = Field(index=True, unique=True)
    created_at: datetime = Field(default_factory=datetime.utcnow)
