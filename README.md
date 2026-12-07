# VR CRED Pix server

Gera um QR Code Pix do Mercado Pago por consulta, R$ 67,00, depois que o
cliente clica em Consultar no site da VR CRED.

O Access Token do Mercado Pago **nunca** fica neste projeto: ele vive na
conexão registrada `custom.mercadopago`. O servidor só chama o Mercado
Pago invocando o helper existente como subprocesso, que troca a
credencial real por um surrogate no momento da chamada. Nada aqui
guarda token, QR Code em log ou payload completo.

## Arquivos

- `server.py` — servidor Python, só stdlib, porta 8080
- `get_payment.py` — consulta o status de um pagamento pelo id
- `vr-cred-server.service` — unidade systemd
- `README.md` — este arquivo

## Endpoints

- `GET /health` → `{"status": "ok"}`
- `POST /api/pix` com `{"documento": "12345678901", "email": "cliente@exemplo.com"}`
  → `{"payment_id", "status", "qr_code", "qr_code_base64", "ticket_url"}`
  - `documento`: CPF (11 dígitos) ou CNPJ (14 dígitos), só números
  - `email`: opcional
  - `qr_code`: código copia e cola do Pix
  - `qr_code_base64`: imagem do QR Code em base64 (mostrar como
    `data:image/png;base64,...`)
  - `status` começa como `pending` e vira `approved` quando o Pix é pago
- `GET /api/pix/<payment_id>` → `{"payment_id", "status", "status_detail"}`
  (consulta o status ao vivo no Mercado Pago; o site deve chamar de
  tempos em tempos até `status` ser `approved` e só então liberar o
  relatório)

## Rodar localmente

```bash
python3 ~/workspace/vr-cred-server/server.py
# ou, com outra porta:
PORT=8080 python3 ~/workspace/vr-cred-server/server.py
```

## Testar com curl

```bash
# saúde
curl http://localhost:8080/health

# criar um Pix de teste (CPF fictício, R$ 67,00)
curl -X POST http://localhost:8080/api/pix \
  -H 'Content-Type: application/json' \
  -d '{"documento": "12345678901", "email": "teste@exemplo.com"}'

# consultar o status (troque <id> pelo payment_id retornado)
curl http://localhost:8080/api/pix/<id>
```

## Deploy no Render (grátis, sem cartão) — passo a passo

1. Crie uma conta no Render (render.com) com seu GitHub ou e-mail.
2. No GitHub, crie um repositório novo chamado `vr-cred-pix-server` e suba os
   arquivos desta pasta (`server.py`, `get_payment.py`, `render.yaml`,
   `requirements.txt`, `README.md`). Pode subir pelo botão "uploading an
   existing file" no site do GitHub, sem usar terminal.
3. No Render, clique em New + → Web Service → conecte o repositório
   `vr-cred-pix-server`. O `render.yaml` já define: plano free, Python,
   comando de início `python3 server.py`.
4. Em Environment, adicione a variável secreta
   `MERCADO_PAGO_ACCESS_TOKEN` com o Access Token **de teste** do Mercado
   Pago (o mesmo que você cadastrou aqui). Nunca coloque o token no código
   nem no GitHub. Quando for para produção, troque pelo token de produção.
5. Clique em Create Web Service e aguarde o deploy. O Render vai dar uma
   URL pública, tipo `https://vr-cred-pix-server.onrender.com`.
6. Teste: `curl https://vr-cred-pix-server.onrender.com/health` → tem que
   responder `{"status": "ok"}`.
7. Depois me passe essa URL pública que eu aponto o site da VR CRED para
   ela (troco o `VR_CRED_SERVER_URL` no site). Atenção: no plano free o
   servidor "dorme" sem uso e a primeira consulta pode demorar uns 30
   segundos para acordar.

## Deploy para um host público

O site público da VR CRED **não consegue alcançar localhost**. O
servidor precisa estar num host com IP/URL pública, por exemplo um VPS
gratuito da Oracle Cloud ou o Railway.

### Opção A — VPS Oracle Cloud (gratuito)

1. Crie a instância (Ubuntu, Always Free) e libere a porta 8080 no
   firewall da instância e no security list da VCN.
2. Copie esta pasta para o VPS, por exemplo para
   `/home/ubuntu/vr-cred-server`.
3. No VPS, o helper do Mercado Pago precisa existir no mesmo caminho
   (`~/workspace/custom-connectors/custom.mercadopago/bin/`) e a conexão
   `custom.mercadopago` precisa estar registrada nesse ambiente — ou
   seja, repita o cadastro da chave no VPS, ou rode o servidor onde a
   conexão já existe. **Nunca copie o token em arquivo.**
4. Instale e ative o serviço:

```bash
sudo cp vr-cred-server.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now vr-cred-server
sudo systemctl status vr-cred-server
```

5. Teste de fora: `curl http://<IP-do-VPS>:8080/health`

### Opção B — Railway

1. Suba esta pasta como um serviço no Railway.
2. Defina a variável `PORT` como a porta que o Railway expuser.
3. A conexão `custom.mercadopago` precisa existir no ambiente onde o
   servidor roda, com o helper no caminho esperado.

## URL que o site deve chamar em produção

Depois do deploy, o site chama a base pública do servidor:

```
http://<IP-ou-dominio-do-servidor>:8080
```

Exemplo: `POST http://<IP-do-VPS>:8080/api/pix` e
`GET http://<IP-do-VPS>:8080/api/pix/<payment_id>`.

Enquanto o servidor não estiver num host público, use
`http://localhost:8080` só para testes locais. Antes de ir para
produção, troque `ALLOWED_ORIGINS` em `server.py` pela origem real do
site (hoje está como `"*"` só para teste local) e, se possível, sirva o
servidor atrás de HTTPS.
