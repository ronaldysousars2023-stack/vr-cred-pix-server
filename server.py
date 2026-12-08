"""VR CRED Pix server (stdlib only).

Generates one Mercado Pago Pix QR Code per consultation, R$ 1,00 (TESTE),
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

Run: python3 server.py   (port 8080 by default, override with PORT)
"""
import json
import os
import re
import subprocess
import sys
import threading
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

PORT = int(os.environ.get("PORT", "8080"))
AMOUNT = "1"
DESCRIPTION = "VR CRED - Rating Bancario Completo"
CREATE_HELPER = os.path.expanduser(
    "~/workspace/custom-connectors/custom.mercadopago/bin/create_pix_payment.py"
)
GET_HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "get_payment.py")

# CORS: put the public VR CRED site origin(s) here in production, e.g.
# ALLOWED_ORIGINS = ["https://muse.ai"]
# Default "*" is only for local testing, so the site can be tried from
# any origin while developing. Tighten it before going live.
ALLOWED_ORIGINS = ["*"]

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
<strong>R$ 1,00 (teste)</strong> quando o cliente clica em <strong>Consultar</strong>
no site da VR CRED.</p>
<p>Este endere&ccedil;o <strong>n&atilde;o &eacute; o site</strong> &mdash;
&eacute; s&oacute; o servidor de pagamento. O site abre pelo cart&atilde;o
no Muse.</p>
<p>Status: <code><a href="/health">/health</a></code></p>
</div></body></html>"""
# Never store a qr_code here beyond what is returned to the client once.
PAYMENTS = {}
PAYMENTS_LOCK = threading.Lock()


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


def create_pix(email):
    """Create a R$ 1,00 (TESTE) Pix payment.

    On Render/hosting: direct API call with MERCADO_PAGO_ACCESS_TOKEN.
    Locally (no env token): via the stored-credential helper.
    """
    if os.environ.get("MERCADO_PAGO_ACCESS_TOKEN"):
        data = mp_request("POST", "/v1/payments", {
            "transaction_amount": 1.0,
            "description": DESCRIPTION,
            "payment_method_id": "pix",
            "payer": {"email": email},
        })
        poi = data.get("point_of_interaction", {}).get("transaction_data", {})
        return {
            "payment_id": str(data.get("id")),
            "status": data.get("status"),
            "status_detail": data.get("status_detail"),
            "qr_code": poi.get("qr_code"),
            "qr_code_base64": poi.get("qr_code_base64"),
            "ticket_url": poi.get("ticket_url"),
        }
    data = run_helper([CREATE_HELPER, AMOUNT, DESCRIPTION, email])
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


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # Never log request bodies or QR codes; only method + path.
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _cors_headers(self):
        origin = self.headers.get("Origin", "")
        allowed = "*" if "*" in ALLOWED_ORIGINS else (
            origin if origin in ALLOWED_ORIGINS else ""
        )
        if allowed:
            self.send_header("Access-Control-Allow-Origin", allowed)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _send_json(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self._cors_headers()
        self.send_header("Content-Type", "application/json")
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

        documento = re.sub(r"\D", "", str(body.get("documento", "")))
        if len(documento) not in (11, 14):
            self._send_json(400, {"error": "documento invalido: informe CPF (11 digitos) ou CNPJ (14 digitos)"})
            return
        email = str(body.get("email") or "test_user_123@testuser.com").strip()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            self._send_json(400, {"error": "email invalido"})
            return

        try:
            payment = create_pix(email)
        except Exception as exc:
            self._send_json(502, {"error": "failed to create Pix payment", "detail": str(exc)[:200]})
            return

        with PAYMENTS_LOCK:
            PAYMENTS[payment["payment_id"]] = {
                "documento": documento,
                "status": payment["status"],
            }
        # Log only id + status. Never log qr_code or the full payload.
        sys.stderr.write("pix created payment_id=%s status=%s\n"
                         % (payment["payment_id"], payment["status"]))
        self._send_json(200, payment)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("VR CRED Pix server on port %d" % PORT, flush=True)
    server.serve_forever()
