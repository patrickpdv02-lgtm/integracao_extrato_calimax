"""Rotas de diagnostico da integracao Cielo (Extrato Eletronico via API).

Arquivo separado para nao mexer no resto do app/main.py: o main.py so faz
`app.include_router(cielo_router)`. Ver app/clients/cielo_client.py.
"""
import logging
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException

from app.clients.cielo_client import cielo_client
from app.config import settings

logger = logging.getLogger("cielo_routes")

router = APIRouter()


def _checar_poll_secret(x_poll_secret: Optional[str] = Header(default=None)) -> None:
    """Mesma protecao dos demais endpoints /internal/*."""
    if not settings.internal_poll_secret:
        logger.warning("INTERNAL_POLL_SECRET nao configurado -- endpoint interno sem protecao")
        return
    if x_poll_secret != settings.internal_poll_secret:
        raise HTTPException(status_code=401, detail="X-Poll-Secret invalido ou ausente")


@router.get("/internal/cielo-links")
def internal_cielo_links(
    data_inicio: Optional[str] = None,
    data_fim: Optional[str] = None,
    tipos: str = "3,4",
    baixar: bool = False,
    _: None = Depends(_checar_poll_secret),
) -> dict:
    """Gera os links temporarios dos arquivos EDI da Cielo (3=vendas,
    4=pagamentos). Com baixar=true baixa cada arquivo e mostra tamanho +
    primeiras linhas, so pra conferir autenticacao e layout."""
    try:
        if data_inicio and data_fim:
            inicio = datetime.strptime(data_inicio, "%Y-%m-%d").date()
            fim = datetime.strptime(data_fim, "%Y-%m-%d").date()
        else:
            fim = inicio = date.today() - timedelta(days=1)
        tipos_int = tuple(int(t) for t in tipos.split(",") if t.strip())
    except ValueError:
        raise HTTPException(status_code=400, detail="datas em YYYY-MM-DD e tipos como 3,4")

    try:
        resp = cielo_client.gerar_links(inicio, fim, tipos=tipos_int)
    except Exception as exc:
        logger.exception("Falha ao chamar a API da Cielo")
        raise HTTPException(
            status_code=502, detail=f"Falha ao chamar a Cielo: {type(exc).__name__}: {exc}"
        )

    if resp.status_code != 200:
        # 400 = campo/token ausente, 401 = HMAC/token invalido, 422 = datas/tipos
        raise HTTPException(
            status_code=502,
            detail={"cielo_status": resp.status_code, "corpo": resp.text[:500]},
        )

    saida = []
    for link in resp.json().get("links", []):
        item = {k: link.get(k) for k in ("fileType", "generationDate", "merchantCode", "duration")}
        if baixar and link.get("url"):
            arq = cielo_client.baixar(link["url"])
            item["http_status"] = arq.status_code
            item["bytes"] = len(arq.content)
            item["content_type"] = arq.headers.get("content-type")
            texto = arq.content.decode("latin-1", errors="replace")
            item["primeiras_linhas"] = [ln[:120] for ln in texto.splitlines()[:3]]
        else:
            item["url"] = link.get("url")
        saida.append(item)
    return {"periodo": [inicio.isoformat(), fim.isoformat()], "arquivos": saida}
