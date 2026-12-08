"""ABA PayWay Payment Gateway API v1 integration (https://developer.payway.com.kh/).

Implements the official ABA PayWay API v1 specification (Sandbox & Production):
- QR API:                POST /api/payment-gateway/v1/payments/generate-qr (JSON)
- Purchase API:          POST /api/payment-gateway/v1/payments/purchase (form-data)
- Check Transaction API: POST /api/payment-gateway/v1/payments/check-transaction-2 (JSON)
- Transaction Detail:    POST /api/payment-gateway/v1/payments/transaction-detail (JSON)
- HMAC-SHA512 Base64 request signing + automatic retry on transient failures
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import requests

DEFAULT_SANDBOX_BASE_URL = "https://checkout-sandbox.payway.com.kh"
DEFAULT_QR_LIFETIME_MINUTES = 15
DEFAULT_QR_TEMPLATE = "template3_color"

# Official ABA PayWay QR API (/payments/generate-qr) 19-field HMAC-SHA512 order.
GENERATE_QR_HASH_ORDER = (
    "req_time",
    "merchant_id",
    "tran_id",
    "amount",
    "items",
    "first_name",
    "last_name",
    "email",
    "phone",
    "purchase_type",
    "payment_option",
    "callback_url",
    "return_deeplink",
    "currency",
    "custom_fields",
    "return_params",
    "payout",
    "lifetime",
    "qr_image_template",
)

# Official ABA PayWay Purchase API (/payments/purchase) HMAC-SHA512 order.
PURCHASE_HASH_ORDER = (
    "req_time",
    "merchant_id",
    "tran_id",
    "amount",
    "items",
    "shipping",
    "firstname",
    "lastname",
    "email",
    "phone",
    "type",
    "payment_option",
    "return_url",
    "cancel_url",
    "continue_success_url",
    "return_deeplink",
    "currency",
    "custom_fields",
    "return_params",
    "payout",
    "lifetime",
    "additional_params",
    "google_pay_token",
    "skip_success_page",
)

# Official ABA PayWay Check Transaction / Detail HMAC-SHA512 order.
CHECK_HASH_ORDER = ("req_time", "merchant_id", "tran_id")

# ABA PayWay check-transaction-2 payment_status_code mapping.
STATUS_CODE_MAP = {
    0: "paid",       # APPROVED / Pre-auth success
    2: "pending",    # PENDING
    3: "failed",     # DECLINED
    4: "refunded",   # REFUNDED
    7: "cancelled",  # CANCELLED
}


def _extract_origin(url: str) -> str:
    parsed = urlparse((url or "").strip())
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return DEFAULT_SANDBOX_BASE_URL


def get_config():
    """Read ABA PayWay settings from environment variables."""
    api_url = (
        os.getenv("PAYWAY_API_URL")
        or f"{DEFAULT_SANDBOX_BASE_URL}/api/payment-gateway/v1/payments/purchase"
    ).strip()
    origin = _extract_origin(api_url)
    generate_qr_url = (
        os.getenv("PAYWAY_GENERATE_QR_URL")
        or f"{origin}/api/payment-gateway/v1/payments/generate-qr"
    ).strip()
    check_url = (
        os.getenv("PAYWAY_CHECK_URL")
        or f"{origin}/api/payment-gateway/v1/payments/check-transaction-2"
    ).strip()
    detail_url = f"{origin}/api/payment-gateway/v1/payments/transaction-detail"

    checkout_mode = (os.getenv("PAYWAY_CHECKOUT_MODE") or "popup").strip().lower()
    if checkout_mode not in ("popup", "qr"):
        checkout_mode = "popup"

    return {
        "merchant_id": (os.getenv("PAYWAY_MERCHANT_ID") or "").strip(),
        "api_key": (os.getenv("PAYWAY_API_KEY") or "").strip(),
        "rsa_public_key": (os.getenv("PAYWAY_RSA_PUBLIC_KEY") or "").replace("\\n", "\n").strip(),
        "rsa_private_key": (os.getenv("PAYWAY_RSA_PRIVATE_KEY") or "").replace("\\n", "\n").strip(),
        "origin": origin,
        "api_url": api_url,
        "generate_qr_url": generate_qr_url,
        "check_url": check_url,
        "detail_url": detail_url,
        "public_url": (os.getenv("PAYWAY_PUBLIC_URL") or "").strip().rstrip("/"),
        "qr_template": (os.getenv("PAYWAY_QR_TEMPLATE") or DEFAULT_QR_TEMPLATE).strip(),
        "qr_lifetime": max(3, min(int(os.getenv("PAYWAY_QR_LIFETIME") or DEFAULT_QR_LIFETIME_MINUTES), 120)),
        "checkout_mode": checkout_mode,
        "is_sandbox": "sandbox" in origin.lower(),
    }


def is_configured():
    cfg = get_config()
    return bool(cfg["merchant_id"] and cfg["api_key"] and cfg["origin"])


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc_req_time():
    """Return current UTC time in ABA PayWay format YYYYMMDDHHmmss."""
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")


def make_hash(api_key: str, fields: dict, field_order: tuple) -> str:
    """Compute Base64(HMAC-SHA512(api_key, concatenated_fields))."""
    b4hash = "".join(str(fields.get(k, "")) for k in field_order)
    digest = hmac.new(api_key.encode("utf-8"), b4hash.encode("utf-8"), hashlib.sha512).digest()
    return base64.b64encode(digest).decode("ascii")


def generate_tran_id(order_id: int) -> str:
    """Generate a unique ABA PayWay transaction ID (alphanumeric, max 20 chars)."""
    suffix = secrets.token_hex(3).upper()  # 6 chars
    ts = str(int(time.time()))[-6:]        # 6 chars
    tran_id = f"MS{order_id}T{ts}{suffix}"
    return tran_id[:20]


def split_name(full_name: str) -> tuple[str, str]:
    parts = (full_name or "").strip().split(None, 1)
    if not parts:
        return "Customer", ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], parts[1]


def encode_items(items) -> str:
    """Base64-encode line items JSON array for ABA PayWay APIs."""
    payload = []
    for it in (items or []):
        if isinstance(it, dict):
            name = it.get("name") or (it["product"].name if "product" in it else "Item")
            qty = int(it.get("quantity", it.get("qty", 1)))
            price = round(float(it.get("price", it["product"].price if "product" in it else 0)), 2)
        else:
            name = it.product_name
            qty = int(it.quantity)
            price = round(float(it.unit_price), 2)
        payload.append({"name": str(name)[:100], "quantity": qty, "price": price})
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def format_amount(amount: float, currency: str = "USD") -> str:
    if (currency or "USD").upper() == "KHR":
        return str(int(round(float(amount))))
    return f"{float(amount):.2f}"


def _b64(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("ascii") if value else ""


def _post_with_retry(url, *, retries=3, backoff=0.5, timeout=15, **kwargs):
    """POST to ABA PayWay with automatic retry on network errors or 5xx responses."""
    last_exc = None
    resp = None
    for attempt in range(retries):
        try:
            resp = requests.post(url, timeout=timeout, **kwargs)
            if resp.status_code < 500:
                return resp, None
        except requests.RequestException as exc:
            last_exc = exc
        if attempt < retries - 1:
            time.sleep(backoff * (attempt + 1))
    return resp, last_exc


def build_generate_qr_payload(
    *,
    tran_id: str,
    amount: float,
    customer_name: str,
    email: str = "",
    phone: str = "",
    items=None,
    payment_option: str = "abapay_khqr",
    currency: str = "USD",
    callback_url: str = "",
    return_deeplink: str = "",
    custom_fields: str = "",
    return_params: str = "",
    payout: str = "",
    lifetime: int | None = None,
    qr_image_template: str | None = None,
    req_time: str | None = None,
    cfg: dict | None = None,
) -> dict:
    """Build and sign the official ABA PayWay QR API (/payments/generate-qr) JSON body."""
    cfg = cfg or get_config()
    if not cfg["merchant_id"] or not cfg["api_key"]:
        raise ValueError("ABA PayWay credentials are not configured.")

    first_name, last_name = split_name(customer_name)
    currency = (currency or "USD").upper()
    amt_value = int(round(float(amount))) if currency == "KHR" else round(float(amount), 2)
    life = int(lifetime if lifetime is not None else cfg["qr_lifetime"])
    life = max(3, min(life, 120))
    template = (qr_image_template or cfg["qr_template"] or DEFAULT_QR_TEMPLATE).strip()

    # Official QR API supports abapay_khqr, wechat, alipay
    opt = payment_option if payment_option in ("abapay_khqr", "wechat", "alipay") else "abapay_khqr"

    fields = {
        "req_time": req_time or utc_req_time(),
        "merchant_id": cfg["merchant_id"],
        "tran_id": str(tran_id)[:20],
        "first_name": first_name[:50],
        "last_name": last_name[:50],
        "email": (email or "").strip()[:100],
        "phone": (phone or "").strip()[:30],
        "amount": amt_value,
        "purchase_type": "purchase",
        "payment_option": opt,
        "items": encode_items(items) if items else "",
        "currency": currency,
        "callback_url": _b64(callback_url) if callback_url else "",
        "return_deeplink": return_deeplink or "",
        "custom_fields": custom_fields or "",
        "return_params": str(return_params)[:500] if return_params else "",
        "payout": payout or "",
        "lifetime": life,
        "qr_image_template": template,
    }
    fields["hash"] = make_hash(cfg["api_key"], fields, GENERATE_QR_HASH_ORDER)
    return fields


def generate_qr(
    *,
    tran_id: str,
    amount: float,
    customer_name: str,
    email: str = "",
    phone: str = "",
    items=None,
    payment_option: str = "abapay_khqr",
    currency: str = "USD",
    callback_url: str = "",
    return_deeplink: str = "",
    return_params: str = "",
    lifetime: int | None = None,
    qr_image_template: str | None = None,
    timeout: int = 15,
    retries: int = 3,
) -> dict:
    """Call official ABA PayWay QR API (/payments/generate-qr) with auto-retry.

    Returns branded KHQR card `qr_image`, raw EMVCo `qr_string`, `abapay_deeplink`,
    `outlet_name`, and UTC `expires_at`.
    """
    cfg = get_config()
    if not cfg["merchant_id"] or not cfg["api_key"]:
        return {"ok": False, "retryable": False, "error": "ABA PayWay is not configured on this server."}

    payload = build_generate_qr_payload(
        tran_id=tran_id,
        amount=amount,
        customer_name=customer_name,
        email=email,
        phone=phone,
        items=items,
        payment_option=payment_option,
        currency=currency,
        callback_url=callback_url,
        return_deeplink=return_deeplink,
        return_params=return_params,
        lifetime=lifetime,
        qr_image_template=qr_image_template,
        cfg=cfg,
    )

    resp, exc = _post_with_retry(
        cfg["generate_qr_url"], retries=retries, timeout=timeout, json=payload
    )
    if resp is None:
        return {"ok": False, "retryable": True, "error": f"Unable to reach ABA PayWay: {exc}"}

    try:
        data = resp.json()
    except ValueError:
        return {"ok": False, "retryable": True, "error": "Invalid JSON returned by ABA PayWay QR API."}

    status_obj = data.get("status") if isinstance(data.get("status"), dict) else {}
    code = str(status_obj.get("code", ""))
    if resp.ok and code in ("0", "00"):
        expires_at = utc_now() + timedelta(minutes=int(payload["lifetime"]))
        return {
            "ok": True,
            "mode": "qr",
            "tran_id": status_obj.get("tran_id") or tran_id,
            "qr_image": data.get("qrImage") or data.get("qr_image") or "",
            "qr_string": data.get("qrString") or data.get("qr_string") or "",
            "abapay_deeplink": data.get("abapay_deeplink") or "",
            "outlet_name": data.get("outlet_name") or "",
            "app_store": data.get("app_store") or "",
            "play_store": data.get("play_store") or "",
            "amount": float(data.get("amount") or amount),
            "currency": data.get("currency") or payload["currency"],
            "lifetime": int(payload["lifetime"]),
            "expires_at": expires_at,
            "raw": data,
        }

    msg = status_obj.get("message") or data.get("description") or f"HTTP {resp.status_code}"
    return {
        "ok": False,
        "retryable": resp.status_code >= 500,
        "error": f"ABA PayWay QR error: {msg}",
        "raw": data,
    }


def build_purchase_payload(
    *,
    tran_id: str,
    amount: float,
    customer_name: str,
    email: str = "",
    phone: str = "",
    items=None,
    payment_option: str = "abapay_khqr",
    currency: str = "USD",
    return_url: str = "",
    cancel_url: str = "",
    continue_success_url: str = "",
    return_params: str = "",
    lifetime: int | None = None,
    req_time: str | None = None,
    cfg: dict | None = None,
) -> dict:
    """Build and sign the ABA PayWay v1 Purchase API (/payments/purchase) payload."""
    cfg = cfg or get_config()
    if not cfg["merchant_id"] or not cfg["api_key"]:
        raise ValueError("ABA PayWay credentials are not configured.")

    firstname, lastname = split_name(customer_name)
    currency = (currency or "USD").upper()

    fields = {
        "req_time": req_time or utc_req_time(),
        "merchant_id": cfg["merchant_id"],
        "tran_id": str(tran_id)[:20],
        "amount": format_amount(amount, currency),
        "firstname": firstname[:50],
        "type": "purchase",
        "currency": currency,
    }
    if lastname:
        fields["lastname"] = lastname[:50]
    if items:
        fields["items"] = encode_items(items)
    if email:
        fields["email"] = email.strip()[:100]
    if phone:
        fields["phone"] = phone.strip()[:30]
    if payment_option:
        fields["payment_option"] = payment_option
    if return_url:
        fields["return_url"] = _b64(return_url)
    if cancel_url:
        fields["cancel_url"] = cancel_url
    if continue_success_url:
        fields["continue_success_url"] = continue_success_url
    if return_params:
        fields["return_params"] = str(return_params)[:500]
    if lifetime is not None:
        fields["lifetime"] = str(int(lifetime))

    fields["hash"] = make_hash(cfg["api_key"], fields, PURCHASE_HASH_ORDER)
    return fields


def build_popup_checkout(
    *,
    tran_id: str,
    amount: float,
    customer_name: str,
    email: str = "",
    phone: str = "",
    items=None,
    payment_option: str = "",
    currency: str = "USD",
    return_url: str = "",
    cancel_url: str = "",
    continue_success_url: str = "",
    return_params: str = "",
    lifetime: int | None = None,
) -> dict:
    """Build signed hidden form fields for ABA PayWay's checkout2-0.js popup modal.

    When `payment_option` is empty (""), ABA PayWay displays all enabled methods
    (ABA KHQR, ABA PAY, Visa/Mastercard/JCB/UnionPay cards) inside the popup.
    """
    cfg = get_config()
    if not cfg["merchant_id"] or not cfg["api_key"]:
        return {"ok": False, "error": "ABA PayWay is not configured on this server."}

    fields = build_purchase_payload(
        tran_id=tran_id,
        amount=amount,
        customer_name=customer_name,
        email=email,
        phone=phone,
        items=items,
        payment_option=payment_option or "",
        currency=currency,
        return_url=return_url,
        cancel_url=cancel_url,
        continue_success_url=continue_success_url,
        return_params=return_params,
        lifetime=lifetime,
        cfg=cfg,
    )
    # payment_gate=0 ensures ABA PayWay renders the full Hosted/Popup Checkout UI
    # (ABA KHQR + Visa/Mastercard + ABA PAY) rather than returning raw JSON.
    fields["payment_gate"] = "0"
    life = int(lifetime or cfg["qr_lifetime"])
    return {
        "ok": True,
        "mode": "popup",
        "tran_id": fields["tran_id"],
        "action_url": cfg["api_url"],
        "fields": fields,
        "amount": float(amount),
        "currency": fields["currency"],
        "lifetime": life,
        "expires_at": utc_now() + timedelta(minutes=life),
    }


def create_purchase(
    *,
    tran_id: str,
    amount: float,
    customer_name: str,
    email: str = "",
    phone: str = "",
    items=None,
    payment_option: str = "abapay_khqr",
    currency: str = "USD",
    return_url: str = "",
    cancel_url: str = "",
    continue_success_url: str = "",
    return_params: str = "",
    lifetime: int | None = None,
    timeout: int = 15,
    retries: int = 3,
) -> dict:
    """Create an ABA PayWay payment transaction.

    Uses the official QR API (/payments/generate-qr) for KHQR/ABA Mobile payments
    so customers get the official branded KHQR card, enforced lifetime, and
    `check-transaction-2` support, falling back to /payments/purchase if needed.
    """
    cfg = get_config()
    if not cfg["merchant_id"] or not cfg["api_key"]:
        return {"ok": False, "retryable": False, "error": "ABA PayWay is not configured on this server."}

    if payment_option in ("abapay_khqr", "abapay_khqr_deeplink", "wechat", "alipay"):
        qr_res = generate_qr(
            tran_id=tran_id,
            amount=amount,
            customer_name=customer_name,
            email=email,
            phone=phone,
            items=items,
            payment_option="abapay_khqr" if payment_option == "abapay_khqr_deeplink" else payment_option,
            currency=currency,
            callback_url=return_url,
            return_params=return_params,
            lifetime=lifetime,
            timeout=timeout,
            retries=retries,
        )
        if qr_res.get("ok"):
            return qr_res

    payload = build_purchase_payload(
        tran_id=tran_id,
        amount=amount,
        customer_name=customer_name,
        email=email,
        phone=phone,
        items=items,
        payment_option=payment_option,
        currency=currency,
        return_url=return_url,
        cancel_url=cancel_url,
        continue_success_url=continue_success_url,
        return_params=return_params,
        lifetime=lifetime,
        cfg=cfg,
    )

    resp, exc = _post_with_retry(cfg["api_url"], retries=retries, timeout=timeout, data=payload)
    if resp is None:
        return {"ok": False, "retryable": True, "error": f"Unable to reach ABA PayWay: {exc}"}

    ct = (resp.headers.get("content-type") or "").lower()
    if "json" in ct:
        try:
            data = resp.json()
        except ValueError:
            return {"ok": False, "retryable": True, "error": "Invalid JSON returned by ABA PayWay."}
        status_obj = data.get("status") if isinstance(data.get("status"), dict) else {}
        code = str(status_obj.get("code", ""))
        if resp.ok and code in ("00", "0"):
            expires_at = utc_now() + timedelta(minutes=int(lifetime or cfg["qr_lifetime"]))
            return {
                "ok": True,
                "mode": "qr",
                "tran_id": status_obj.get("tran_id") or tran_id,
                "qr_image": data.get("qrImage") or data.get("qr_image") or "",
                "qr_string": data.get("qrString") or data.get("qr_string") or "",
                "abapay_deeplink": data.get("abapay_deeplink") or "",
                "outlet_name": data.get("outlet_name") or "",
                "app_store": data.get("app_store") or "",
                "play_store": data.get("play_store") or "",
                "amount": float(amount),
                "currency": (currency or "USD").upper(),
                "lifetime": int(lifetime or cfg["qr_lifetime"]),
                "expires_at": expires_at,
                "raw": data,
            }
        msg = status_obj.get("message") or data.get("description") or f"HTTP {resp.status_code}"
        return {
            "ok": False,
            "retryable": resp.status_code >= 500,
            "error": f"ABA PayWay error: {msg}",
            "raw": data,
        }

    if resp.ok and resp.text:
        return {
            "ok": True,
            "mode": "html",
            "tran_id": tran_id,
            "html": resp.text,
            "api_url": cfg["api_url"],
            "payload": payload,
        }

    return {
        "ok": False,
        "retryable": resp.status_code >= 500,
        "error": f"ABA PayWay returned HTTP {resp.status_code}.",
    }


def check_transaction(tran_id: str, timeout: int = 15, retries: int = 3) -> dict:
    """Query ABA PayWay check-transaction-2 with automatic retry on transient errors."""
    cfg = get_config()
    if not cfg["merchant_id"] or not cfg["api_key"]:
        return {
            "ok": False, "paid": False, "retryable": False,
            "status": "error", "error": "ABA PayWay not configured.",
        }

    fields = {
        "req_time": utc_req_time(),
        "merchant_id": cfg["merchant_id"],
        "tran_id": str(tran_id),
    }
    fields["hash"] = make_hash(cfg["api_key"], fields, CHECK_HASH_ORDER)

    resp, exc = _post_with_retry(cfg["check_url"], retries=retries, timeout=timeout, json=fields)
    if resp is None:
        return {
            "ok": False, "paid": False, "retryable": True,
            "status": "pending", "payway_status": "RETRYING", "error": str(exc),
        }

    try:
        data = resp.json()
    except ValueError as err:
        return {
            "ok": False, "paid": False, "retryable": True,
            "status": "pending", "payway_status": "RETRYING", "error": str(err),
        }

    status_obj = data.get("status") if isinstance(data.get("status"), dict) else {}
    api_code = str(status_obj.get("code", ""))
    tx = data.get("data") if isinstance(data.get("data"), dict) else {}

    # Code 6 ("tran_id not found") can occur briefly right after creation before
    # ABA PayWay indexes the transaction — keep retrying as pending.
    if api_code == "6":
        return {
            "ok": True,
            "paid": False,
            "retryable": True,
            "status": "pending",
            "status_code": 2,
            "payway_status": "WAITING_SCAN",
            "apv": "",
            "bank_ref": "",
            "payer_account": "",
            "amount": 0.0,
            "currency": "",
            "payment_type": "",
            "transaction_date": "",
            "raw": data,
        }

    if not resp.ok or api_code not in ("00", "0"):
        return {
            "ok": False,
            "paid": False,
            "retryable": True,
            "status": "pending",
            "payway_status": "RETRYING",
            "error": status_obj.get("message") or f"API status {api_code}",
            "raw": data,
        }

    raw_code = tx.get("payment_status_code")
    try:
        code_int = int(raw_code)
    except (TypeError, ValueError):
        code_int = -1

    payway_status_text = (tx.get("payment_status") or "").upper()
    normalized = STATUS_CODE_MAP.get(code_int, "pending")
    is_paid = code_int == 0 or payway_status_text in ("APPROVED", "PRE-AUTH")

    try:
        paid_amount = float(tx.get("total_amount") or tx.get("payment_amount") or 0)
    except (TypeError, ValueError):
        paid_amount = 0.0

    return {
        "ok": True,
        "paid": is_paid,
        "retryable": not is_paid and normalized == "pending",
        "status": "paid" if is_paid else normalized,
        "status_code": code_int,
        "payway_status": payway_status_text or normalized.upper(),
        "apv": str(tx.get("apv") or ""),
        "bank_ref": str(tx.get("bank_ref") or ""),
        "payer_account": str(tx.get("payer_account") or ""),
        "amount": paid_amount,
        "currency": str(tx.get("payment_currency") or tx.get("original_currency") or ""),
        "payment_type": str(tx.get("payment_type") or ""),
        "transaction_date": str(tx.get("transaction_date") or ""),
        "raw": data,
    }


def get_transaction_detail(tran_id: str, timeout: int = 15, retries: int = 2) -> dict:
    """Query ABA PayWay /payments/transaction-detail for full transaction audit info."""
    cfg = get_config()
    if not cfg["merchant_id"] or not cfg["api_key"]:
        return {"ok": False, "error": "ABA PayWay not configured."}
    fields = {
        "req_time": utc_req_time(),
        "merchant_id": cfg["merchant_id"],
        "tran_id": str(tran_id),
    }
    fields["hash"] = make_hash(cfg["api_key"], fields, CHECK_HASH_ORDER)
    resp, exc = _post_with_retry(cfg["detail_url"], retries=retries, timeout=timeout, json=fields)
    if resp is None:
        return {"ok": False, "error": str(exc)}
    try:
        data = resp.json()
    except ValueError as err:
        return {"ok": False, "error": str(err)}
    status_obj = data.get("status") if isinstance(data.get("status"), dict) else {}
    ok = resp.ok and str(status_obj.get("code", "")) in ("0", "00")
    return {"ok": ok, "data": data.get("data") or {}, "status": status_obj, "raw": data}
