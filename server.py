"""VR CRED Pix server (stdlib only).

Generates one Mercado Pago Pix QR Code per consultation, R$ 79,90,
after the client clicks Consultar on the VR CRED site.

Security: the Mercado Pago Access Token is NEVER in this file, in any
log or code. Locally it lives in the registered connection
custom.mercadopago and this server talks to Mercado Pago by invoking
the existing helper as a subprocess:

    python3 ~/workspace/custom-connectors/custom.mercadopago/bin/create_pix_payment.py <amount> "<description>" <payer-email>

That helper swaps in the real credential through dynamic_credentials.py.
On a public host such as Render, where that connection does not exist,
set the token ONLY as a secret environment variable
MERCADO_PAGO_ACCESS_TOKEN in the host dashboard (never in code, never
in git). This server then calls https://api.mercadopago.com directly
with that env token. This server never logs the token, the qr_code or
any full payment payload, only payment ids and statuses.

Endpoints:
    GET  /                 -> pagina de status (HTML): servidor online; este
                             endereco NAO e o site, e so o servidor Pix.
    GET  /health          -> {"status": "ok"}
    POST /api/pix         -> {payment_id, status, qr_code, qr_code_base64, ticket_url}
                             body: {"documento": "<CPF ou CNPJ, 11 ou 14 digitos>", "email": "opcional"}
    GET  /api/pix/<id>    -> {payment_id, status, status_detail} (live status check)
    GET  /api/report/<payment_id>
                          -> relatorio com DADOS REAIS da Direct Data, no
                             mesmo formato que o site usa em render(d).
                             Exige o codigo secreto do pagamento no header
                             X-Report-Token (link assinado 2026-12-13,
                             opcao 1): na criacao do Pix o servidor gera
                             um codigo aleatorio forte, grava na metadata
                             do pagamento no Mercado Pago e entrega ao
                             site (campo report_token), que guarda no
                             aparelho do cliente. A verificacao le a
                             metadata via MP (cache curto em memoria);
                             sem codigo (ou errado), 403. Grace padrao
                             ate 2026-12-17T23:59:59-03 para quem pagou
                             antes: ate la, pedido SEM codigo ainda abre
                             (codigo errado, nunca).
                             So funciona com DIRECTD_ENABLED=1 e com o Pix
                             APROVADO (o servidor confere no Mercado Pago
                             antes de chamar a Direct Data). Dedupe por
                             payment_id: a consulta real so e feita uma vez;
                             retry reaproveita os produtos ja consultados.
                             Com a flag desligada (padrao), responde 503 e
                             o site continua no fluxo simulado.
    GET  /api/saldo       -> saldo ESTIMADO Direct Data + pode vender PF/PJ
                             (trava de saldo 2026-12-12; ver bloco abaixo)
    POST /api/stats       -> {"event": "visit"|"click_consultar"|"pix_gerado"}
                             registra um evento de uso do site (so contagem,
                             sem nenhum dado do cliente). GET /api/stats
                             devolve totais e ultimas 1h/24h por evento.

Direct Data: ver directd.py. O token vive so em DIRECTD_TOKEN (env
secreto no Render); nunca em codigo, log ou GitHub.

Run: python3 server.py   (port 8080 by default, override with PORT)
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

try:
    import directd
except Exception:  # noqa: BLE001 - sem directd.py, o modo real fica off
    directd = None

PORT = int(os.environ.get("PORT", "8080"))
AMOUNT = "79.90"
DESCRIPTION = "VR CRED - Rating Bancario Completo"
CREATE_HELPER = os.path.expanduser(
    "~/workspace/custom-connectors/custom.mercadopago/bin/create_pix_payment.py"
)
GET_HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "get_payment.py")

# CORS (blindagem 2026-12-10): so as origens do site oficial. NUNCA "*"
# em producao: com "*", qualquer site na internet podia chamar a API
# (gerar Pix, mandar estatisticas falsas) direto do navegador do
# visitante. O navegador bloqueia a resposta quando a origem nao esta
# nesta lista; requisicoes sem Origin (curl, monitoramento) nao sao
# afetadas pelo CORS — para elas vale o rate limit abaixo.
# localhost/127.0.0.1 (qualquer porta) continua liberado para testes
# locais; so a propria maquina consegue apresentar essa origem.
# O endereco espelho do GitHub Pages tambem esta liberado: e o mesmo
# site do Ronaldy (mesmo conteudo, mesmo dono) — sem ele, abrir o site
# por esse endereco quebrava o Pix. Sites de terceiros continuam fora.
ALLOWED_ORIGINS = [
    "https://vrcredacessoria.com.br",
    "https://www.vrcredacessoria.com.br",
    "https://ronaldysousars2023-stack.github.io",
    "https://crescafacilmei.netlify.app",
]

# Rate limiting (blindagem 2026-12-10): teto por IP, em memoria, por
# janela deslizante — sem banco, sem dependencia externa. Valores
# generosos para uso humano normal (um cliente gera no max. alguns
# Pix por hora); o objetivo e barrar abuso em massa (gerar centenas
# de Pix ou falsificar as estatisticas), nao travar cliente legitimo.
# GET /health nao e limitado; GET /api/report/<id> tem teto alto por
# IP (link assinado 2026-12-13) so para barrar varredura em massa.
# Atras do proxy do Render o IP real vem em X-Forwarded-For
# (primeiro da lista); sem ele, usa o IP da conexao.
RATE_LIMITS = {
    ("POST", "/api/pix"): (30, 3600),     # 30 geracoes de Pix / hora / IP
    ("POST", "/api/mei/pix"): (30, 3600), # idem, calculadora MEI R$ 9,90
    ("GET", "/api/mei/pix"): (240, 3600), # polling de status do paywall
    ("POST", "/api/stats"): (120, 3600),  # 120 eventos / hora / IP
    ("GET", "/api/report"): (120, 3600),  # tentativas de relatorio / hora / IP
}

# ---------------------------------------------------------------------
# Link assinado do relatorio (2026-12-13, aprovado pelo Ronaldy;
# redesenho opcao 1 na mesma noite).
#
# Antes, quem tivesse o numero do pagamento abria o relatorio do
# cliente. Agora, na criacao do Pix, o servidor gera um codigo
# ALEATORIO forte (secrets.token_urlsafe(32), ~256 bits), grava na
# metadata do pagamento no Mercado Pago (chave vrcred_report_code) e
# entrega ao site (campo report_token), que guarda no aparelho junto
# da sessao (3 dias) — cliente nao cadastra nada e nao digita codigo.
# Nao ha segredo compartilhado para transportar: a fonte da verdade e
# a metadata no MP, lida com a credencial autenticada do servidor
# (Render) ou do conector (local/monitor). Sobrevive a restart do
# servidor. O codigo nunca vai para log nem para URL (header).
#
# Verificacao: le a metadata via MP com cache curto em memoria
# (REPORT_CODE_CACHE_TTL) para nao chamar o MP a cada tentativa.
# Codigo ERRADO e negado sempre. Grace ate 2026-12-17T23:59:59-03
# (REPORT_TOKEN_REQUIRED_AFTER troca a data): quem pagou antes nao
# tem codigo guardado, entao ate la pedido SEM codigo ainda abre.
# Pagamento antigo sem metadata + codigo qualquer = codigo errado.
# Se a leitura da metadata falhar (rede/MP fora), pedido COM codigo
# e negado (fail-closed; cliente tenta de novo), sem codigo vale a
# regra da grace.
REPORT_TOKEN_HEADER = "X-Report-Token"
REPORT_METADATA_KEY = "vrcred_report_code"
REPORT_GRACE_DEFAULT = "2026-12-17T23:59:59-03:00"
REPORT_CODE_CACHE_TTL = 300  # segundos
_REPORT_CODE_CACHE = {}  # payment_id -> (codigo_ou_None, expira_epoch)
_REPORT_CODE_CACHE_LOCK = threading.Lock()


def new_report_code():
    return secrets.token_urlsafe(32)


def _report_grace_until():
    """Fim da grace (epoch). Aceita timestamp Unix ou ISO 8601."""
    raw = (os.environ.get("REPORT_TOKEN_REQUIRED_AFTER", "").strip()
           or REPORT_GRACE_DEFAULT)
    try:
        return float(raw)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _fetch_report_code_mp(payment_id):
    """Codigo gravado na metadata do pagamento no MP (ou None).

    Levanta excecao se a leitura falhar. Definida aqui, usa
    mp_request/run_helper declarados mais abaixo (resolvidos em
    tempo de chamada).
    """
    if os.environ.get("MERCADO_PAGO_ACCESS_TOKEN"):
        data = mp_request("GET", "/v1/payments/" + str(payment_id))
        metadata = data.get("metadata") or {}
    else:
        data = run_helper([GET_HELPER, str(payment_id)])
        metadata = data.get("metadata") or {}
    code = metadata.get(REPORT_METADATA_KEY)
    return str(code) if code else None


def expected_report_code(payment_id):
    """Codigo esperado, com cache curto. Levanta se o MP falhar."""
    now = time.time()
    with _REPORT_CODE_CACHE_LOCK:
        hit = _REPORT_CODE_CACHE.get(str(payment_id))
        if hit and hit[1] > now:
            return hit[0]
    code = _fetch_report_code_mp(payment_id)
    with _REPORT_CODE_CACHE_LOCK:
        _REPORT_CODE_CACHE[str(payment_id)] = (
            code, now + REPORT_CODE_CACHE_TTL)
    return code


def report_access_ok(payment_id, provided):
    """(ok, motivo). Motivo so para log interno, nunca com o codigo."""
    if provided:
        try:
            expected = expected_report_code(payment_id)
        except Exception:
            return False, "verificacao_indisponivel"
        if expected and hmac.compare_digest(str(provided), expected):
            return True, "codigo_ok"
        return False, "codigo_errado"
    grace = _report_grace_until()
    if grace is not None and time.time() < grace:
        return True, "graca_sem_codigo"
    return False, "sem_codigo"


# Pagina simples na raiz: abrir a URL do servidor no navegador nao pode
# parecer erro. Isso aqui NAO e o site da VR CRED, e so o servidor Pix.
# O site abre pelo cartao no Muse; este endereco so responde a API.
ROOT_HTML = """<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VR CRED - Servidor Pix online</title>
<style>body{margin:0;background:#050b18;color:#eaf2ff;font-family:Arial,sans-serif;display:flex;min-height:100vh;align-items:center;justify-content:center;padding:24px;box-sizing:border-box}.card{max-width:520px;text-align:center}h1{font-size:26px;margin:0 0 8px}.ok{display:inline-block;background:#16a34a;color:#fff;border-radius:999px;padding:6px 14px;font-size:14px;margin-bottom:16px}p{color:#b9c8e8;line-height:1.6;font-size:16px}code{background:#0e1a33;border:1px solid #1e3a66;border-radius:6px;padding:2px 8px;font-size:14px}a{color:#7cc4ff}</style>
</head><body><div class="card">
<span class="ok">&#9679; online</span>
<h1>VR CRED &mdash; Servidor Pix</h1>
<p>Este servidor est&aacute; no ar e pronto para gerar o QR Code Pix de
<strong>R$ 79,90</strong> quando o cliente clica em <strong>Consultar</strong>
no site da VR CRED.</p>
<p>Este endere&ccedil;o <strong>n&atilde;o &eacute; o site</strong> &mdash;
&eacute; s&oacute; o servidor de pagamento. O site abre pelo cart&atilde;o
no Muse.</p>
<p>Status: <code><a href="/health">/health</a></code></p>
<p>Relat&oacute;rio com dados reais (Direct Data): <code>GET /api/report/&lt;payment_id&gt;</code> &mdash; s&oacute; depois do Pix aprovado e com <code>DIRECTD_ENABLED=1</code>. Com a flag desligada, o site continua no modo simulado.</p>
</div></body></html>"""
# Never store a qr_code here beyond what is returned to the client once.
PAYMENTS = {}
PAYMENTS_LOCK = threading.Lock()

# Contador simples de uso do site (visitas e cliques). So contagem por
# evento, com timestamp; nenhum dado do cliente (sem CPF/CNPJ, sem IP).
# Eventos ficam em stats.jsonl ao lado deste arquivo e sao apagados apos
# 30 dias. O disco do host gratuito e efemero: um restart/redeploy do
# servico zera a contagem. Vendas continuam sendo a fonte do Mercado
# Pago (monitor separado) e nao dependem daqui.
STATS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stats.jsonl")
STATS_LOCK = threading.Lock()
STATS_EVENTS = ("visit", "click_consultar", "pix_gerado")
STATS_RETENTION_DAYS = 30


# ---------------------------------------------------------------------
# Trava de saldo Direct Data (2026-12-12, aprovada pelo Ronaldy:
# "prevenir quero pra ontem" + WhatsApp no erro + alerta de saldo baixo).
#
# A Direct Data NAO expoe endpoint de saldo na API v3 (conferido na
# documentacao/conector em 2026-12-12: so produtos de consulta; saldo
# insuficiente so aparece como HTTP 403 na hora da consulta). Entao o
# controle e ESTIMADO:
#   - DIRECTD_SALDO_ESTIMADO_INICIAL (env no Render): saldo estimado
#     no momento em que o servidor sobe. Sem essa env, a trava fica
#     DESLIGADA (comportamento antigo) para nunca travar venda por
#     configuracao faltando.
#   - Cada consulta real decrementa o custo real retornado
#     (total_cost do directd.run_consultation, inclusive parcial).
#   - Cada Pix gerado RESERVA o custo da consulta (PF R$ 12,41 /
#     PJ R$ 17,79, Caminho 2) por ate 3h: dois clientes nao compram
#     a mesma ultima consulta. Reserva vencida sem pagamento libera.
#   - POST /api/pix recusa com 503 "consultas_indisponiveis" quando o
#     saldo estimado livre nao cobre a consulta pedida: o cliente NAO
#     paga por algo que nao da para entregar.
#   - O saldo estimado persiste em saldo_estimado.json ao lado deste
#     arquivo. O disco do Render free e efemero: restart/redeploy
#     volta ao valor da env. AO RECARREGAR na Direct Data, atualizar
#     DIRECTD_SALDO_ESTIMADO_INICIAL no Render para o novo saldo
#     (o servico reinicia e passa a contar dele).
#   - VR_CRED_WHATSAPP (env, so digitos com DDI+DDD, ex. 55859...)
#     e devolvido nas respostas de indisponibilidade/erro para o site
#     montar o botao. Sem numero, o site mostra so a mensagem.
#   - GET /api/saldo expoe o estimado e os flags pode_vender/alerta
#     para o monitor avisar o Ronaldy antes de acabar. Nao expoe
#     token nem dado de cliente.
CUSTO_CONSULTA = {"PF": 12.41, "PJ": 17.79}
SALDO_ALERTA_BAIXO = 35.58  # menos de 2 consultas PJ restantes
SALDO_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "saldo_estimado.json")
SALDO_LOCK = threading.Lock()
RESERVA_TTL_SEG = 3 * 3600
_reservas = {}  # payment_id -> (valor, timestamp)


def _saldo_inicial_env():
    raw = os.environ.get("DIRECTD_SALDO_ESTIMADO_INICIAL", "").strip()
    if not raw:
        return None
    try:
        return round(float(raw.replace(",", ".")), 2)
    except ValueError:
        return None


def _saldo_load():
    """Saldo estimado atual; None = trava desligada (sem env)."""
    inicial = _saldo_inicial_env()
    if inicial is None:
        return None
    try:
        with open(SALDO_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Se a env mudou (recarga), o valor novo manda: o arquivo so
        # vale enquanto a env for a mesma que o gerou.
        if float(data.get("env_inicial")) == inicial:
            return round(float(data.get("saldo")), 2)
    except Exception:
        pass
    return inicial


def _saldo_save(saldo):
    try:
        with open(SALDO_FILE, "w", encoding="utf-8") as f:
            json.dump({"env_inicial": _saldo_inicial_env(),
                       "saldo": round(saldo, 2)}, f)
    except Exception:
        pass


def _reservado_agora(now=None):
    now = now or time.time()
    expiradas = [pid for pid, (_, ts) in _reservas.items()
                 if now - ts > RESERVA_TTL_SEG]
    for pid in expiradas:
        del _reservas[pid]
    return round(sum(v for v, _ in _reservas.values()), 2)


def saldo_status():
    """Estado da trava para GET /api/saldo e para a decisao do Pix."""
    with SALDO_LOCK:
        saldo = _saldo_load()
        reservado = _reservado_agora()
    whatsapp = re.sub(r"\D", "", os.environ.get("VR_CRED_WHATSAPP", ""))
    if saldo is None:
        return {"trava_ativa": False, "saldo_estimado": None,
                "reservado": reservado, "saldo_livre": None,
                "custo_pf": CUSTO_CONSULTA["PF"],
                "custo_pj": CUSTO_CONSULTA["PJ"],
                "pode_vender_pf": True, "pode_vender_pj": True,
                "alerta_baixo": False,
                "whatsapp": whatsapp or None}
    livre = round(saldo - reservado, 2)
    return {"trava_ativa": True, "saldo_estimado": saldo,
            "reservado": reservado, "saldo_livre": livre,
            "custo_pf": CUSTO_CONSULTA["PF"],
            "custo_pj": CUSTO_CONSULTA["PJ"],
            "pode_vender_pf": livre >= CUSTO_CONSULTA["PF"],
            "pode_vender_pj": livre >= CUSTO_CONSULTA["PJ"],
            "alerta_baixo": saldo < SALDO_ALERTA_BAIXO,
            "whatsapp": whatsapp or None}


def saldo_reservar(payment_id, tipo):
    with SALDO_LOCK:
        if _saldo_load() is None:
            return
        _reservas[str(payment_id)] = (CUSTO_CONSULTA[tipo], time.time())


def saldo_debitar(payment_id, custo_real):
    """Consulta rodou: libera a reserva e debita o custo real cobrado."""
    with SALDO_LOCK:
        _reservas.pop(str(payment_id), None)
        saldo = _saldo_load()
        if saldo is None or not custo_real:
            return
        novo = round(saldo - float(custo_real), 2)
        _saldo_save(novo)
        sys.stderr.write("saldo estimado debitado custo=%.2f saldo=%.2f\n"
                         % (float(custo_real), novo))


def _stats_load():
    events = []
    try:
        if os.path.exists(STATS_FILE):
            with open(STATS_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        events.append(json.loads(line))
                    except ValueError:
                        pass
    except Exception:
        return []
    return events


def _stats_prune(events, now):
    cutoff = now - STATS_RETENTION_DAYS * 86400
    return [e for e in events
            if isinstance(e, dict) and e.get("t", 0) >= cutoff]


def stats_record(event):
    """Registra um evento de uso. Nunca quebra o fluxo: retorna False em erro."""
    if event not in STATS_EVENTS:
        return False
    now = time.time()
    with STATS_LOCK:
        try:
            events = _stats_prune(_stats_load(), now)
            events.append({"t": now, "event": event})
            with open(STATS_FILE, "w", encoding="utf-8") as f:
                for e in events:
                    f.write(json.dumps(e) + "\n")
        except Exception:
            return False
    return True


def stats_summary():
    now = time.time()
    with STATS_LOCK:
        events = _stats_load()

    def count(ev, seconds=None):
        return sum(1 for e in events
                   if e.get("event") == ev
                   and (seconds is None or e.get("t", 0) >= now - seconds))
    out = {"since": None, "total": {}, "last_24h": {}, "last_1h": {}}
    if events:
        first = min(e.get("t", now) for e in events)
        out["since"] = datetime.fromtimestamp(first, tz=timezone.utc).isoformat()
    for ev in STATS_EVENTS:
        out["total"][ev] = count(ev)
        out["last_24h"][ev] = count(ev, 86400)
        out["last_1h"][ev] = count(ev, 3600)
    return out


# Estado do rate limit: (metodo, caminho, ip) -> [timestamps].
_RATE_BUCKETS = {}
_RATE_LOCK = threading.Lock()


def _origin_allowed(origin):
    """True se a origem pode chamar a API (lista oficial + localhost)."""
    if not origin:
        return False
    if origin in ALLOWED_ORIGINS:
        return True
    try:
        parsed = urlparse(origin)
    except ValueError:
        return False
    if parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1"):
        return True
    return False


def _client_ip(handler):
    """IP do cliente: X-Forwarded-For (proxy do Render) ou da conexao."""
    xff = handler.headers.get("X-Forwarded-For", "")
    if xff:
        return xff.split(",")[0].strip()
    return handler.client_address[0]


def _rate_limited(method, path, ip):
    """Janela deslizante por IP. Retorna (limitado, segundos_para_tentar)."""
    spec = RATE_LIMITS.get((method, path))
    if not spec:
        return False, 0
    limit, window = spec
    now = time.time()
    with _RATE_LOCK:
        key = (method, path, ip)
        bucket = _RATE_BUCKETS.setdefault(key, [])
        bucket[:] = [t for t in bucket if t > now - window]
        if len(bucket) >= limit:
            retry = int(bucket[0] + window - now) + 1
            return True, max(retry, 1)
        bucket.append(now)
        # Limpeza leve: se o dicionario crescer demais, descarta baldes
        # vazios/expirados para nao acumular memoria.
        if len(_RATE_BUCKETS) > 5000:
            for k in list(_RATE_BUCKETS):
                times = _RATE_BUCKETS[k]
                if not times or times[-1] <= now - window:
                    del _RATE_BUCKETS[k]
    return False, 0


def run_helper(args, timeout=60):
    """Run a helper subprocess and return its parsed JSON output."""
    result = subprocess.run(
        [sys.executable] + args,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if result.returncode != 0:
        raise RuntimeError("helper failed: " + (result.stderr or "").strip()[:300])
    return json.loads(result.stdout)


def mp_request(method, path, body=None):
    """Direct Mercado Pago API call using the env token (Render/hosting only)."""
    token = os.environ.get("MERCADO_PAGO_ACCESS_TOKEN", "")
    if not token:
        raise RuntimeError("MERCADO_PAGO_ACCESS_TOKEN not set")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        "https://api.mercadopago.com" + path,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + token,
            "X-Idempotency-Key": str(uuid.uuid4()),
        },
        method=method,
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def create_pix(email, report_code=None):
    """Create a R$ 79,90 Pix payment.

    On Render/hosting: direct API call with MERCADO_PAGO_ACCESS_TOKEN.
    Locally (no env token): via the stored-credential helper.
    """
    if os.environ.get("MERCADO_PAGO_ACCESS_TOKEN"):
        body = {
            "transaction_amount": 79.90,
            "description": DESCRIPTION,
            "payment_method_id": "pix",
            "payer": {"email": email},
        }
        if report_code:
            body["metadata"] = {REPORT_METADATA_KEY: report_code}
        data = mp_request("POST", "/v1/payments", body)
        poi = data.get("point_of_interaction", {}).get("transaction_data", {})
        return {
            "payment_id": str(data.get("id")),
            "status": data.get("status"),
            "status_detail": data.get("status_detail"),
            "qr_code": poi.get("qr_code"),
            "qr_code_base64": poi.get("qr_code_base64"),
            "ticket_url": poi.get("ticket_url"),
        }
    data = run_helper([CREATE_HELPER, AMOUNT, DESCRIPTION, email,
                       report_code or ""])
    payment_id = str(data.get("id"))
    # The create helper only reports whether a base64 QR image exists.
    # Fetch the full QR image with a live status lookup.
    qr_code_base64 = None
    try:
        full = run_helper([GET_HELPER, payment_id])
        qr_code_base64 = full.get("qr_code_base64")
    except Exception:
        qr_code_base64 = None
    return {
        "payment_id": payment_id,
        "status": data.get("status"),
        "status_detail": data.get("status_detail"),
        "qr_code": data.get("qr_code"),
        "qr_code_base64": qr_code_base64,
        "ticket_url": data.get("ticket_url"),
    }


def get_status(payment_id):
    if os.environ.get("MERCADO_PAGO_ACCESS_TOKEN"):
        data = mp_request("GET", "/v1/payments/" + str(payment_id))
        return {
            "payment_id": str(data.get("id")),
            "status": data.get("status"),
            "status_detail": data.get("status_detail"),
        }
    data = run_helper([GET_HELPER, payment_id])
    return {
        "payment_id": str(data.get("id")),
        "status": data.get("status"),
        "status_detail": data.get("status_detail"),
    }


MEI_AMOUNT = 9.90
# Order bumps (preview, nao publicado): preco SEMPRE deste catalogo no
# servidor; o navegador manda so os ids, nunca o total.
MEI_BUMPS_CENTAVOS = {
    "guia-das-calendario": 990,
    "planilha-precificacao": 2990,
}


def _mei_bumps_validos(cliente):
    bruto = cliente.get("bumps") if isinstance(cliente, dict) else None
    if not isinstance(bruto, list):
        return []
    vistos = []
    for item in bruto:
        if item in MEI_BUMPS_CENTAVOS and item not in vistos:
            vistos.append(item)
    return vistos


def _mei_total(cliente):
    centavos = 990 + sum(MEI_BUMPS_CENTAVOS[b] for b in _mei_bumps_validos(cliente))
    return centavos / 100.0
MEI_DESCRIPTION = "VR CRED - Diagnostico MEI Sem Limites"
MEI_METADATA_KEY = "vrcred_produto"
MEI_METADATA_VALUE = "meisemlimites"


def _mei_cliente_metadata(cliente):
    """Sanitiza os dados do diagnostico p/ metadata do pagamento.

    So o que o cliente informou no formulario (sem CPF/CNPJ); o monitor
    de vendas le daqui para gerar o PDF do cliente apos o pagamento.
    Valores curtos e sem caracteres de controle.
    """
    if not isinstance(cliente, dict):
        return {}
    out = {}
    for campo in ("nome", "atividade", "cidade", "uf", "tipo_cliente",
                  "ja_mei", "origem"):
        valor = re.sub(r"[\x00-\x1f<>]", "",
                       str(cliente.get(campo) or "")).strip()[:80]
        if valor:
            out["mei_" + campo] = valor
    bumps = _mei_bumps_validos(cliente)
    if bumps:
        out["mei_bumps"] = ",".join(bumps)
        out["mei_total"] = _mei_total(cliente)
    for campo in ("faturamento", "despesas", "retirada"):
        try:
            numero = float(cliente.get(campo))
        except (TypeError, ValueError):
            continue
        if 0 <= numero <= 10000000:
            out["mei_" + campo] = round(numero, 2)
    return out


def create_mei_pix(email, cliente=None):
    """Pix R$ 9,90 da calculadora MEI (paywall antes do resultado).

    Mesma infra do Pix da consulta: token so no servidor (Render) ou
    conector local. Sem CPF/CNPJ: so e-mail opcional do pagador.
    Metadata marca o produto para o status nao liberar com pagamento
    de outro produto/valor e guarda os dados do diagnostico para o
    PDF pos-pagamento.
    """
    total = _mei_total(cliente)
    if os.environ.get("MERCADO_PAGO_ACCESS_TOKEN"):
        metadata = {MEI_METADATA_KEY: MEI_METADATA_VALUE}
        metadata.update(_mei_cliente_metadata(cliente))
        body = {
            "transaction_amount": total,
            "description": MEI_DESCRIPTION,
            "payment_method_id": "pix",
            "payer": {"email": email},
            "metadata": metadata,
        }
        data = mp_request("POST", "/v1/payments", body)
        poi = data.get("point_of_interaction", {}).get("transaction_data", {})
        return {
            "payment_id": str(data.get("id")),
            "status": data.get("status"),
            "status_detail": data.get("status_detail"),
            "amount": total,
            "qr_code": poi.get("qr_code"),
            "qr_code_base64": poi.get("qr_code_base64"),
            "ticket_url": poi.get("ticket_url"),
        }
    data = run_helper([CREATE_HELPER, "%.2f" % total, MEI_DESCRIPTION, email, ""])
    payment_id = str(data.get("id"))
    qr_code_base64 = None
    try:
        full = run_helper([GET_HELPER, payment_id])
        qr_code_base64 = full.get("qr_code_base64")
    except Exception:
        qr_code_base64 = None
    return {
        "payment_id": payment_id,
        "status": data.get("status"),
        "status_detail": data.get("status_detail"),
        "amount": total,
        "qr_code": data.get("qr_code"),
        "qr_code_base64": qr_code_base64,
        "ticket_url": data.get("ticket_url"),
    }


def mei_pix_status(payment_id):
    """Status ao vivo + trava: so 'approved' de R$ 9,90 deste produto
    libera o resultado (approved de outro valor/descricao nao vale)."""
    if os.environ.get("MERCADO_PAGO_ACCESS_TOKEN"):
        data = mp_request("GET", "/v1/payments/" + str(payment_id))
        amount = data.get("transaction_amount")
        description = data.get("description")
        metadata = data.get("metadata") or {}
        status = data.get("status")
        detail = data.get("status_detail")
    else:
        data = run_helper([GET_HELPER, payment_id])
        amount = data.get("transaction_amount")
        description = data.get("description")
        metadata = data.get("metadata") or {}
        status = data.get("status")
        detail = data.get("status_detail")
    produto_ok = (
        metadata.get(MEI_METADATA_KEY) == MEI_METADATA_VALUE
        or description == MEI_DESCRIPTION
    )
    bumps_meta = [b for b in str(metadata.get("mei_bumps") or "").split(",")
                  if b in MEI_BUMPS_CENTAVOS]
    esperado = (990 + sum(MEI_BUMPS_CENTAVOS[b] for b in bumps_meta)) / 100.0
    valor_ok = amount is not None and abs(float(amount) - esperado) < 0.005
    liberado = status == "approved" and produto_ok and valor_ok
    return {
        "payment_id": str(payment_id),
        "status": status,
        "status_detail": detail,
        "amount": amount,
        "liberado": liberado,
    }


def build_real_report(payment_id):
    """GET /api/report/<payment_id> -> (http_code, payload).

    So gera o relatorio com dados reais da Direct Data quando:
    1. directd.py existe e DIRECTD_ENABLED=1 (flag, padrao desligado);
    2. o pagamento existe e esta APROVADO (conferido ao vivo no
       Mercado Pago — nunca chama a Direct Data antes do Pix);
    3. DIRECTD_TOKEN esta configurado (env secreto, nunca em log).

    Dedupe: o relatorio gerado fica em PAYMENTS[payment_id]["report"] e
    e devolvido sem nova chamada. Se uma tentativa falhar no meio, os
    produtos ja consultados com sucesso ficam em
    ["directd_partial"]["results"] e o retry so chama os que faltam
    (nao cobra duas vezes pelo mesmo produto).
    """
    if directd is None or not directd.is_enabled():
        return 503, {"error": "real data disabled", "simulated": True,
                     "detail": "DIRECTD_ENABLED=1 e DIRECTD_TOKEN sao "
                               "necessarios para dados reais"}
    with PAYMENTS_LOCK:
        entry = PAYMENTS.get(payment_id)
    if not entry:
        return 404, {"error": "payment not found"}
    if entry.get("report"):
        return 200, entry["report"]
    try:
        status = get_status(payment_id)
    except Exception as exc:
        return 502, {"error": "status check failed",
                     "detail": str(exc)[:200]}
    if str(status.get("status", "")).lower() != "approved":
        return 402, {"error": "payment not approved",
                     "status": status.get("status")}
    documento = entry.get("documento", "")
    try:
        token = directd.get_token()
    except directd.DirectDError as exc:
        return 503, {"error": str(exc)}
    previous = (entry.get("directd_partial") or {}).get("results") or {}
    try:
        result = directd.run_consultation(documento, token, previous=previous)
    except Exception as exc:
        return 502, {"error": "direct data failed",
                     "detail": str(exc)[:200]}
    # Trava de saldo: debita o custo real cobrado (inclusive parcial
    # em falha) e libera a reserva deste pagamento. Retry que reaproveita
    # produtos ja consultados retorna total_cost so dos novos produtos,
    # entao nao debita duas vezes pelo mesmo produto.
    saldo_debitar(payment_id, result.get("total_cost", 0.0))
    # Guarda o parcial para retry sem cobrar de novo os produtos ok.
    with PAYMENTS_LOCK:
        PAYMENTS[payment_id]["directd_partial"] = {
            "results": result.get("results", {}),
            "errors": result.get("errors", []),
        }
    if not result.get("ok"):
        # Log so ids e nomes de produtos; nunca token ou payload.
        sys.stderr.write("directd failed payment_id=%s errors=%s "
                         "cost_so_far=%.2f\n"
                         % (payment_id, ",".join(result.get("errors", [])),
                            result.get("total_cost", 0.0)))
        return 502, {"error": "direct data consultation failed",
                     "failed_products": result.get("errors", []),
                     "products": result.get("products", {}),
                     "total_cost_so_far": result.get("total_cost", 0.0)}
    data = directd.build_report(documento, result["results"])
    payload = {
        "real": True,
        "payment_id": payment_id,
        "documento": documento,
        "tipo": result["tipo"],
        "products": result["products"],
        "total_cost": result["total_cost"],
        "warnings": data.get("warnings", []),
        "data": data,
    }
    with PAYMENTS_LOCK:
        PAYMENTS[payment_id]["report"] = payload
    sys.stderr.write("directd ok payment_id=%s tipo=%s cost=%.2f\n"
                     % (payment_id, result["tipo"], result["total_cost"]))
    return 200, payload


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # Never log request bodies, QR codes or query strings (a query
        # could carry a secret); only method + path without "?".
        msg = fmt % args
        msg = re.sub(r"(\S+)\?[^\s\"]*", r"\1", msg)
        sys.stderr.write("%s - %s\n" % (self.address_string(), msg))

    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        if _origin_allowed(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, " + REPORT_TOKEN_HEADER)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    # Respostas com dado de cliente (relatorio, criacao do Pix):
    # nunca guardar em cache, nunca embutir em outro site, sem vazar
    # a URL de origem. O relatorio e JSON, mas o navegador nao deve
    # trata-lo como pagina nem farejar outro tipo de conteudo.
    SENSITIVE_HEADERS = {
        "Cache-Control": "no-store, no-cache, must-revalidate, private",
        "Pragma": "no-cache",
        "Expires": "0",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
        "Referrer-Policy": "no-referrer",
    }

    def _send_json(self, code, payload, sensitive=False):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self._cors_headers()
        self.send_header("Content-Type", "application/json")
        if sensitive:
            for name, value in self.SENSITIVE_HEADERS.items():
                self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_rate_limited(self, retry_after):
        body = json.dumps({"error": "too many requests",
                           "retry_after": retry_after}).encode()
        self.send_response(429)
        self._cors_headers()
        self.send_header("Content-Type", "application/json")
        self.send_header("Retry-After", str(retry_after))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, code, html):
        body = html.encode()
        self.send_response(code)
        self._cors_headers()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", ""):
            self._send_html(200, ROOT_HTML)
            return
        if path == "/health":
            self._send_json(200, {"status": "ok"})
            return
        if path == "/api/stats":
            self._send_json(200, stats_summary())
            return
        if path == "/api/saldo":
            self._send_json(200, saldo_status())
            return
        m = re.fullmatch(r"/api/report/(\d+)", path)
        if m:
            payment_id = m.group(1)
            limited, retry = _rate_limited("GET", "/api/report",
                                           _client_ip(self))
            if limited:
                self._send_rate_limited(retry)
                return
            # Link assinado: confere o codigo ANTES de qualquer dado
            # (nem confirma se o pagamento existe para quem nao tem o
            # codigo). O codigo nunca vai para o log.
            ok, motivo = report_access_ok(
                payment_id, self.headers.get(REPORT_TOKEN_HEADER, ""))
            if not ok:
                sys.stderr.write("report negado payment_id=%s motivo=%s\n"
                                 % (payment_id, motivo))
                self._send_json(403, {
                    "error": "acesso_negado",
                    "detail": "Este relatório só abre pelo aparelho "
                              "onde a consulta foi feita. Se você pagou "
                              "e não consegue abrir, fale com a gente "
                              "no WhatsApp.",
                    "whatsapp": saldo_status()["whatsapp"],
                }, sensitive=True)
                return
            code, payload = build_real_report(payment_id)
            self._send_json(code, payload, sensitive=True)
            return
        m = re.fullmatch(r"/api/mei/pix/(\d+)", path)
        if m:
            payment_id = m.group(1)
            limited, retry = _rate_limited("GET", "/api/mei/pix",
                                           _client_ip(self))
            if limited:
                self._send_rate_limited(retry)
                return
            try:
                status = mei_pix_status(payment_id)
            except Exception as exc:
                self._send_json(502, {"error": "status check failed", "detail": str(exc)[:200]})
                return
            sys.stderr.write("mei status payment_id=%s status=%s liberado=%s\n"
                             % (payment_id, status.get("status"),
                                status.get("liberado")))
            self._send_json(200, status)
            return
        m = re.fullmatch(r"/api/pix/(\d+)", path)
        if m:
            payment_id = m.group(1)
            try:
                status = get_status(payment_id)
            except Exception as exc:
                self._send_json(502, {"error": "status check failed", "detail": str(exc)[:200]})
                return
            with PAYMENTS_LOCK:
                PAYMENTS[payment_id] = {**PAYMENTS.get(payment_id, {}), **status}
            sys.stderr.write("status check payment_id=%s status=%s\n"
                             % (payment_id, status.get("status")))
            self._send_json(200, status)
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/stats":
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                body = json.loads(raw.decode() or "{}")
            except (ValueError, UnicodeDecodeError):
                self._send_json(400, {"error": "invalid JSON"})
                return
            limited, retry = _rate_limited("POST", "/api/stats",
                                           _client_ip(self))
            if limited:
                self._send_rate_limited(retry)
                return
            if stats_record(str(body.get("event", ""))):
                self._send_json(200, {"ok": True})
            else:
                self._send_json(400, {"error": "invalid event"})
            return
        if path == "/api/mei/pix":
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                body = json.loads(raw.decode() or "{}")
            except (ValueError, UnicodeDecodeError):
                self._send_json(400, {"error": "invalid JSON"})
                return
            limited, retry = _rate_limited("POST", "/api/mei/pix",
                                           _client_ip(self))
            if limited:
                self._send_rate_limited(retry)
                return
            # Sem CPF/CNPJ: so e-mail opcional (validado se vier).
            email = str(body.get("email") or "").strip()
            if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
                self._send_json(400, {"error": "email invalido"})
                return
            if not email:
                email = "cliente@meisemlimites.com.br"
            try:
                payment = create_mei_pix(email, body.get("cliente"))
            except Exception as exc:
                self._send_json(502, {"error": "failed to create Pix payment", "detail": str(exc)[:200]})
                return
            sys.stderr.write("mei pix created payment_id=%s status=%s\n"
                             % (payment["payment_id"], payment["status"]))
            self._send_json(200, payment, sensitive=True)
            return
        if path != "/api/pix":
            self._send_json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            body = json.loads(raw.decode() or "{}")
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"error": "invalid JSON"})
            return

        # Limite ANTES da validacao: pedido invalido tambem conta, para
        # que um abuso (mil pedidos invalidos/validos) seja barrado sem
        # chegar a criar Pix.
        limited, retry = _rate_limited("POST", "/api/pix", _client_ip(self))
        if limited:
            self._send_rate_limited(retry)
            return

        documento = re.sub(r"\D", "", str(body.get("documento", "")))
        if len(documento) not in (11, 14):
            self._send_json(400, {"error": "documento invalido: informe CPF (11 digitos) ou CNPJ (14 digitos)"})
            return
        email = str(body.get("email") or "test_user_123@testuser.com").strip()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            self._send_json(400, {"error": "email invalido"})
            return

        # Trava de saldo (2026-12-12): sem saldo estimado para esta
        # consulta, NAO gera Pix. O cliente nao paga por algo que nao
        # da para entregar; o site mostra indisponibilidade + WhatsApp.
        tipo = "PF" if len(documento) == 11 else "PJ"
        st = saldo_status()
        if st["trava_ativa"] and not st["pode_vender_" + tipo.lower()]:
            sys.stderr.write("pix recusado sem saldo tipo=%s livre=%.2f\n"
                             % (tipo, st["saldo_livre"]))
            self._send_json(503, {
                "error": "consultas_indisponiveis",
                "detail": "Consultas temporariamente indisponíveis. "
                          "Tente novamente em instantes.",
                "whatsapp": st["whatsapp"],
            })
            return

        report_code = new_report_code()
        try:
            payment = create_pix(email, report_code)
        except Exception as exc:
            self._send_json(502, {"error": "failed to create Pix payment", "detail": str(exc)[:200]})
            return

        with PAYMENTS_LOCK:
            PAYMENTS[payment["payment_id"]] = {
                "documento": documento,
                "status": payment["status"],
            }
        saldo_reservar(payment["payment_id"], tipo)
        # Link assinado (opcao 1): o codigo aleatorio ja foi gravado
        # na metadata do pagamento no MP; vai junto da criacao do Pix
        # e o site guarda no aparelho. Semeia o cache de verificacao.
        # Nunca vai para o log.
        payment["report_token"] = report_code
        with _REPORT_CODE_CACHE_LOCK:
            _REPORT_CODE_CACHE[str(payment["payment_id"])] = (
                report_code, time.time() + REPORT_CODE_CACHE_TTL)
        # Log only id + status. Never log qr_code or the full payload.
        sys.stderr.write("pix created payment_id=%s status=%s\n"
                         % (payment["payment_id"], payment["status"]))
        try:
            stats_record("pix_gerado")
        except Exception:
            pass
        self._send_json(200, payment, sensitive=True)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("VR CRED Pix server on port %d" % PORT, flush=True)
    server.serve_forever()
