"""Fetch a Mercado Pago payment by id.

Usage: python3 get_payment.py <payment_id>

Prints JSON with id, status, status_detail, qr_code and qr_code_base64.
The credential is never in this file: it comes from the registered
connection custom.mercadopago through dynamic_credentials.py, which
places a surrogate where the provider reads the key.
"""
import json
import sys
import urllib.request

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import add_surrogate_to_request, read_json_response


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


payment_id = sys.argv[1]
request = urllib.request.Request(
    "https://api.mercadopago.com/v1/payments/" + payment_id,
    method="GET",
)
add_surrogate_to_request(request, "custom.mercadopago", allowed_hosts=["api.mercadopago.com"])
with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as response:
    data = read_json_response(response)
    poi = data.get("point_of_interaction", {}).get("transaction_data", {})
    print(json.dumps({
        "id": data.get("id"),
        "status": data.get("status"),
        "status_detail": data.get("status_detail"),
        "qr_code": poi.get("qr_code"),
        "qr_code_base64": poi.get("qr_code_base64"),
        "ticket_url": poi.get("ticket_url"),
    }))
