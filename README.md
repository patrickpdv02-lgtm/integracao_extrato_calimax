# Bling <-> Cora Sync

Middleware que concilia automaticamente os lançamentos financeiros do Bling
com o extrato da conta corrente Cora, nos dois sentidos.

## Como funciona (arquitetura)

Não dá para depender só de webhooks, porque nenhuma das duas APIs cobre 100%
dos casos sozinha:

- **Bling não tem webhook de financeiro.** Os recursos com webhook são
  `order`, `product`, `stock`, `virtual_stock`, `product_supplier`,
  `invoice`, `consumer_invoice` — não existe `account_payable` /
  `account_receivable`. Então lançamentos de contas a pagar/receber só são
  vistos via **polling** das APIs `GET /contas/receber` e `GET /contas/pagar`.
- **A Cora só dispara webhook para boletos/pagamentos/transferências
  iniciados pela própria API.** Um Pix recebido avulso, TED recebida,
  tarifa cobrada etc. não geram webhook — só aparecem no **extrato**
  (`GET /bank-statement/statement`). Por isso o extrato é lido
  periodicamente e é a fonte de verdade do que realmente aconteceu na conta.

Por isso o desenho é híbrido:

| Direção | Mecanismo primário | Por quê |
|---|---|---|
| Cora -> Bling | Polling do extrato (a cada `POLL_INTERVAL_MINUTES`) + webhook da Cora acelera a reação | webhook da Cora não cobre tudo |
| Bling -> Cora | Polling de contas a pagar/receber + webhook `invoice.*` acelera a reação | Bling não tem webhook de financeiro |

Fluxo de conciliação (`app/reconciliation.py`):

1. Cada lançamento (de qualquer lado) entra num ledger local (`LedgerEntry`).
2. Ao chegar um novo lançamento, o sistema procura no lado oposto um
   candidato com **mesmo valor** (tolerância de R$ 0,01), **mesmo tipo**
   (entrada/saída) e **data dentro da janela** `MATCH_WINDOW_DAYS`.
3. 1 candidato -> concilia os dois (`status = conciliado`).
4. 0 candidatos -> cria automaticamente o lançamento que falta no outro
   sistema (ex: Pix recebido na Cora sem conta a receber no Bling gera uma
   conta a receber avulsa já baixada no Bling).
5. Mais de 1 candidato -> marca como `erro` para revisão manual, em vez de
   arriscar casar errado (ex: duas notas do mesmo valor no mesmo dia).

Idempotência: cada evento de webhook (`eventId` do Bling / `id` da Cora) e
cada lançamento (`origem` + `origem_id`) são únicos no banco, então
reprocessar o mesmo evento não duplica nada — inclusive porque tanto Bling
quanto Cora podem reenviar webhooks e não garantem ordem de entrega.

## Setup

### 1. Credenciais Bling (OAuth2 padrão)

1. Crie um app em https://developer.bling.com.br/aplicativos com escopos de
   `contas a receber`, `contas a pagar` e `nota fiscal`.
2. Faça o fluxo de autorização (1x, manual, via navegador) para obter o
   primeiro par `access_token` / `refresh_token`.
3. Preencha `BLING_CLIENT_ID`, `BLING_CLIENT_SECRET`, `BLING_ACCESS_TOKEN`,
   `BLING_REFRESH_TOKEN` no `.env`.
4. Na aba "Webhooks" do app, cadastre seu servidor e habilite o recurso
   `invoice` (nota fiscal). Copie o "client secret" usado para assinar os
   webhooks em `BLING_WEBHOOK_SECRET`.

**Atenção:** o Bling roda `refresh_token` rotativo — cada renovação retorna
um novo `refresh_token`. Este código já atualiza o valor em memória, mas
para rodar em produção você precisa persistir o novo `refresh_token` (hoje
ele se perde a cada restart do processo — ver seção "Limitações" abaixo).

### 2. Credenciais Cora (mTLS, diferente do Bling)

A Cora **não** usa client_secret comum — usa **certificado mTLS**:

1. Assine o plano CoraPro (R$ 44,90/mês) — obrigatório para liberar as APIs.
2. Solicite as credenciais em CoraWeb ou no app, em **Conta > Integração via
   APIs**. Você receberá um `client_id`, um certificado (`certificate.pem`)
   e uma chave privada (`private-key.key`).
3. Salve os arquivos em `./certs/` e aponte `CORA_CERT_PATH` /
   `CORA_KEY_PATH` no `.env`.
4. Use `CORA_ENV=stage` para testar antes de ir para produção — os
   certificados são diferentes por ambiente.
5. Registre o webhook do seu servidor chamando
   `cora_client.registrar_webhook(url, eventos)` uma vez (script auxiliar
   não incluso — dá para rodar via `python -c` ou endpoint temporário).

### 3. Rodando localmente

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # preencha com as credenciais acima
uvicorn app.main:app --reload --port 8000
```

- `GET /health` — healthcheck
- `GET /ledger` — lista os últimos lançamentos e status de conciliação
- `POST /webhooks/bling` — endpoint a cadastrar no app Bling
- `POST /webhooks/cora` — endpoint a cadastrar via API da Cora

Para expor localmente durante testes, use `ngrok http 8000` (Bling e Cora
exigem HTTPS público para os webhooks).

### 4. Deploy no Render

O repositório já inclui `render.yaml` (Blueprint). Passos:

1. Suba esta pasta para um repositório Git (GitHub/GitLab) — o Render faz
   deploy a partir de um repo, não de upload direto de arquivos.
2. No dashboard do Render: **New > Blueprint**, aponte para o repositório.
   Ele lê o `render.yaml` e cria automaticamente:
   - o **Web Service** (`bling-cora-sync`, plano `starter`, 1 instância)
   - um **Postgres gerenciado** (`bling-cora-db`, plano free) já conectado
     via `DATABASE_URL` — evita usar SQLite em disco, que no Render é
     apagado a cada novo deploy.
3. Preencha no dashboard (aba **Environment**) as variáveis marcadas
   `sync: false` no `render.yaml`: credenciais do Bling, `CORA_CLIENT_ID` e
   os certificados da Cora em base64:

   ```bash
   base64 -i certificate.pem | tr -d '\n'   # cole o resultado em CORA_CERT_B64
   base64 -i private-key.key  | tr -d '\n'   # cole o resultado em CORA_KEY_B64
   ```

   O app decodifica essas variáveis e grava os arquivos em disco sozinho no
   startup (`app/bootstrap.py`) — não precisa de acesso a shell nem de Disk
   persistente no Render para isso.
4. Depois do primeiro deploy, copie a URL pública que o Render gera (ex:
   `https://bling-cora-sync.onrender.com`) e cadastre:
   - `https://.../webhooks/bling` no app do Bling (aba Webhooks)
   - `https://.../webhooks/cora` via `cora_client.registrar_webhook(...)`
5. Mantenha **1 instância / 1 worker** (já configurado no `render.yaml`) —
   o `BackgroundScheduler` do APScheduler roda em memória por processo;
   com mais de uma instância o polling rodaria duplicado.

O plano `starter` (pago) evita que o serviço "durma" �