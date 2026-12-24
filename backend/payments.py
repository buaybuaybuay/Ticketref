import hashlib
import hmac
import json
import time
from typing import Dict, Iterable, Optional

import httpx


class PaymentProviderError(Exception):
    def __init__(self, message: str, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


class StripeGateway:
    def __init__(
        self,
        secret_key: str,
        http_client: Optional[httpx.Client] = None,
        api_base: str = "https://api.stripe.com/v1",
    ):
        self.secret_key = secret_key
        self.http = http_client or httpx.Client(timeout=15.0)
        self.api_base = api_base.rstrip("/")

    def _post(self, path: str, data: Iterable, idempotency_key: str) -> Dict[str, object]:
        try:
            response = self.http.post(
                self.api_base + path,
                data=dict(data),
                auth=(self.secret_key, ""),
                headers={"Idempotency-Key": idempotency_key},
            )
        except httpx.HTTPError as exc:
            raise PaymentProviderError("Payment provider request failed.", retryable=True) from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise PaymentProviderError("Payment provider returned an invalid response.", retryable=True) from exc
        if response.is_error:
            raise PaymentProviderError(
                "Payment provider rejected the request.", retryable=response.status_code >= 500
            )
        if not isinstance(payload, dict):
            raise PaymentProviderError("Payment provider returned an invalid response.", retryable=True)
        return payload

    def create_checkout_session(
        self,
        checkout_id: str,
        event_name: str,
        zone_name: str,
        quantity: int,
        amount_cents: int,
        payment_method: str,
        customer_email: str,
        return_url: str,
        expires_at: int,
    ) -> Dict[str, str]:
        data = [
            ("mode", "payment"),
            ("ui_mode", "embedded_page"),
            ("redirect_on_completion", "if_required"),
            ("payment_method_types[0]", payment_method),
            ("line_items[0][price_data][currency]", "thb"),
            ("line_items[0][price_data][unit_amount]", str(amount_cents // quantity)),
            ("line_items[0][price_data][product_data][name]", "{} - {}".format(event_name, zone_name)),
            ("line_items[0][quantity]", str(quantity)),
            ("customer_email", customer_email),
            ("customer_creation", "always"),
            ("return_url", return_url),
            ("expires_at", str(expires_at)),
            ("client_reference_id", checkout_id),
            ("metadata[checkout_id]", checkout_id),
        ]
        payload = self._post("/checkout/sessions", data, "checkout-{}".format(checkout_id))
        session_id = payload.get("id")
        client_secret = payload.get("client_secret")
        if not isinstance(session_id, str) or not session_id or not isinstance(client_secret, str) or not client_secret:
            raise PaymentProviderError("Payment provider returned an invalid checkout session.", retryable=True)
        return {"session_id": session_id, "client_secret": client_secret}

    def retrieve_checkout_session(self, session_id: str) -> Dict[str, str]:
        try:
            response = self.http.get(
                self.api_base + "/checkout/sessions/" + session_id,
                auth=(self.secret_key, ""),
            )
        except httpx.HTTPError as exc:
            raise PaymentProviderError("Payment provider request failed.", retryable=True) from exc
        try:
            payload = response.json()
        except ValueError as exc:
            raise PaymentProviderError("Payment provider returned an invalid response.", retryable=True) from exc
        if response.is_error:
            raise PaymentProviderError(
                "Payment provider rejected the request.", retryable=response.status_code >= 500
            )
        if (
            not isinstance(payload, dict)
            or payload.get("id") != session_id
            or not isinstance(payload.get("client_secret"), str)
            or not payload["client_secret"]
        ):
            raise PaymentProviderError("Payment provider returned an invalid checkout session.", retryable=True)
        return {"session_id": session_id, "client_secret": payload["client_secret"]}

    def create_refund(
        self,
        payment_intent_id: str,
        amount_cents: int,
        return_id: str,
    ) -> Dict[str, object]:
        payload = self._post(
            "/refunds",
            [
                ("payment_intent", payment_intent_id),
                ("amount", str(amount_cents)),
                ("metadata[return_id]", return_id),
            ],
            "refund-{}".format(return_id),
        )
        if not isinstance(payload.get("id"), str) or not isinstance(payload.get("status"), str):
            raise PaymentProviderError("Payment provider returned an invalid refund.", retryable=True)
        return payload


def verify_stripe_webhook(
    payload: bytes,
    signature_header: Optional[str],
    signing_secret: str,
    now: Optional[int] = None,
    tolerance_seconds: int = 300,
) -> Dict[str, object]:
    if not signature_header:
        raise ValueError("Missing Stripe signature.")
    parts = {}
    for item in signature_header.split(","):
        key, separator, value = item.partition("=")
        if separator:
            parts.setdefault(key, []).append(value)
    timestamps = parts.get("t", [])
    signatures = parts.get("v1", [])
    if not timestamps or not signatures:
        raise ValueError("Malformed Stripe signature.")
    try:
        timestamp = int(timestamps[0])
    except ValueError as exc:
        raise ValueError("Malformed Stripe signature timestamp.") from exc
    current_time = int(time.time()) if now is None else now
    if abs(current_time - timestamp) > tolerance_seconds:
        raise ValueError("Stripe signature timestamp is outside the tolerance window.")
    signed_payload = str(timestamp).encode("ascii") + b"." + payload
    expected = hmac.new(
        signing_secret.encode("utf-8"), signed_payload, hashlib.sha256
    ).hexdigest()
    if not any(hmac.compare_digest(expected, candidate) for candidate in signatures):
        raise ValueError("Stripe signature verification failed.")
    try:
        event = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid webhook JSON.") from exc
    if not isinstance(event, dict):
        raise ValueError("Invalid webhook event.")
    return event
