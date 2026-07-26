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
    # Categoria "Outras Despesas" (dentro de "Outros") usada nos lançamentos
    # de SAÍDA (débito) criados automaticamente a partir do extrato da Cora,
    # quando nenhuma conta a pagar correspondente é encontrada no Bling.
    # Pode ser trocada a qualquer momento via variável de ambiente no Render
    # (BLING_CATEGORIA_ID_OUTROS), sem precisar mexer no código.
    bling_categoria_id_outros: str = "14737273264"
    # Categoria usada em lançamentos de ENTRADA (crédito) criados
    # automaticamente a partir do extrato da Cora sem par no Bling.
    # "Lançamento a Identificar - Crédito" já existe no cadastro do Bling e
    # é exatamente esse caso de uso. Também pode ser trocada via env var
    # (BLING_CATEGORIA_ID_LANCAMENTO_CREDITO).
    bling_categoria_id_lancamento_credito: str = "14703845800"

    # Formas de pagamento cadastradas no Bling para a conta "Banco Cora
    # Calimax", usadas nos lançamentos avulsos criados a partir do extrato
    # da Cora. A Cora informa transaction.type = PIX | PAYMENT | TRANSFER |
    # FEE (ver docs/consulta-de-extrato); PAYMENT é usado tanto para
    # pagamento de boleto (débito) quanto para recebimento de boleto emitido
    # pela Calimax (crédito) -- por isso duas IDs de boleto diferentes.
    # Pix cobre também TRANSFER/FEE, únicas outras formas cadastradas no
    # Bling pra essa conta. Todas podem ser trocadas via env var no Render
    # sem redeploy.
    bling_forma_pagamento_id_boleto_receber: str = "9281428"
    bling_forma_pagamento_id_pix: str = "4868031"
    bling_forma_pagamento_id_boleto_pagar: str = "4868012"
    # "Débito Automático Calimax" -- usada especificamente quando a Cora
    # debita algo que JÁ TEM uma conta a pagar cadastrada e aberta no Bling
    # (ex: contas recorrentes/débito automático real, cadastradas na Cora
    # como TRANSFER). Diferente das formas acima (Pix/Boleto), que só
    # entram quando criamos uma conta avulsa do zero, sem par no Bling.
    bling_forma_pagamento_id_debito_automatico: str = "10488308"

    # Portadores (contas financeiras) "Cartão de Crédito" e "Cartão
    # Débito" no Bling -- usados como conta única tanto pra abertura
    # (venda no cartão, valor bruto) quanto pra baixa (valor líquido, já
    # calculado pelo próprio Bling via taxas.aliquota/prazo de cada forma
    # de pagamento + "Liquidação automática dos recebíveis" configurada em
    # cada uma). Substituem o modelo antigo "Cliente" (aberto) + "Cielo"
    # (baixa manual), que deixava sobrar saldo de taxa retida numa conta
    # separada.
    bling_portador_id_cartao_credito: str = "14889686986"
    bling_portador_id_cartao_debito: str = "14889444703"
    # Janela (em dias) usada pra somar baixas recentes dos portadores de
    # cartão acima quando um depósito real da Cielo aparece no extrato da
    # Cora -- a Cielo agrupa várias vendas baixadas no Bling num depósito
    # líquido só, por isso somamos as baixas pendentes da janela em vez de
    # exigir batida exata de uma única conta (ver
    # scheduler._tentar_conciliar_deposito_cartao).
    cartao_match_window_days: int = 3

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
    # Senha simples para o endpoint /internal/poll, usado por um Cron Job
    # externo (ex: Render Cron Jobs) para acordar o serviço no plano Free,
    # que "dorme" sem tráfego e mata o scheduler interno junto.
    internal_poll_secret: str = ""
    # OneDrive (Microsoft Graph API) — upload automático de OFX
    onedrive_client_id: str = ""
    onedrive_client_secret: str = ""
    onedrive_refresh_token: str = ""
    onedrive_folder_id_calimax: str = ""

settings = Settings()
