"""Preparação do ambiente em plataformas PaaS (Render, Railway, etc) onde
não há como simplesmente "subir" o certificado/chave da Cora para o disco
pelo painel — só variáveis de ambiente.

Se CORA_CERT_B64 / CORA_KEY_B64 estiverem preenchidas (conteúdo do arquivo
em base64), este módulo materializa os arquivos em CORA_CERT_PATH /
CORA_KEY_PATH no startup da aplicação.
"""
import base64
import logging
import os

from app.config import settings

logger = logging.getLogger("bootstrap")


def _materializar(caminho: str, conteudo_b64: str) -> None:
    os.makedirs(os.path.dirname(caminho) or ".", exist_ok=True)
    with open(caminho, "wb") as f:
        f.write(base64.b64decode(conteudo_b64))
    os.chmod(caminho, 0o600)


def materializar_credenciais_cora() -> None:
    if settings.cora_cert_b64 and not os.path.exists(settings.cora_cert_path):
        _materializar(settings.cora_cert_path, settings.cora_cert_b64)
        logger.info("Certificado da Cora gravado em %s", settings.cora_cert_path)

    if settings.cora_key_b64 and not os.path.exists(settings.cora_key_path):
        _materializar(settings.cora_key_path, settings.cora_key_b64)
        logger.info("Chave privada da Cora gravada em %s", settings.cora_key_path)
