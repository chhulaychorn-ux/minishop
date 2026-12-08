import os
import re
import secrets
from functools import wraps

import uuid

from dotenv import load_dotenv
from flask import (Flask, abort, flash, jsonify, redirect, render_template, request,
                   session, url_for)
from sqlalchemy import inspect, text
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import secure_filename

load_dotenv()

import aba_payway  # noqa: E402
from models import (AdminUser, Customer, Order, OrderItem, PaymentTransaction,  # noqa: E402
                    Product, db)
from seed import seed_admin, seed_products  # noqa: E402
from telegram_service import send_order_notification  # noqa: E402

BASE_DIR = os.path.abspath(os.path.dirname(__file__))

app = Flask(__name__)
# Trust Render / reverse-proxy X-Forwarded-* headers so request.url_root uses https://
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY") or secrets.token_hex(32)
app.config["TEMPLATES_AUTO_RELOAD"] = os.getenv("FLASK_DEBUG") == "1" or not os.getenv("RENDER")
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
if os.getenv("RENDER") or os.getenv("FORCE_HTTPS") == "1":
    app.config["SESSION_COOKIE_SECURE"] = True


def get_database_uri():
    """DATABASE_URL if set (PostgreSQL), otherwise local SQLite fallback."""
    url = (os.getenv("DATABASE_URL") or "").strip()
    if not url:
        # Absolute path keeps the DB next to app.py (not in instance/).
        return "sqlite:///" + os.path.join(BASE_DIR, "minishop.db")
    # Heroku/Render-style URLs -> SQLAlchemy + psycopg 3 driver
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


app.config["SQLALCHEMY_DATABASE_URI"] = get_database_uri()
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024  # 5 MB uploads
UPLOAD_DIR = os.path.join(BASE_DIR, "static", "uploads")
ALLOWED_EXT = {"png", "jpg", "jpeg", "gif", "webp"}
os.makedirs(UPLOAD_DIR, exist_ok=True)
db.init_app(app)


def ensure_schema():
    """create_all() doesn't alter existing tables; add columns introduced later."""
    db.create_all()
    cols = {c["name"] for c in inspect(db.engine).get_columns("product")}
    if "is_active" not in cols:
        default = "TRUE" if db.engine.dialect.name == "postgresql" else "1"
        db.session.execute(text(
            f"ALTER TABLE product ADD COLUMN is_active BOOLEAN NOT NULL DEFAULT {default}"))
        db.session.commit()
    order_cols = {c["name"] for c in inspect(db.engine).get_columns("order")}
    if "customer_id" not in order_cols:
        db.session.execute(text(
            'ALTER TABLE "order" ADD COLUMN customer_id INTEGER REFERENCES customer (id)'))
        db.session.commit()
    for col, ddl in (("payment_method", "VARCHAR(20)"), ("payment_status", "VARCHAR(20)"),
                     ("payment_ref", "VARCHAR(40)"), ("payment_apv", "VARCHAR(40)"),
                     ("card_brand", "VARCHAR(20)"), ("card_last4", "VARCHAR(4)")):
        if col not in order_cols:
            db.session.execute(text(f'ALTER TABLE "order" ADD COLUMN {col} {ddl}'))
            db.session.commit()


with app.app_context():
    ensure_schema()
    seed_products()
    seed_admin()


# ---------- helpers ----------
def get_cart():
    return session.get("cart", {})


def cart_details():
    """Return (list of {product, qty, subtotal}, total). Drops vanished products."""
    cart = get_cart()
    items, total = [], 0.0
    cleaned = {}
    for pid, qty in cart.items():
        product = db.session.get(Product, int(pid))
        if not product or not product.is_active:
            continue
        cleaned[pid] = qty
        sub = product.price * qty
        total += sub
        items.append({"product": product, "qty": qty, "subtotal": sub})
    if cleaned != cart:
        session["cart"] = cleaned
    return items, total


def current_customer():
    cid = session.get("customer_id")
    return db.session.get(Customer, cid) if cid else None


@app.context_processor
def inject_globals():
    return {
        "cart_count": sum(get_cart().values()),
        "is_admin": session.get("is_admin", False),
        "customer": current_customer(),
    }


def safe_next(target):
    """Only allow same-site relative redirects (blocks open-redirect)."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return None


def login_customer(customer):
    cart = session.get("cart")
    session.clear()  # new session on login
    if cart:
        session["cart"] = cart
    session["customer_id"] = customer.id


def admin_required(view):
    @wraps(view)
    def wrapped(*a, **kw):
        if not session.get("is_admin"):
            flash("Please log in as admin.", "error")
            return redirect(url_for("admin_login"))
        return view(*a, **kw)
    return wrapped


def parse_qty(value, default=1):
    try:
        return max(0, min(int(value), 999))
    except (TypeError, ValueError):
        return default


# ---------- storefront ----------
@app.route("/")
def index():
    products = Product.query.filter_by(is_active=True).order_by(Product.id).all()
    return render_template("index.html", products=products)


@app.route("/product/<int:product_id>")
def product_detail(product_id):
    product = db.get_or_404(Product, product_id)
    if not product.is_active and not session.get("is_admin"):
        abort(404)
    return render_template("product_detail.html", product=product)


@app.route("/cart")
def cart():
    items, total = cart_details()
    return render_template("cart.html", items=items, total=total)


@app.route("/cart/add/<int:product_id>", methods=["POST"])
def cart_add(product_id):
    product = db.get_or_404(Product, product_id)
    if not product.is_active:
        abort(404)
    qty = parse_qty(request.form.get("quantity"), 1)
    if qty < 1:
        flash("Quantity must be at least 1.", "error")
        return redirect(url_for("product_detail", product_id=product_id))
    cart_ = get_cart()
    key = str(product_id)
    new_qty = cart_.get(key, 0) + qty
    if new_qty > product.stock:
        new_qty = product.stock
        flash(f"Only {product.stock} in stock; quantity adjusted.", "error")
    if new_qty < 1:
        flash("Sorry, this product is out of stock.", "error")
        return redirect(url_for("product_detail", product_id=product_id))
    cart_[key] = new_qty
    session["cart"] = cart_
    flash(f"Added {product.name} to your cart.", "success")
    return redirect(url_for("cart"))


@app.route("/cart/update/<int:product_id>", methods=["POST"])
def cart_update(product_id):
    cart_ = get_cart()
    key = str(product_id)
    product = db.session.get(Product, product_id)
    if key in cart_ and product:
        qty = parse_qty(request.form.get("quantity"), cart_[key])
        if qty == 0:
            del cart_[key]
        else:
            if qty > product.stock:
                qty = product.stock
                flash(f"Only {product.stock} in stock; quantity adjusted.", "error")
            cart_[key] = qty
        session["cart"] = cart_
    return redirect(url_for("cart"))


@app.route("/cart/remove/<int:product_id>", methods=["POST"])
def cart_remove(product_id):
    cart_ = get_cart()
    if cart_.pop(str(product_id), None) is not None:
        session["cart"] = cart_
        flash("Item removed.", "success")
    return redirect(url_for("cart"))


VALID_PAYWAY_OPTIONS = {"", "abapay_khqr", "cards", "abapay_khqr_deeplink"}


def _can_access_order(order):
    me = current_customer()
    return (
        session.get("last_order_id") == order.id
        or session.get("is_admin")
        or (me and order.customer_id == me.id)
    )


def _payway_base_url():
    pub = aba_payway.get_config()["public_url"]
    return pub if pub else request.url_root.rstrip("/")


def _normalize_payway_option(value, default="abapay_khqr"):
    val = (value if value is not None else default).strip()
    return val if val in VALID_PAYWAY_OPTIONS else default


def _tx_to_dict(tx):
    return {
        "ok": True,
        "tran_id": tx.tran_id,
        "payment_option": tx.payment_option,
        "amount": round(float(tx.amount), 2),
        "currency": tx.currency,
        "status": tx.status,
        "payway_status": tx.payway_status or "PENDING",
        "outlet_name": tx.outlet_name or "",
        "qr_image": tx.qr_image or "",
        "qr_string": tx.qr_string or "",
        "abapay_deeplink": tx.abapay_deeplink or "",
        "expires_in": tx.expires_in_seconds,
        "is_expired": tx.is_expired,
        "is_sandbox": aba_payway.get_config()["is_sandbox"],
    }


def _create_tx_row(res, *, order_id, payment_option, amount):
    tx = PaymentTransaction(
        order_id=order_id,
        tran_id=res["tran_id"],
        payment_option=payment_option,
        amount=round(float(amount), 2),
        currency=res.get("currency") or "USD",
        status="pending",
        payway_status="PENDING",
        outlet_name=res.get("outlet_name") or "",
        qr_string=res.get("qr_string") or "",
        qr_image=res.get("qr_image") or "",
        abapay_deeplink=res.get("abapay_deeplink") or "",
        expires_at=res.get("expires_at"),
    )
    db.session.add(tx)
    return tx


def _initiate_payway_for_order(order, payment_option=""):
    """Create and persist a new ABA PayWay transaction for an existing pending order."""
    cfg = aba_payway.get_config()
    base = _payway_base_url()
    default_opt = "" if cfg["checkout_mode"] == "popup" else "abapay_khqr"
    opt = _normalize_payway_option(payment_option, default=default_opt)
    tran_id = aba_payway.generate_tran_id(order.id)

    if cfg["checkout_mode"] == "popup":
        res = aba_payway.build_popup_checkout(
            tran_id=tran_id,
            amount=order.total,
            customer_name=order.customer_name,
            email=order.email,
            phone=order.phone,
            items=order.items,
            payment_option=opt,
            currency="USD",
            return_url=f"{base}{url_for('api_payway_callback')}",
            continue_success_url=f"{base}{url_for('payway_return', order_id=order.id)}",
            cancel_url=f"{base}{url_for('payway_page', order_id=order.id)}",
            return_params=str(order.id),
        )
        if res.get("ok"):
            order.payment_ref = res["tran_id"]
            tx = _create_tx_row(res, order_id=order.id, payment_option=opt or "all", amount=order.total)
            return res, tx
        return res, None

    res = aba_payway.create_purchase(
        tran_id=tran_id,
        amount=order.total,
        customer_name=order.customer_name,
        email=order.email,
        phone=order.phone,
        items=order.items,
        payment_option=opt or "abapay_khqr",
        currency="USD",
        return_url=f"{base}{url_for('api_payway_callback')}",
        continue_success_url=f"{base}{url_for('payway_return', order_id=order.id)}",
        cancel_url=f"{base}{url_for('payway_page', order_id=order.id)}",
        return_params=str(order.id),
    )
    if res.get("ok"):
        actual_tid = res.get("tran_id") or tran_id
        res["tran_id"] = actual_tid
        order.payment_ref = actual_tid
        tx = _create_tx_row(res, order_id=order.id, payment_option=opt or "abapay_khqr", amount=order.total)
        return res, tx
    return res, None


def _restore_order_stock(order):
    """Return reserved quantities to active products when a pending order is cancelled/failed."""
    for it in order.items:
        if it.product_id:
            p = db.session.get(Product, it.product_id)
            if p:
                p.stock += it.quantity


def _sync_tx_fields(tx, check_result):
    if not tx:
        return
    if check_result.get("payway_status"):
        tx.payway_status = check_result["payway_status"]
    if check_result.get("apv"):
        tx.apv = check_result["apv"]
    if check_result.get("bank_ref"):
        tx.bank_ref = check_result["bank_ref"]
    if check_result.get("payer_account"):
        tx.payer_account = check_result["payer_account"]
    if check_result.get("paid"):
        tx.status = "paid"
    elif check_result.get("status") in ("failed", "cancelled", "refunded"):
        tx.status = check_result["status"]


def _finalize_payway_order(order, check_result, tx=None):
    """Mark an ABA PayWay order paid after server-side verification, idempotently."""
    if not (check_result.get("ok") and check_result.get("paid")):
        return False
    paid_amount = float(check_result.get("amount") or 0)
    if paid_amount > 0 and abs(paid_amount - float(order.total)) > 0.01:
        return False
    _sync_tx_fields(tx or order.latest_transaction, check_result)
    if order.payment_status != "paid":
        order.payment_status = "paid"
        if tx and tx.tran_id:
            order.payment_ref = tx.tran_id
        if check_result.get("apv"):
            order.payment_apv = check_result["apv"]
        db.session.commit()
        send_order_notification(order)
    else:
        db.session.commit()
    return True


@app.route("/checkout", methods=["GET", "POST"])
def checkout():
    items, total = cart_details()
    if not items:
        flash("Your cart is empty.", "error")
        return redirect(url_for("index"))

    payway_cfg = aba_payway.get_config()
    payway_enabled = aba_payway.is_configured()
    form = {}
    me = current_customer()
    if me and request.method == "GET":
        form = {"name": me.name, "email": me.email}
    if request.method == "POST":
        form = {k: request.form.get(k, "").strip() for k in ("name", "email", "phone", "address")}
        errors = []
        if not form["name"]:
            errors.append("Name is required.")
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", form["email"]):
            errors.append("A valid email is required.")
        if len(re.sub(r"\D", "", form["phone"])) < 7:
            errors.append("A valid phone number is required.")
        if not form["address"]:
            errors.append("Address is required.")
        for it in items:
            if it["qty"] > it["product"].stock:
                errors.append(f"Not enough stock for {it['product'].name} (available: {it['product'].stock}).")
        payment_option = _normalize_payway_option(
            request.form.get("payment_option"),
            default="" if payway_cfg["checkout_mode"] == "popup" else "abapay_khqr",
        )
        form["payment_option"] = payment_option
        if not payway_enabled:
            errors.append("ABA PayWay is not configured on this server.")
        if errors:
            for e in errors:
                flash(e, "error")
        else:
            rounded_total = round(total, 2)
            req_tran_id = (request.form.get("payway_tran_id") or "").strip()
            sess_tran_id = session.get("checkout_payway_tran_id")
            existing_tx = None
            if req_tran_id and req_tran_id == sess_tran_id:
                cand = PaymentTransaction.query.filter_by(tran_id=req_tran_id, order_id=None).first()
                if cand and not cand.is_expired and abs(float(cand.amount) - rounded_total) < 0.01:
                    existing_tx = cand

            order = Order(customer_name=form["name"], email=form["email"],
                          phone=form["phone"], address=form["address"], total=rounded_total,
                          customer_id=me.id if me else None,
                          payment_method="aba_payway", payment_status="pending")
            for it in items:
                p = it["product"]
                order.items.append(OrderItem(product_id=p.id, product_name=p.name,
                                             unit_price=p.price, quantity=it["qty"]))
            db.session.add(order)
            db.session.flush()  # assign order.id

            if existing_tx:
                existing_tx.order_id = order.id
                order.payment_ref = existing_tx.tran_id
                chk = aba_payway.check_transaction(existing_tx.tran_id)
                _sync_tx_fields(existing_tx, chk)
                already_paid = (
                    chk.get("ok")
                    and chk.get("paid")
                    and (
                        float(chk.get("amount") or 0) == 0
                        or abs(float(chk.get("amount")) - rounded_total) <= 0.01
                    )
                )
                for it in items:
                    it["product"].stock -= it["qty"]
                if already_paid:
                    order.payment_status = "paid"
                    if chk.get("apv"):
                        order.payment_apv = chk["apv"]
                    db.session.commit()
                    session.pop("checkout_payway_tran_id", None)
                    session.pop("cart", None)
                    session["last_order_id"] = order.id
                    send_order_notification(order)
                    return redirect(url_for("confirmation", order_id=order.id))
                db.session.commit()
                session.pop("checkout_payway_tran_id", None)
                session.pop("cart", None)
                session["last_order_id"] = order.id
                return redirect(url_for("payway_page", order_id=order.id))

            res, _ = _initiate_payway_for_order(order, payment_option=payment_option)
            if not res.get("ok"):
                db.session.rollback()
                flash(res.get("error") or "Could not initiate ABA PayWay payment.", "error")
            else:
                for it in items:
                    it["product"].stock -= it["qty"]
                db.session.commit()
                session.pop("checkout_payway_tran_id", None)
                session.pop("cart", None)
                session["last_order_id"] = order.id
                return redirect(url_for("payway_page", order_id=order.id))

    return render_template("checkout.html", items=items, total=total, form=form,
                           payway_enabled=payway_enabled,
                           payway_sandbox=payway_cfg["is_sandbox"],
                           payway_mode=payway_cfg["checkout_mode"],
                           payway_api_url=payway_cfg["api_url"])


@app.route("/api/payway/prepare-checkout", methods=["POST"])
def api_payway_prepare_checkout():
    """Validate checkout form, create a pending order, and return signed checkout2-0.js fields."""
    if not aba_payway.is_configured():
        return jsonify({"ok": False, "error": "ABA PayWay is not configured."}), 503

    body = request.get_json(silent=True) or request.form
    payment_option = _normalize_payway_option(body.get("payment_option"), default="")

    # If retrying/reopening popup for an already-created pending order from this session:
    existing_oid = body.get("order_id")
    if existing_oid:
        try:
            oid = int(existing_oid)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "Invalid order_id."}), 400
        order = db.session.get(Order, oid)
        if not order or not _can_access_order(order):
            return jsonify({"ok": False, "error": "Order not found."}), 404
        if order.payment_status == "paid":
            return jsonify({"ok": True, "paid": True, "order_id": order.id,
                            "redirect": url_for("confirmation", order_id=order.id)})
        res, tx = _initiate_payway_for_order(order, payment_option=payment_option)
        if not res.get("ok") or not tx:
            db.session.rollback()
            return jsonify({"ok": False, "error": res.get("error", "Could not prepare ABA PayWay.")}), 502
        db.session.commit()
        return jsonify({
            "ok": True,
            "paid": False,
            "order_id": order.id,
            "tran_id": tx.tran_id,
            "amount": round(float(order.total), 2),
            "action_url": res.get("action_url", aba_payway.get_config()["api_url"]),
            "fields": res.get("fields", {}),
            "status_url": url_for("api_payway_status", order_id=order.id),
            "retry_url": url_for("api_payway_retry", order_id=order.id),
            "pay_url": url_for("payway_page", order_id=order.id),
            "cancel_url": url_for("payway_cancel", order_id=order.id),
        })

    items, total = cart_details()
    if not items or total <= 0:
        return jsonify({"ok": False, "error": "Your cart is empty."}), 400

    form = {k: str(body.get(k) or "").strip() for k in ("name", "email", "phone", "address")}
    errors = []
    if not form["name"]:
        errors.append("Full name is required.")
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", form["email"]):
        errors.append("A valid email is required.")
    if len(re.sub(r"\D", "", form["phone"])) < 7:
        errors.append("A valid phone number is required.")
    if not form["address"]:
        errors.append("Shipping address is required.")
    for it in items:
        if it["qty"] > it["product"].stock:
            errors.append(f"Not enough stock for {it['product'].name} (available: {it['product'].stock}).")
    if errors:
        return jsonify({"ok": False, "error": " ".join(errors), "errors": errors}), 400

    me = current_customer()
    order = Order(
        customer_name=form["name"],
        email=form["email"],
        phone=form["phone"],
        address=form["address"],
        total=round(total, 2),
        customer_id=me.id if me else None,
        payment_method="aba_payway",
        payment_status="pending",
    )
    for it in items:
        p = it["product"]
        order.items.append(OrderItem(product_id=p.id, product_name=p.name,
                                     unit_price=p.price, quantity=it["qty"]))
    db.session.add(order)
    db.session.flush()

    res, tx = _initiate_payway_for_order(order, payment_option=payment_option)
    if not res.get("ok") or not tx:
        db.session.rollback()
        return jsonify({"ok": False, "error": res.get("error", "Could not prepare ABA PayWay.")}), 502

    for it in items:
        it["product"].stock -= it["qty"]
    db.session.commit()
    session.pop("checkout_payway_tran_id", None)
    session.pop("cart", None)
    session["last_order_id"] = order.id

    return jsonify({
        "ok": True,
        "paid": False,
        "order_id": order.id,
        "tran_id": tx.tran_id,
        "amount": round(float(order.total), 2),
        "action_url": res.get("action_url", aba_payway.get_config()["api_url"]),
        "fields": res.get("fields", {}),
        "status_url": url_for("api_payway_status", order_id=order.id),
        "retry_url": url_for("api_payway_retry", order_id=order.id),
        "pay_url": url_for("payway_page", order_id=order.id),
        "cancel_url": url_for("payway_cancel", order_id=order.id),
    })


@app.route("/api/payway/checkout-qr", methods=["POST"])
def api_payway_checkout_qr():
    """Generate (or reuse) a persisted ABA PayWay KHQR code for the current checkout cart."""
    if not aba_payway.is_configured():
        return jsonify({"ok": False, "error": "ABA PayWay is not configured."}), 503
    items, total = cart_details()
    if not items or total <= 0:
        return jsonify({"ok": False, "error": "Your cart is empty."}), 400

    body = request.get_json(silent=True) or request.form
    payment_option = _normalize_payway_option(body.get("payment_option"))
    force_new = str(body.get("force_new") or "").lower() in ("1", "true", "yes")
    rounded_total = round(total, 2)

    existing_tid = session.get("checkout_payway_tran_id")
    if existing_tid and not force_new:
        tx = PaymentTransaction.query.filter_by(tran_id=existing_tid, order_id=None).first()
        if (
            tx
            and tx.status == "pending"
            and not tx.is_expired
            and abs(float(tx.amount) - rounded_total) < 0.01
            and tx.payment_option == payment_option
        ):
            return jsonify(_tx_to_dict(tx))

    me = current_customer()
    customer_name = (body.get("name") or (me.name if me else "Customer")).strip() or "Customer"
    email = (body.get("email") or (me.email if me else "")).strip()
    phone = (body.get("phone") or "").strip()

    base = _payway_base_url()
    tran_id = aba_payway.generate_tran_id(0)
    res = aba_payway.create_purchase(
        tran_id=tran_id,
        amount=rounded_total,
        customer_name=customer_name,
        email=email,
        phone=phone,
        items=items,
        payment_option=payment_option,
        currency="USD",
        return_url=f"{base}{url_for('api_payway_callback')}",
    )
    if not res.get("ok"):
        return jsonify({"ok": False, "error": res.get("error", "Could not generate ABA PayWay QR.")}), 502

    res["tran_id"] = res.get("tran_id") or tran_id
    tx = _create_tx_row(res, order_id=None, payment_option=payment_option, amount=rounded_total)
    db.session.commit()
    session["checkout_payway_tran_id"] = tx.tran_id
    return jsonify(_tx_to_dict(tx))


@app.route("/api/payway/check-tran/<tran_id>")
def api_payway_check_tran(tran_id):
    """Check live ABA PayWay status for a checkout QR transaction before order submit."""
    if session.get("checkout_payway_tran_id") != tran_id and not session.get("is_admin"):
        abort(404)
    tx = PaymentTransaction.query.filter_by(tran_id=tran_id).first()
    res = aba_payway.check_transaction(tran_id)
    if tx and res.get("ok"):
        _sync_tx_fields(tx, res)
        db.session.commit()
    return jsonify({
        "ok": res.get("ok", False),
        "paid": bool(res.get("paid")),
        "retryable": bool(res.get("retryable", not res.get("paid"))),
        "status": res.get("status", "pending"),
        "payway_status": res.get("payway_status", "PENDING"),
        "apv": res.get("apv", ""),
        "amount": res.get("amount", 0),
        "expires_in": tx.expires_in_seconds if tx else 0,
        "error": res.get("error", ""),
    })


@app.route("/pay/aba/<int:order_id>")
def payway_page(order_id):
    order = db.get_or_404(Order, order_id)
    if not _can_access_order(order) or order.payment_method != "aba_payway":
        abort(404)
    if order.payment_status == "paid":
        return redirect(url_for("confirmation", order_id=order.id))
    if order.payment_status in ("cancelled", "failed", "refunded"):
        return redirect(url_for("confirmation", order_id=order.id))

    cfg = aba_payway.get_config()
    tx = order.latest_transaction
    popup_data = None

    if cfg["checkout_mode"] == "popup":
        # Always generate a fresh signed popup payload so AbaPayway.checkout() opens cleanly.
        opt = "" if (not tx or tx.payment_option == "all") else tx.payment_option
        res, tx = _initiate_payway_for_order(order, payment_option=opt)
        if res.get("ok") and tx:
            db.session.commit()
            popup_data = res
        else:
            db.session.rollback()
            flash(res.get("error") or "Could not prepare ABA PayWay popup.", "error")
    elif not tx or tx.is_expired or not tx.qr_image:
        res, tx = _initiate_payway_for_order(order)
        if res.get("ok") and tx:
            db.session.commit()
        else:
            db.session.rollback()
            flash(res.get("error") or "Could not refresh ABA PayWay QR code.", "error")

    payway_view = _tx_to_dict(tx) if tx else {}
    return render_template(
        "pay_aba.html",
        order=order,
        payway=payway_view,
        popup=popup_data or {},
        payway_mode=cfg["checkout_mode"],
        payway_sandbox=cfg["is_sandbox"],
    )


@app.route("/pay/aba/<int:order_id>/return")
def payway_return(order_id):
    order = db.get_or_404(Order, order_id)
    if not _can_access_order(order) or order.payment_method != "aba_payway":
        abort(404)
    if order.payment_status == "pending" and order.payment_ref:
        res = aba_payway.check_transaction(order.payment_ref)
        if _finalize_payway_order(order, res, tx=order.latest_transaction):
            flash("Payment confirmed via ABA PayWay!", "success")
            return redirect(url_for("confirmation", order_id=order.id))
    if order.payment_status == "paid":
        return redirect(url_for("confirmation", order_id=order.id))
    return redirect(url_for("payway_page", order_id=order.id))


@app.route("/pay/aba/<int:order_id>/cancel", methods=["POST"])
def payway_cancel(order_id):
    order = db.get_or_404(Order, order_id)
    if not _can_access_order(order) or order.payment_method != "aba_payway":
        abort(404)
    if order.payment_status == "pending":
        order.payment_status = "cancelled"
        for tx in order.transactions:
            if tx.status == "pending":
                tx.status = "cancelled"
                tx.payway_status = "CANCELLED"
        _restore_order_stock(order)
        db.session.commit()
        flash("ABA PayWay payment cancelled.", "success")
    return redirect(url_for("confirmation", order_id=order.id))


@app.route("/api/payway/create", methods=["POST"])
def api_payway_create():
    """JSON API to create/refresh an ABA PayWay KHQR transaction for a pending order."""
    if not aba_payway.is_configured():
        return jsonify({"ok": False, "error": "ABA PayWay is not configured."}), 503
    body = request.get_json(silent=True) or request.form
    try:
        order_id = int(body.get("order_id", 0))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Valid order_id is required."}), 400
    order = db.session.get(Order, order_id)
    if not order or not _can_access_order(order):
        return jsonify({"ok": False, "error": "Order not found."}), 404
    if order.payment_status == "paid":
        return jsonify({"ok": False, "error": "Order is already paid."}), 400
    if order.payment_method != "aba_payway":
        order.payment_method = "aba_payway"
        order.payment_status = "pending"

    res, tx = _initiate_payway_for_order(order, payment_option=body.get("payment_option"))
    if not res.get("ok") or not tx:
        db.session.rollback()
        return jsonify({"ok": False, "error": res.get("error", "PayWay error")}), 502
    db.session.commit()
    out = _tx_to_dict(tx)
    out.update({"order_id": order.id, "status_url": url_for("api_payway_status", order_id=order.id)})
    return jsonify(out)


@app.route("/api/payway/status/<int:order_id>")
def api_payway_status(order_id):
    """Poll ABA PayWay check-transaction-2 for live payment status."""
    order = db.get_or_404(Order, order_id)
    if not _can_access_order(order):
        abort(404)
    if order.payment_status == "paid":
        return jsonify({
            "ok": True,
            "paid": True,
            "status": "paid",
            "apv": order.payment_apv or "",
            "redirect": url_for("confirmation", order_id=order.id),
        })
    if order.payment_status in ("cancelled", "failed", "refunded"):
        return jsonify({"ok": True, "paid": False, "status": order.payment_status})
    if not order.payment_ref:
        return jsonify({"ok": False, "paid": False, "status": order.payment_status or "pending",
                        "error": "Missing transaction reference."}), 400

    tx = order.latest_transaction
    res = aba_payway.check_transaction(order.payment_ref)
    if _finalize_payway_order(order, res, tx=tx):
        return jsonify({
            "ok": True,
            "paid": True,
            "status": "paid",
            "apv": order.payment_apv or "",
            "redirect": url_for("confirmation", order_id=order.id),
        })

    if res.get("ok"):
        _sync_tx_fields(tx, res)
        if res.get("status") in ("failed", "cancelled") and order.payment_status == "pending":
            order.payment_status = res["status"]
            _restore_order_stock(order)
            db.session.commit()
            return jsonify({"ok": True, "paid": False, "status": order.payment_status,
                            "payway_status": res.get("payway_status", "")})
        db.session.commit()

    return jsonify({
        "ok": res.get("ok", False),
        "paid": False,
        "retryable": bool(res.get("retryable", True)),
        "status": order.payment_status or "pending",
        "payway_status": res.get("payway_status", "PENDING"),
        "expires_in": tx.expires_in_seconds if tx else 0,
        "error": res.get("error", ""),
    })


@app.route("/api/payway/retry/<int:order_id>", methods=["POST"])
def api_payway_retry(order_id):
    """Generate a brand-new ABA PayWay transaction & QR for a pending/failed order."""
    order = db.get_or_404(Order, order_id)
    if not _can_access_order(order) or order.payment_method != "aba_payway":
        abort(404)
    if order.payment_status == "paid":
        return jsonify({
            "ok": True, "paid": True, "status": "paid",
            "redirect": url_for("confirmation", order_id=order.id),
        })
    if order.payment_status == "cancelled":
        return jsonify({"ok": False, "error": "Order was cancelled."}), 400

    re_reserve = order.payment_status == "failed"
    if re_reserve:
        for it in order.items:
            if it.product_id:
                p = db.session.get(Product, it.product_id)
                if not p or p.stock < it.quantity:
                    return jsonify({"ok": False, "error": f"Not enough stock for {it.product_name}."}), 409

    body = request.get_json(silent=True) or request.form
    opt = body.get("payment_option")
    res, tx = _initiate_payway_for_order(order, payment_option=opt)
    if not res.get("ok") or not tx:
        db.session.rollback()
        return jsonify({"ok": False, "retryable": True,
                        "error": res.get("error", "Could not retry ABA PayWay transaction.")}), 502

    if re_reserve:
        for it in order.items:
            if it.product_id:
                p = db.session.get(Product, it.product_id)
                if p:
                    p.stock -= it.quantity
        order.payment_status = "pending"

    db.session.commit()
    out = _tx_to_dict(tx)
    out.update({"paid": False, "order_id": order.id})
    if res.get("mode") == "popup":
        out.update({"mode": "popup", "action_url": res.get("action_url", ""), "fields": res.get("fields", {})})
    return jsonify(out)


@app.route("/api/payway/callback", methods=["POST"])
def api_payway_callback():
    """Server-to-server pushback webhook called by ABA PayWay on payment updates.

    Always verifies the transaction directly against ABA PayWay's
    check-transaction-2 endpoint before marking an order paid.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = request.form.to_dict()
    tran_id = (data.get("tran_id") or "").strip()
    if not tran_id:
        return jsonify({"ok": False, "error": "tran_id is required."}), 400

    tx = PaymentTransaction.query.filter_by(tran_id=tran_id).first()
    order = tx.order if (tx and tx.order_id) else Order.query.filter_by(payment_ref=tran_id).first()
    if not order:
        return jsonify({"ok": False, "error": "Transaction not found."}), 404

    if order.payment_status == "paid":
        return jsonify({"ok": True, "order_id": order.id, "payment_status": "paid"})

    res = aba_payway.check_transaction(tran_id)
    if _finalize_payway_order(order, res, tx=tx):
        return jsonify({"ok": True, "order_id": order.id, "payment_status": "paid"})

    if res.get("ok"):
        _sync_tx_fields(tx, res)
        if res.get("status") in ("failed", "cancelled") and order.payment_status == "pending":
            order.payment_status = res["status"]
            _restore_order_stock(order)
        db.session.commit()

    return jsonify({"ok": True, "order_id": order.id, "payment_status": order.payment_status})


@app.route("/confirmation/<int:order_id>")
def confirmation(order_id):
    order = db.get_or_404(Order, order_id)
    # Visible to the browser session that placed it, the owning customer, or admin.
    if not _can_access_order(order):
        abort(404)
    return render_template("confirmation.html", order=order)


# ---------- customer accounts ----------
@app.route("/register", methods=["GET", "POST"])
def register():
    if current_customer():
        return redirect(url_for("index"))
    form = {}
    if request.method == "POST":
        form = {k: request.form.get(k, "").strip() for k in ("name", "email")}
        form["email"] = form["email"].lower()
        password = request.form.get("password", "")
        errors = []
        if not form["name"]:
            errors.append("Name is required.")
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", form["email"]):
            errors.append("A valid email is required.")
        if len(password) < 6:
            errors.append("Password must be at least 6 characters.")
        if password != request.form.get("confirm", ""):
            errors.append("Passwords do not match.")
        if not errors and Customer.query.filter_by(email=form["email"]).first():
            errors.append("An account with this email already exists.")
        if errors:
            for e in errors:
                flash(e, "error")
        else:
            c = Customer(name=form["name"], email=form["email"])
            c.set_password(password)
            db.session.add(c)
            db.session.commit()
            login_customer(c)
            flash("Account created. Welcome!", "success")
            return redirect(url_for("index"))
    return render_template("register.html", form=form)


@app.route("/login", methods=["GET", "POST"])
def login():
    nxt = safe_next(request.values.get("next"))
    if current_customer():
        return redirect(nxt or url_for("index"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        c = Customer.query.filter_by(email=email).first()
        if c and c.check_password(request.form.get("password", "")):
            login_customer(c)
            flash(f"Welcome back, {c.name}.", "success")
            return redirect(nxt or url_for("index"))
        flash("Incorrect email or password.", "error")
    return render_template("login.html", next=nxt)


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()  # drops login, cart and last-order access
    flash("You have been logged out.", "success")
    return redirect(url_for("index"))


@app.route("/account")
def account():
    me = current_customer()
    if not me:
        return redirect(url_for("login", next="/account"))
    orders = Order.query.filter_by(customer_id=me.id).order_by(Order.created_at.desc()).all()
    return render_template("account.html", orders=orders)


# ---------- admin ----------
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = AdminUser.query.filter_by(username=username).first()
        if user and user.check_password(password):
            session.clear()  # fresh session on login (also drops any guest cart)
            session["is_admin"] = True
            session["admin_id"] = user.id
            flash(f"Welcome, {user.username}.", "success")
            return redirect(url_for("admin_dashboard"))
        flash("Incorrect username or password.", "error")
    return render_template("admin/login.html")


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    session.pop("is_admin", None)
    session.pop("admin_id", None)
    flash("Logged out.", "success")
    return redirect(url_for("index"))


@app.route("/admin")
@admin_required
def admin_dashboard():
    return render_template(
        "admin/dashboard.html",
        products=Product.query.order_by(Product.id).all(),
        orders=Order.query.order_by(Order.created_at.desc()).limit(50).all(),
    )


def read_product_form():
    f = request.form
    errors = []
    name = f.get("name", "").strip()
    if not name:
        errors.append("Name is required.")
    try:
        price = round(float(f.get("price", "")), 2)
        if price < 0:
            raise ValueError
    except ValueError:
        price = 0
        errors.append("Price must be a non-negative number.")
    try:
        stock = int(f.get("stock", ""))
        if stock < 0:
            raise ValueError
    except ValueError:
        stock = 0
        errors.append("Stock must be a non-negative integer.")
    data = dict(name=name, description=f.get("description", "").strip(),
                price=price, stock=stock, image_url=f.get("image_url", "").strip(),
                is_active=f.get("status", "active") == "active")
    upload = request.files.get("image")
    if upload and upload.filename:
        ext = upload.filename.rsplit(".", 1)[-1].lower() if "." in upload.filename else ""
        if ext not in ALLOWED_EXT:
            errors.append("Image must be png, jpg, jpeg, gif or webp.")
            upload = None
    else:
        upload = None
    return data, errors, upload


def save_image(upload):
    ext = secure_filename(upload.filename).rsplit(".", 1)[-1].lower()
    name = f"{uuid.uuid4().hex}.{ext}"
    upload.save(os.path.join(UPLOAD_DIR, name))
    return url_for("static", filename=f"uploads/{name}")


def remove_uploaded(url):
    """Delete a locally uploaded image file (ignores external URLs)."""
    prefix = url_for("static", filename="uploads/")
    if url and url.startswith(prefix):
        path = os.path.join(UPLOAD_DIR, os.path.basename(url))
        if os.path.isfile(path):
            os.remove(path)


@app.route("/admin/products/new", methods=["GET", "POST"])
@admin_required
def product_new():
    product = Product(name="", description="", price=0, stock=0, image_url="", is_active=True)
    if request.method == "POST":
        data, errors, upload = read_product_form()
        if errors:
            for e in errors:
                flash(e, "error")
            product = Product(**data)
        else:
            if upload:
                data["image_url"] = save_image(upload)
            db.session.add(Product(**data))
            db.session.commit()
            flash("Product created.", "success")
            return redirect(url_for("admin_dashboard"))
    return render_template("admin/product_form.html", product=product, editing=False)


@app.route("/admin/products/<int:product_id>/edit", methods=["GET", "POST"])
@admin_required
def product_edit(product_id):
    product = db.get_or_404(Product, product_id)
    if request.method == "POST":
        data, errors, upload = read_product_form()
        if errors:
            for e in errors:
                flash(e, "error")
            product = Product(id=product_id, **data)  # transient, for re-display only
            return render_template("admin/product_form.html", product=product, editing=True)
        old_url = product.image_url
        if upload:
            data["image_url"] = save_image(upload)
        for k, v in data.items():
            setattr(product, k, v)
        db.session.commit()
        if product.image_url != old_url:
            remove_uploaded(old_url)
        flash("Product updated.", "success")
        return redirect(url_for("admin_dashboard"))
    return render_template("admin/product_form.html", product=product, editing=True)


@app.route("/admin/products/<int:product_id>/delete", methods=["POST"])
@admin_required
def product_delete(product_id):
    product = db.get_or_404(Product, product_id)
    # Order items keep a snapshot; detach the FK reference.
    OrderItem.query.filter_by(product_id=product.id).update({"product_id": None})
    old_url = product.image_url
    db.session.delete(product)
    db.session.commit()
    remove_uploaded(old_url)
    flash("Product deleted.", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/orders/<int:order_id>")
@admin_required
def admin_order_detail(order_id):
    return render_template("admin/order_detail.html", order=db.get_or_404(Order, order_id))


@app.route("/admin/orders/<int:order_id>/sync-payway", methods=["POST"])
@admin_required
def admin_sync_payway(order_id):
    order = db.get_or_404(Order, order_id)
    if not order.payment_ref:
        flash("No ABA PayWay reference on this order.", "error")
        return redirect(url_for("admin_order_detail", order_id=order.id))
    res = aba_payway.check_transaction(order.payment_ref)
    if _finalize_payway_order(order, res, tx=order.latest_transaction):
        flash(f"ABA PayWay confirmed payment (APV {order.payment_apv or 'n/a'}).", "success")
    elif res.get("ok"):
        _sync_tx_fields(order.latest_transaction, res)
        if res.get("status") in ("failed", "cancelled") and order.payment_status == "pending":
            order.payment_status = res["status"]
            _restore_order_stock(order)
        db.session.commit()
        flash(f"ABA PayWay status: {res.get('payway_status') or res.get('status')}.", "success")
    else:
        flash(f"Sync failed: {res.get('error') or 'Unable to query ABA PayWay.'}", "error")
    return redirect(url_for("admin_order_detail", order_id=order.id))


@app.route("/healthz")
def healthz():
    """Lightweight health check endpoint for Render."""
    try:
        db.session.execute(text("SELECT 1"))
        return jsonify({"status": "ok"}), 200
    except Exception as exc:
        return jsonify({"status": "error", "detail": str(exc)}), 503


@app.errorhandler(413)
def too_large(_):
    flash("Upload too large (max 5 MB).", "error")
    return redirect(request.referrer or url_for("admin_dashboard"))


if __name__ == "__main__":
    port = int(os.getenv("PORT") or 5000)
    host = "0.0.0.0" if os.getenv("PORT") else "127.0.0.1"
    app.run(host=host, debug=os.getenv("FLASK_DEBUG") == "1", port=port)
