import os
from html import escape

import requests


def payment_label(order):
    status = order.payment_status or "paid"
    if order.payment_method == "aba_payway":
        apv = f", APV {order.payment_apv}" if getattr(order, "payment_apv", None) else ""
        return f"ABA PayWay ({status}, ref {order.payment_ref}{apv})"
    return f"{order.payment_method or 'n/a'} ({status})"


def send_order_notification(order):
    """Send a formatted order alert to Telegram. Never raises; returns bool."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return False

    lines = [
        f"🛒 <b>New order #{order.id}</b>",
        f"👤 {escape(order.customer_name)}",
        f"📧 {escape(order.email)}",
        f"📞 {escape(order.phone)}",
        f"📍 {escape(order.address)}",
        f"💳 {escape(payment_label(order))}",
        "",
    ]
    for it in order.items:
        lines.append(
            f"• {escape(it.product_name)} × {it.quantity} = ${it.subtotal:.2f}"
        )
    lines += ["", f"💰 <b>Total: ${order.total:.2f}</b>"]

    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": "\n".join(lines), "parse_mode": "HTML"},
            timeout=10,
        )
        return resp.ok
    except requests.RequestException as exc:
        print(f"[telegram] failed: {exc}")
        return False
