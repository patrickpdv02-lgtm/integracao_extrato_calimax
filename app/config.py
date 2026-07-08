"""Configuração central da aplicação, lida do .env."""
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Bling
    bling_client_id: str = ""
    bling_client_secret: str = ""
    bling_access_token: str = ""
    bling_refresh_token: str = ""
    bling_api_base: str = "https://api.bling.com.br/Api/v3"
    bling_webhook_secret: str = ""
    bling_conta_id_cora: str = ""

    # Cora
    cora_env: str = "stage"
    cora_client_id: str = ""
    cora_cert_path: str = "./certs/certificate.pem"
    cora_key_path: str = "./certs/private-key.key"
    # Alternativa para plataformas sem disco persistente/upload de arquivo
    # (ex: Render): cole o conteudo do .pem/.key em base64 nessas variaveis
    # e o app grava os arquivos em cora_cert_path/cora_key_path no startup.
    cora_cert_b64: str = ""
    cora_key_b64: str = ""
    cora_token_url: str = "https://matls-clients.api.stage.cora.com.br/token"
    cora_api_base: str = "https://api.stage.cora.com.br"
    cora_webhook_secret: str = ""
    cora_webhook_public_url: str = ""

    # App
    database_url: str = "sqlite:///./reconciliation.db"
    poll_interval_minutes: int = 10
    match_window_days: int = 2
    log_level: str = "INFO"
    internal_poll_secret: str = ""


settings = Settings()
